"""Reproducible RAG Pipeline Ablation Study.

Compares five incremental retrieval & compression configurations on a multi-document
benchmark corpus (or external dataset):
  1. dense_only           : VectorStore cosine similarity (top_k=3)
  2. hybrid_rrf           : Dense + BM25 + Reciprocal Rank Fusion (top_k=3)
  3. hybrid_rerank        : Hybrid RRF (top_k=10) + CrossEncoderReranker (top_n=3)
  4. hybrid_rerank_expand : + Neighbor-window parent context expansion
  5. full_ccr_pipeline    : + 2-Layer ContextualCompressor (noise pruning + sub-chunk extraction)

Metrics: MRR, Hit Rate@3, Chunk Concept Recall@3, Distractor Noise Rate,
Avg Context Chars, Deterministic Claim Faithfulness, and Avg Latency (ms).
"""

import argparse
import importlib
import json
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from evaluation.generation_eval import GenerationEvaluator
from evaluation.retrieval_eval import RetrievalEvaluator
from evaluation.statistics import mcnemar_test, paired_bootstrap_ci, paired_bootstrap_delta

_chunk_mod = importlib.import_module("pipeline.03_chunking")
_emb_mod = importlib.import_module("pipeline.04_embeddings_and_vector_db")
_bm_mod = importlib.import_module("pipeline.05_bm25_index")
_ret_mod = importlib.import_module("pipeline.06_hybrid_retrieval")
_gen_mod = importlib.import_module("pipeline.07_llm_and_citations")

RecursiveChunker = _chunk_mod.RecursiveChunker
EmbeddingProvider = _emb_mod.EmbeddingProvider
VectorStore = _emb_mod.VectorStore
BM25Index = _bm_mod.BM25Index
HybridRetriever = _ret_mod.HybridRetriever
CrossEncoderReranker = _ret_mod.CrossEncoderReranker
ContextualCompressor = _ret_mod.ContextualCompressor
RetrievedCandidate = _ret_mod.RetrievedCandidate
GroundedGenerator = _gen_mod.GroundedGenerator
LLMProvider = _gen_mod.LLMProvider


CONFIG_ORDER = (
    "dense_only",
    "hybrid_rrf",
    "hybrid_rerank",
    "hybrid_rerank_expand",
    "full_ccr_pipeline",
)


@dataclass
class AblationConfigResult:
    config: str
    queries: int
    hit_rate_at_3: float
    mrr: float
    avg_concept_recall: float
    distractor_noise_rate: float
    avg_context_chars: float
    avg_faithfulness: float
    avg_latency_ms: float


def _build_ablation_index(
    documents: List[Dict[str, Any]],
    embedder: Any,
    work_dir: Path,
    chunk_size: int = 260,
    chunk_overlap: int = 40,
) -> tuple:
    chunker = RecursiveChunker(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    all_chunks = []
    parent_docs: Dict[str, str] = {}
    for doc in documents:
        doc_id = doc["doc_id"]
        text = doc["content"]
        meta = dict(doc.get("metadata") or {})
        meta["doc_id"] = doc_id
        parent_docs[doc_id] = text
        all_chunks.extend(chunker.chunk_document(text, doc_id=doc_id, base_metadata=meta))

    vectors = embedder.embed_texts([c.text for c in all_chunks])
    vec_store = VectorStore(storage_dir=work_dir / "vec")
    vec_store.build(all_chunks, vectors, parent_docs=parent_docs, embedder_id=embedder.identity)
    bm25 = BM25Index()
    bm25.build(all_chunks)
    retriever = HybridRetriever(vector_store=vec_store, bm25_index=bm25, embedder=embedder, fusion_method="rrf")
    return vec_store, bm25, retriever


def _run_config_on_query(
    config_name: str,
    query: str,
    vec_store: Any,
    embedder: Any,
    retriever: Any,
    reranker: Any,
    compressor: Any,
    top_k: int = 10,
    top_n: int = 3,
) -> List[RetrievedCandidate]:
    if config_name == "dense_only":
        q_vec = embedder.embed_query(query)
        return [
            RetrievedCandidate(
                chunk_id=r.chunk_id,
                doc_id=r.doc_id,
                text=r.text,
                fusion_score=r.score,
                vector_score=r.score,
                rerank_score=r.score,
                metadata=r.metadata,
            )
            for r in vec_store.search(q_vec, top_k=top_n)
        ]

    if config_name == "hybrid_rrf":
        cands = retriever.retrieve(query, top_k=top_n)
        for c in cands:
            c.rerank_score = c.fusion_score
        return cands

    cands = retriever.retrieve(query, top_k=top_k)
    reranked = reranker.rerank(query, cands, top_n=top_n)
    if config_name == "hybrid_rerank":
        return reranked

    expanded = retriever.expand_candidates(reranked, window=1, max_chars=1500)
    if config_name == "hybrid_rerank_expand":
        return expanded

    if config_name == "full_ccr_pipeline":
        return compressor.compress(query, expanded)

    raise ValueError(f"Unknown ablation config: {config_name}")


def run_ablation_study(
    dataset_path: Optional[Path] = None,
    output_path: Optional[Path] = None,
    lightweight: bool = False,
    embedder: Optional[Any] = None,
    reranker: Optional[Any] = None,
    max_queries: Optional[int] = None,
    chunk_size: int = 300,
    chunk_overlap: int = 40,
    n_bootstrap: int = 2000,
    export_samples_path: Optional[Path] = None,
    sample_limit: int = 50,
) -> Dict[str, Any]:
    """Execute the 5-stage ablation study and return structured metrics, 95% CIs, and significance tests."""
    ds_path = dataset_path or (PROJECT_ROOT / "evaluation" / "ablation_corpus.json")
    dataset = json.loads(ds_path.read_text(encoding="utf-8"))
    documents = dataset["documents"]
    queries = dataset["queries"]
    if max_queries is not None and max_queries > 0:
        queries = queries[:max_queries]

    # When slicing queries on a large corpus, restrict indexed documents to those linked
    # to the active queries if per-query source pools exist, otherwise index the whole corpus.
    if embedder is None:
        embedder = (
            EmbeddingProvider(provider="lightweight", dimension=128)
            if lightweight
            else EmbeddingProvider(provider="sentence-transformers", model_name="all-MiniLM-L6-v2", dimension=384)
        )
    if reranker is None:
        if lightweight:
            reranker = CrossEncoderReranker.__new__(CrossEncoderReranker)
            reranker.model_name = "lexical"
            reranker._model = None
        else:
            reranker = CrossEncoderReranker(model_name="cross-encoder/ms-marco-MiniLM-L-6-v2")

    compressor = ContextualCompressor(
        reranker=reranker,
        enabled=True,
        mode="local",
        min_chunk_score=-2.0,
        relative_score_margin=6.5,
        sentence_threshold=0.0,
        max_units_per_chunk=3,
    )
    generator = GroundedGenerator(llm=LLMProvider(provider="mock"), embedder=embedder)
    ret_eval = RetrievalEvaluator(k=3)

    with tempfile.TemporaryDirectory() as tmpdir:
        vec_store, _bm25, retriever = _build_ablation_index(
            documents, embedder, Path(tmpdir), chunk_size=chunk_size, chunk_overlap=chunk_overlap
        )
        results: List[AblationConfigResult] = []
        per_config_vectors: Dict[str, Dict[str, List[float]]] = {}
        confidence_intervals: Dict[str, Dict[str, Dict[str, float]]] = {}
        exported_samples: List[Dict[str, Any]] = []

        for cfg in CONFIG_ORDER:
            eval_items = []
            hit_vec: List[float] = []
            mrr_vec: List[float] = []
            recall_vec: List[float] = []
            noise_rates: List[float] = []
            char_counts: List[float] = []
            faith_scores: List[float] = []
            latencies: List[float] = []

            for q_idx, item in enumerate(queries):
                q_text = item["query"]
                gt_docs_list = list(
                    item.get("ground_truth_docs")
                    or ([item["ground_truth_doc"]] if item.get("ground_truth_doc") else [])
                )
                gt_doc_set = set(gt_docs_list)
                expected_concepts = item.get("expected_concepts") or []

                t0 = time.perf_counter()
                final_chunks = _run_config_on_query(
                    cfg, q_text, vec_store, embedder, retriever, reranker, compressor
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                latencies.append(elapsed_ms)

                ret_ids = [c.doc_id for c in final_chunks]
                ret_texts = [c.text for c in final_chunks]
                q_ret = ret_eval.evaluate_query(
                    retrieved_doc_ids=ret_ids,
                    ground_truth_doc_ids=gt_doc_set,
                    retrieved_texts=ret_texts,
                    expected_keywords=expected_concepts,
                )
                hit_vec.append(float(q_ret["hit_rate"]))
                mrr_vec.append(float(q_ret["mrr"]))
                recall_vec.append(
                    float(q_ret["concept_recall"])
                    if q_ret["concept_recall"] is not None
                    else float(q_ret["recall"])
                )

                eval_items.append({
                    "query": q_text,
                    "retrieved_ids": ret_ids,
                    "ground_truth_ids": gt_docs_list,
                    "retrieved_texts": ret_texts,
                    "expected_keywords": expected_concepts,
                })

                distractors = sum(1 for d in ret_ids if d not in gt_doc_set)
                noise_rates.append(distractors / max(1, len(ret_ids)) if ret_ids else 0.0)
                char_counts.append(float(sum(len(t) for t in ret_texts)))

                # Evaluate grounded answer faithfulness produced from this stage's context
                rag_resp = generator.generate_response(q_text, final_chunks)
                faith = GenerationEvaluator.evaluate_faithfulness(
                    rag_resp.answer, ret_texts, query=q_text
                )
                faith_scores.append(faith)

                if (
                    export_samples_path is not None
                    and cfg in ("dense_only", "full_ccr_pipeline")
                    and q_idx < sample_limit
                ):
                    exported_samples.append({
                        "sample_id": f"{cfg}::{item.get('id', q_idx)}",
                        "config": cfg,
                        "query": q_text,
                        "reference_answer": item.get("reference_answer", ""),
                        "contexts": ret_texts[:3],
                        "answer": rag_resp.answer,
                    })

            per_config_vectors[cfg] = {
                "hit_rate_at_3": hit_vec,
                "mrr": mrr_vec,
                "concept_recall": recall_vec,
                "noise_rate": noise_rates,
                "context_chars": char_counts,
                "faithfulness": faith_scores,
                "latency_ms": latencies,
            }
            confidence_intervals[cfg] = {
                "hit_rate_at_3": paired_bootstrap_ci(hit_vec, n_resamples=n_bootstrap),
                "mrr": paired_bootstrap_ci(mrr_vec, n_resamples=n_bootstrap),
                "concept_recall": paired_bootstrap_ci(recall_vec, n_resamples=n_bootstrap),
                "noise_rate": paired_bootstrap_ci(noise_rates, n_resamples=n_bootstrap),
                "context_chars": paired_bootstrap_ci(char_counts, n_resamples=n_bootstrap),
                "faithfulness": paired_bootstrap_ci(faith_scores, n_resamples=n_bootstrap),
            }

            ret_metrics = ret_eval.evaluate_dataset(eval_items)
            n = max(1, len(queries))
            results.append(
                AblationConfigResult(
                    config=cfg,
                    queries=len(queries),
                    hit_rate_at_3=ret_metrics.hit_rate_at_k,
                    mrr=ret_metrics.mrr,
                    avg_concept_recall=ret_metrics.avg_concept_recall,
                    distractor_noise_rate=round(sum(noise_rates) / n, 4),
                    avg_context_chars=round(sum(char_counts) / n, 1),
                    avg_faithfulness=round(sum(faith_scores) / n, 4),
                    avg_latency_ms=round(sum(latencies) / n, 2),
                )
            )

    comparisons = [
        ("hybrid_rrf", "dense_only"),
        ("hybrid_rerank", "dense_only"),
        ("hybrid_rerank_expand", "dense_only"),
        ("full_ccr_pipeline", "dense_only"),
        ("full_ccr_pipeline", "hybrid_rerank_expand"),
    ]
    significance_tests: Dict[str, Any] = {}
    for treat, base in comparisons:
        t_v = per_config_vectors[treat]
        b_v = per_config_vectors[base]
        key = f"{treat}_vs_{base}"
        significance_tests[key] = {
            "hit_rate_mcnemar": mcnemar_test(b_v["hit_rate_at_3"], t_v["hit_rate_at_3"]),
            "mrr_delta": paired_bootstrap_delta(b_v["mrr"], t_v["mrr"], n_resamples=n_bootstrap),
            "concept_recall_delta": paired_bootstrap_delta(
                b_v["concept_recall"], t_v["concept_recall"], n_resamples=n_bootstrap
            ),
            "noise_rate_delta": paired_bootstrap_delta(
                b_v["noise_rate"], t_v["noise_rate"], n_resamples=n_bootstrap
            ),
            "context_chars_delta": paired_bootstrap_delta(
                b_v["context_chars"], t_v["context_chars"], n_resamples=n_bootstrap
            ),
            "faithfulness_delta": paired_bootstrap_delta(
                b_v["faithfulness"], t_v["faithfulness"], n_resamples=n_bootstrap
            ),
        }

    rows_dict = [asdict(r) for r in results]
    table_lines = [
        "| Pipeline Stage | Hit@3 | MRR (95% CI) | Concept Recall@3 | Noise Rate | Avg Context Chars | Faithfulness | Latency (ms) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in results:
        ci_mrr = confidence_intervals[r.config]["mrr"]
        table_lines.append(
            f"| `{r.config}` | {r.hit_rate_at_3*100:.1f}% | "
            f"{r.mrr:.3f} [{ci_mrr['ci_low']:.3f}, {ci_mrr['ci_high']:.3f}] | "
            f"{r.avg_concept_recall*100:.1f}% | {r.distractor_noise_rate*100:.1f}% | "
            f"{r.avg_context_chars:.0f} | {r.avg_faithfulness*100:.1f}% | {r.avg_latency_ms:.2f} |"
        )
    markdown_table = "\n".join(table_lines)

    sig_lines = [
        "| Comparison | ΔMRR (95% CI) | ΔMRR p | McNemar Hit@3 p | ΔNoise Rate | ΔContext Chars |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for key, test in significance_tests.items():
        mrr_d = test["mrr_delta"]
        noise_d = test["noise_rate_delta"]
        chars_d = test["context_chars_delta"]
        sig_lines.append(
            f"| `{key}` | {mrr_d['delta_mean']:+.3f} [{mrr_d['ci_low']:+.3f}, {mrr_d['ci_high']:+.3f}] | "
            f"{mrr_d['p_value']:.4f} | {test['hit_rate_mcnemar']['p_value']:.4f} | "
            f"{noise_d['delta_mean']*100:+.1f}% (p={noise_d['p_value']:.4f}) | "
            f"{chars_d['delta_mean']:+.0f} (p={chars_d['p_value']:.4f}) |"
        )
    significance_markdown = "\n".join(sig_lines)

    report = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "dataset": str(ds_path.name),
        "embedder": embedder.identity,
        "reranker": getattr(reranker, "model_name", "lexical"),
        "n_bootstrap": n_bootstrap,
        "results": rows_dict,
        "confidence_intervals": confidence_intervals,
        "significance_tests": significance_tests,
        "markdown_table": markdown_table,
        "significance_markdown": significance_markdown,
    }

    if export_samples_path is not None:
        export_samples_path.parent.mkdir(parents=True, exist_ok=True)
        export_samples_path.write_text(json.dumps(exported_samples, indent=2), encoding="utf-8")

    out_path = output_path or (PROJECT_ROOT / "evaluation" / "results" / "ablation_report.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run 5-stage RAG retrieval & compression ablation study.")
    parser.add_argument("--lightweight", action="store_true", help="Use lightweight hashing + lexical reranker.")
    parser.add_argument("--dataset", type=Path, default=None, help="Path to ablation corpus JSON.")
    parser.add_argument("--output", type=Path, default=None, help="Output JSON report path.")
    parser.add_argument("--max-queries", type=int, default=None, help="Optional cap on queries evaluated.")
    parser.add_argument("--chunk-size", type=int, default=300, help="Chunk size in characters.")
    parser.add_argument("--export-samples", type=Path, default=None, help="Export QA sample pairs for judge calibration.")
    args = parser.parse_args()

    res = run_ablation_study(
        dataset_path=args.dataset,
        output_path=args.output,
        lightweight=args.lightweight,
        max_queries=args.max_queries,
        chunk_size=args.chunk_size,
        export_samples_path=args.export_samples,
    )
    print("\n" + res["markdown_table"] + "\n")
    print(res["significance_markdown"] + "\n")

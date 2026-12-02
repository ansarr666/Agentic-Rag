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
) -> Dict[str, Any]:
    """Execute the 5-stage ablation study and return structured metrics + Markdown table."""
    ds_path = dataset_path or (PROJECT_ROOT / "evaluation" / "ablation_corpus.json")
    dataset = json.loads(ds_path.read_text(encoding="utf-8"))
    documents = dataset["documents"]
    queries = dataset["queries"]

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
        vec_store, _bm25, retriever = _build_ablation_index(documents, embedder, Path(tmpdir))
        results: List[AblationConfigResult] = []

        for cfg in CONFIG_ORDER:
            eval_items = []
            noise_rates = []
            char_counts = []
            faith_scores = []
            latencies = []

            for item in queries:
                q_text = item["query"]
                gt_doc = item["ground_truth_doc"]
                expected_concepts = item.get("expected_concepts") or []

                t0 = time.perf_counter()
                final_chunks = _run_config_on_query(
                    cfg, q_text, vec_store, embedder, retriever, reranker, compressor
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                latencies.append(elapsed_ms)

                ret_ids = [c.doc_id for c in final_chunks]
                ret_texts = [c.text for c in final_chunks]
                eval_items.append({
                    "query": q_text,
                    "retrieved_ids": ret_ids,
                    "ground_truth_ids": [gt_doc],
                    "retrieved_texts": ret_texts,
                    "expected_keywords": expected_concepts,
                })

                distractors = sum(1 for d in ret_ids if d != gt_doc)
                noise_rates.append(distractors / max(1, len(ret_ids)) if ret_ids else 0.0)
                char_counts.append(sum(len(t) for t in ret_texts))

                # Evaluate grounded answer faithfulness produced from this stage's context
                rag_resp = generator.generate_response(q_text, final_chunks)
                faith = GenerationEvaluator.evaluate_faithfulness(
                    rag_resp.answer, ret_texts, query=q_text
                )
                faith_scores.append(faith)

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

    rows_dict = [asdict(r) for r in results]
    table_lines = [
        "| Pipeline Stage | Hit@3 | MRR | Concept Recall@3 | Noise Rate | Avg Context Chars | Faithfulness | Latency (ms) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in results:
        table_lines.append(
            f"| `{r.config}` | {r.hit_rate_at_3*100:.1f}% | {r.mrr:.3f} | "
            f"{r.avg_concept_recall*100:.1f}% | {r.distractor_noise_rate*100:.1f}% | "
            f"{r.avg_context_chars:.0f} | {r.avg_faithfulness*100:.1f}% | {r.avg_latency_ms:.2f} |"
        )
    markdown_table = "\n".join(table_lines)

    report = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "dataset": str(ds_path.name),
        "embedder": embedder.identity,
        "reranker": getattr(reranker, "model_name", "lexical"),
        "results": rows_dict,
        "markdown_table": markdown_table,
    }

    out_path = output_path or (PROJECT_ROOT / "evaluation" / "results" / "ablation_report.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run 5-stage RAG retrieval & compression ablation study.")
    parser.add_argument("--lightweight", action="store_true", help="Use lightweight hashing + lexical reranker.")
    parser.add_argument("--dataset", type=Path, default=None, help="Path to ablation corpus JSON.")
    parser.add_argument("--output", type=Path, default=None, help="Output JSON report path.")
    args = parser.parse_args()

    res = run_ablation_study(
        dataset_path=args.dataset,
        output_path=args.output,
        lightweight=args.lightweight,
    )
    print("\n" + res["markdown_table"] + "\n")

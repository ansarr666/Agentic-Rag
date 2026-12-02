"""Load and normalize public multi-hop/RAG benchmarks (e.g., HotpotQA) for ablation_study.py."""

import argparse
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_STOP_WORDS = {
    "about", "after", "again", "against", "almost", "already", "also", "although",
    "always", "among", "another", "anything", "around", "because", "before", "being",
    "between", "both", "could", "during", "each", "either", "every", "first", "found",
    "from", "great", "having", "however", "including", "known", "later", "many",
    "more", "most", "much", "named", "often", "only", "other", "over", "same",
    "second", "several", "should", "since", "some", "still", "such", "than", "that",
    "their", "them", "then", "there", "these", "they", "this", "those", "three",
    "through", "under", "until", "very", "well", "were", "what", "when", "where",
    "which", "while", "with", "within", "without", "would", "years",
}


def _slugify_doc_id(title: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9]+", "_", (title or "").strip()).strip("_").lower()
    return f"wiki_{clean[:64]}" if clean else "wiki_doc"


def _extract_expected_concepts(
    question: str,
    answer: str,
    supporting_sentences: List[str],
    max_concepts: int = 4,
) -> List[str]:
    """Build non-trivial expected concept markers from gold answer and supporting facts."""
    concepts: List[str] = []
    seen_lower: Set[str] = set()
    q_lower = (question or "").lower()

    ans = (answer or "").strip()
    if ans and ans.lower() not in ("yes", "no") and len(ans) >= 2:
        concepts.append(ans)
        seen_lower.add(ans.lower())

    # Extract salient capitalized terms / numbers from supporting sentences not already in question
    support_text = " ".join(supporting_sentences)
    candidates = re.findall(r"\b(?:[A-Z][a-zA-Z]{2,}|\d{4}|\d+(?:\.\d+)?)\b", support_text)
    for tok in candidates:
        low = tok.lower()
        if low in seen_lower or low in _STOP_WORDS or low in q_lower:
            continue
        concepts.append(tok)
        seen_lower.add(low)
        if len(concepts) >= max_concepts:
            break

    # Fallback: salient lower-case words >= 5 chars from supporting sentences
    if len(concepts) < 2:
        for tok in re.findall(r"\b[a-zA-Z]{5,}\b", support_text):
            low = tok.lower()
            if low in seen_lower or low in _STOP_WORDS or low in q_lower:
                continue
            concepts.append(tok)
            seen_lower.add(low)
            if len(concepts) >= max_concepts:
                break

    return concepts[:max_concepts]


def convert_hotpotqa_rows(rows: Iterable[Dict[str, Any]], max_queries: int = 150) -> Dict[str, Any]:
    """Convert raw HotpotQA distractor rows into the unified ablation corpus schema."""
    docs_by_id: Dict[str, Dict[str, Any]] = {}
    queries: List[Dict[str, Any]] = []

    for row in rows:
        if len(queries) >= max_queries:
            break
        titles = (row.get("context") or {}).get("title") or []
        sent_lists = (row.get("context") or {}).get("sentences") or []
        title_to_sents: Dict[str, List[str]] = {}

        for title, sents in zip(titles, sent_lists):
            doc_id = _slugify_doc_id(title)
            text = f"{title}\n\n" + " ".join(s.strip() for s in sents if s and s.strip())
            title_to_sents[title] = list(sents)
            if doc_id not in docs_by_id:
                docs_by_id[doc_id] = {
                    "doc_id": doc_id,
                    "title": title,
                    "content": text,
                    "metadata": {"title": title, "source": "hotpotqa"},
                }

        sf = row.get("supporting_facts") or {}
        sf_titles = sf.get("title") or []
        sf_sent_ids = sf.get("sent_id") or []
        gt_docs = list(dict.fromkeys(_slugify_doc_id(t) for t in sf_titles if t))
        if not gt_docs:
            continue

        support_sents: List[str] = []
        for t, idx in zip(sf_titles, sf_sent_ids):
            sents = title_to_sents.get(t, [])
            if isinstance(idx, int) and 0 <= idx < len(sents):
                support_sents.append(sents[idx])

        concepts = _extract_expected_concepts(
            question=row.get("question", ""),
            answer=row.get("answer", ""),
            supporting_sentences=support_sents,
        )
        if not concepts:
            continue

        queries.append({
            "id": row.get("id", f"q_{len(queries)+1}"),
            "query": row.get("question", ""),
            "reference_answer": row.get("answer", ""),
            "question_type": row.get("type", "bridge"),
            "difficulty": row.get("level", "medium"),
            "ground_truth_doc": gt_docs[0],
            "ground_truth_docs": gt_docs,
            "expected_concepts": concepts,
        })

    return {
        "name": f"hotpotqa_distractor_val_{len(queries)}",
        "source": "hotpotqa/hotpot_qa (distractor/validation)",
        "documents": list(docs_by_id.values()),
        "queries": queries,
    }


def fetch_hotpotqa_slice(
    max_queries: int = 150,
    output_path: Optional[Path] = None,
) -> Path:
    """Stream N rows from HotpotQA distractor validation split and write JSON corpus."""
    from datasets import load_dataset

    ds = load_dataset("hotpotqa/hotpot_qa", "distractor", split="validation", streaming=True)
    corpus = convert_hotpotqa_rows(ds, max_queries=max_queries)

    out = output_path or (
        PROJECT_ROOT / "evaluation" / "benchmarks" / f"hotpotqa_{len(corpus['queries'])}.json"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(corpus, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build local JSON benchmark slice from HotpotQA.")
    parser.add_argument("--num-queries", type=int, default=150, help="Number of validation queries to fetch.")
    parser.add_argument("--output", type=Path, default=None, help="Output benchmark JSON path.")
    args = parser.parse_args()

    saved = fetch_hotpotqa_slice(max_queries=args.num_queries, output_path=args.output)
    data = json.loads(saved.read_text(encoding="utf-8"))
    print(f"Saved {len(data['queries'])} queries and {len(data['documents'])} unique documents -> {saved}")

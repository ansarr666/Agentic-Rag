"""Retrieval quality evaluation metrics (MRR, Hit Rate@K, Precision@K, Recall@K, Concept Recall)."""

from dataclasses import dataclass
from typing import List, Dict, Any, Set, Optional


@dataclass
class RetrievalMetrics:
    """Consolidated retrieval evaluation metrics."""
    hit_rate_at_k: float
    mrr: float
    precision_at_k: float
    recall_at_k: float
    k: int
    total_queries: int
    avg_concept_recall: float = 0.0


class RetrievalEvaluator:
    """Evaluates retrieval quality at both document-ID and chunk-content levels."""

    def __init__(self, k: int = 3):
        self.k = k

    @staticmethod
    def compute_concept_recall(
        retrieved_texts: List[str],
        expected_keywords: Optional[List[str]],
    ) -> Optional[float]:
        """Measure fraction of expected factual keywords/concepts present in retrieved chunk texts."""
        if not expected_keywords:
            return None
        combined = " ".join(retrieved_texts).lower()
        hits = sum(1 for kw in expected_keywords if kw and kw.lower() in combined)
        return round(hits / len(expected_keywords), 4)

    def evaluate_query(
        self,
        retrieved_doc_ids: List[str],
        ground_truth_doc_ids: Set[str],
        retrieved_texts: Optional[List[str]] = None,
        expected_keywords: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Evaluate retrieval for a single query across doc IDs and optional chunk concepts."""
        top_k = retrieved_doc_ids[:self.k]

        # Hit Rate @ K
        hits = [doc in ground_truth_doc_ids for doc in top_k]
        hit_rate = 1.0 if any(hits) else 0.0

        # Mean Reciprocal Rank (MRR)
        mrr = 0.0
        for rank, doc in enumerate(retrieved_doc_ids, start=1):
            if doc in ground_truth_doc_ids:
                mrr = 1.0 / rank
                break

        # Precision @ K
        num_relevant_retrieved = sum(1 for doc in top_k if doc in ground_truth_doc_ids)
        precision = num_relevant_retrieved / max(1, len(top_k))

        # Recall @ K
        recall = min(1.0, num_relevant_retrieved / max(1, len(ground_truth_doc_ids)))

        top_texts = (retrieved_texts or [])[:self.k]
        concept_recall = self.compute_concept_recall(top_texts, expected_keywords) if top_texts else None

        return {
            "hit_rate": hit_rate,
            "mrr": mrr,
            "precision": precision,
            "recall": recall,
            "concept_recall": concept_recall,
        }

    def evaluate_dataset(self, evaluation_items: List[Dict[str, Any]]) -> RetrievalMetrics:
        """
        Evaluate full benchmark dataset.
        Expected item schema:
        {
            "query": str,
            "retrieved_ids": List[str],
            "ground_truth_ids": List[str],
            "retrieved_texts": Optional[List[str]],
            "expected_keywords": Optional[List[str]],
        }
        """
        total = len(evaluation_items)
        if total == 0:
            return RetrievalMetrics(0.0, 0.0, 0.0, 0.0, self.k, 0, 0.0)

        hit_rates = []
        mrrs = []
        precisions = []
        recalls = []
        concept_recalls = []

        for item in evaluation_items:
            res = self.evaluate_query(
                retrieved_doc_ids=item["retrieved_ids"],
                ground_truth_doc_ids=set(item["ground_truth_ids"]),
                retrieved_texts=item.get("retrieved_texts"),
                expected_keywords=item.get("expected_keywords"),
            )
            hit_rates.append(res["hit_rate"])
            mrrs.append(res["mrr"])
            precisions.append(res["precision"])
            recalls.append(res["recall"])
            if res["concept_recall"] is not None:
                concept_recalls.append(res["concept_recall"])

        avg_concept = round(sum(concept_recalls) / len(concept_recalls), 4) if concept_recalls else 0.0

        return RetrievalMetrics(
            hit_rate_at_k=round(sum(hit_rates) / total, 4),
            mrr=round(sum(mrrs) / total, 4),
            precision_at_k=round(sum(precisions) / total, 4),
            recall_at_k=round(sum(recalls) / total, 4),
            k=self.k,
            total_queries=total,
            avg_concept_recall=avg_concept,
        )

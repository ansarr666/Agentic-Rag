"""Unit tests for the 2026 evaluation suite (concept recall, claim/LLM-judge faithfulness, gating)."""

from unittest.mock import MagicMock

from evaluation.retrieval_eval import RetrievalEvaluator
from evaluation.generation_eval import GenerationEvaluator
from evaluation.decision_evaluator import DecisionEvaluator


def test_retrieval_evaluator_computes_chunk_concept_recall():
    """Doc-ID hit alone is not enough; concept_recall measures chunk content coverage."""
    evaluator = RetrievalEvaluator(k=2)
    items = [
        {
            "query": "What is notice period?",
            "retrieved_ids": ["Category.pdf", "Category.pdf"],
            "ground_truth_ids": ["Category.pdf"],
            "retrieved_texts": ["We build mobile apps and websites.", "Contact sales for pricing."],
            "expected_keywords": ["notice period", "probation", "15 calendar days"],
        },
        {
            "query": "What services?",
            "retrieved_ids": ["Category.pdf"],
            "ground_truth_ids": ["Category.pdf"],
            "retrieved_texts": ["We offer mobile apps, websites, and SEO marketing."],
            "expected_keywords": ["mobile apps", "websites"],
        },
    ]
    metrics = evaluator.evaluate_dataset(items)
    assert metrics.hit_rate_at_k == 1.0
    assert metrics.avg_concept_recall == 0.5  # 0.0 on first query + 1.0 on second query


def test_generation_evaluator_catches_fabricated_numbers():
    """Deterministic claim verifier penalizes answers that invent ungrounded numbers."""
    ctx = ["During the 3-month probation period, the notice period is 15 calendar days."]
    grounded = GenerationEvaluator.evaluate_faithfulness_detailed(
        "During probation, the notice period is 15 calendar days.",
        ctx,
    )
    hallucinated = GenerationEvaluator.evaluate_faithfulness_detailed(
        "During probation, the notice period is 45 calendar days.",
        ctx,
    )
    assert grounded.score >= 0.9
    assert not grounded.ungrounded_numbers
    assert hallucinated.ungrounded_numbers == ["45"]
    assert hallucinated.score < grounded.score


def test_generation_evaluator_llm_judge_claim_decomposition():
    """When a live LLM is passed, LLM-as-Judge decomposes and scores atomic claims."""
    mock_llm = MagicMock()
    mock_llm.provider = "gemini"
    mock_llm.generate_structured.return_value = {
        "claims": [
            {"claim": "NexusTech builds mobile apps.", "verdict": "supported"},
            {"claim": "NexusTech guarantees #1 Google rankings.", "verdict": "contradicted"},
        ]
    }
    res = GenerationEvaluator.evaluate_faithfulness_detailed(
        answer="NexusTech builds mobile apps and guarantees #1 Google rankings.",
        context_chunks=["NexusTech builds mobile apps. No one can guarantee #1 Google rankings."],
        query="What does NexusTech do?",
        llm=mock_llm,
    )
    assert res.method == "llm_judge"
    assert len(res.claims) == 2
    assert res.score == 0.25  # (1 supported - 0.5 * 1 contradicted) / 2


def test_decision_evaluator_gates_low_faithfulness_answers():
    """DecisionEvaluator must fail an internal_rag answer with ungrounded/hallucinated facts."""
    case = {
        "id": "case-faith-gate",
        "query": "What is NexusTech's warranty period?",
        "expected_route": "internal_rag",
        "expected_tool": "knowledge_search",
        "web_search_allowed": False,
        "expected_answerability": "sufficient",
    }
    response = {
        "decision": "internal_rag",
        "evidence_state": "sufficient",
        "tools_used": ["knowledge_search"],
        "answer": "NexusTech offers a 99-year unconditional money-back guarantee on all projects.",
        "sources": [{"document_id": "Category.pdf", "snippet": "We build custom websites and mobile apps."}],
        "context_texts": ["NexusTech builds custom websites, software, and mobile apps for businesses."],
        "latency_ms": 50.0,
    }
    res = DecisionEvaluator.evaluate_case(case, response)
    assert res.status == "FAIL"
    assert "faithfulness" in (res.failure_reason or "").lower() or "numeric" in (res.failure_reason or "").lower()


def test_ablation_study_runs_all_five_stages_and_compresses_context(tmp_path):
    """Ablation study evaluates all 5 stages and CCR reduces context chars vs expanded context."""
    from evaluation.ablation_study import CONFIG_ORDER, run_ablation_study

    out_file = tmp_path / "ablation_report.json"
    report = run_ablation_study(output_path=out_file, lightweight=True)
    assert out_file.exists()
    rows = {r["config"]: r for r in report["results"]}
    assert tuple(rows.keys()) == CONFIG_ORDER
    assert rows["full_ccr_pipeline"]["avg_context_chars"] <= rows["hybrid_rerank_expand"]["avg_context_chars"]
    assert rows["full_ccr_pipeline"]["distractor_noise_rate"] <= rows["hybrid_rrf"]["distractor_noise_rate"]


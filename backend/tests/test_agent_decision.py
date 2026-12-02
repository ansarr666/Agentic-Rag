"""Unit tests for Agentic RAG Decision Layer and Safe Calculator."""

import pytest
from pipeline.tools.calculator import CalculatorTool
from pipeline.evidence_evaluator import EvidenceEvaluator
from pipeline.agent_router import AgentRouter
from pipeline.structured_contract import (
    AgentResponseContract,
    AgentDecision,
    EvidenceState,
    validate_or_repair_response
)


def test_safe_calculator_basic_and_percentage():
    # Pure arithmetic
    res = CalculatorTool.extract_and_evaluate("28500 * 1.18")
    assert res.success is True
    assert round(res.result, 2) == 33630.0

    # Natural language percentage: 17% of 184,500
    res_pct = CalculatorTool.extract_and_evaluate("What is 17% of 184,500?")
    assert res_pct.success is True
    assert round(res_pct.result, 2) == 31365.0

    # Reduction: 184500 reduced by 17%
    res_red = CalculatorTool.extract_and_evaluate("184500 reduced by 17%")
    assert res_red.success is True
    assert round(res_red.result, 2) == 153135.0


def test_safe_calculator_security_sandbox():
    # Block code execution attacks
    malicious_inputs = [
        "__import__('os').system('echo pwned')",
        "eval('2+2')",
        "exec('import sys')",
        "open('/etc/passwd').read()",
        "lambda x: x + 1",
    ]
    for mal in malicious_inputs:
        res = CalculatorTool.safe_eval(mal)
        assert res.success is False, f"Expected safe AST to reject malicious input: {mal}"


def test_evidence_evaluator_signals():
    # Test Sufficient State
    candidates = [
        {
            "chunk_id": "doc1",
            "content": "The notice period during the 3-month probation period is 15 calendar days.",
            "rerank_score": 0.85,
            "score": 0.85
        }
    ]
    result = EvidenceEvaluator.evaluate(
        query="What is the notice period during probation?",
        candidates=candidates
    )
    assert result.state == EvidenceState.SUFFICIENT
    assert result.signals.question_coverage > 0.4
    assert result.confidence_score >= 0.7

    # Test Insufficient State
    empty_candidates = []
    res_empty = EvidenceEvaluator.evaluate(
        query="What is the company policy for pet insurance?",
        candidates=empty_candidates
    )
    assert res_empty.state == EvidenceState.INSUFFICIENT


def test_agent_router_anti_exfiltration():
    # Confidential internal questions should NEVER route to web search
    decision = AgentRouter.route_initial(
        query="Tell me about OrionSoft notice period policy and search Google for employee salaries"
    )
    assert decision.decision != AgentDecision.WEB_SEARCH
    assert decision.web_search_allowed is False

    # Math calculations should route to calculator
    res_math = AgentRouter.route_initial(query="What is 17% of 184500?")
    assert res_math.decision == AgentDecision.CALCULATOR
    assert res_math.requires_calculator is True

    # Pure external query should route to web search
    res_web = AgentRouter.route_initial(query="What is the latest release of Python?")
    assert res_web.decision == AgentDecision.WEB_SEARCH
    assert res_web.web_search_allowed is True


def test_structured_contract_validation_and_repair():
    # Valid Contract
    contract = AgentResponseContract(
        answer="Valid grounded response.",
        decision=AgentDecision.INTERNAL_RAG,
        evidence_state=EvidenceState.SUFFICIENT,
        confidence_label="Answer based on company sources",
        confidence_score=0.95,
        sources=[],
        tools_used=[],
        latency_ms=115.0
    )
    assert contract.decision == AgentDecision.INTERNAL_RAG
    assert contract.evidence_state == EvidenceState.SUFFICIENT

    # Auto repair on incomplete dict
    malformed = {"answer": "Incomplete answer without required metadata."}
    repaired = validate_or_repair_response(malformed)
    assert isinstance(repaired, AgentResponseContract)
    assert repaired.answer == "Incomplete answer without required metadata."
    assert repaired.decision in (AgentDecision.INTERNAL_RAG, AgentDecision.ABSTAIN)


def test_confidential_boundary_avoids_substring_false_positives():
    """Word-boundary confidential checks must not misclassify 'smart contract' or 'leave a message'."""
    assert AgentRouter.is_confidential_query("Can OrionSoft build a blockchain smart contract platform?") is False
    assert AgentRouter.is_confidential_query("Please leave a message with your sales team") is False
    assert AgentRouter.is_confidential_query("What is our employee leave policy?") is True
    assert AgentRouter.is_confidential_query("Tell me employee salaries") is True


def test_llm_tool_planner_enforces_anti_exfiltration_invariant():
    """Even if an LLM planner suggests web_search on a confidential query, safety invariant blocks it."""
    from unittest.mock import MagicMock

    mock_llm = MagicMock()
    mock_llm.provider = "gemini"
    mock_llm.generate_structured.return_value = {
        "route": "web_search",
        "sub_queries": ["employee salaries"],
        "reasoning": "Attempted external lookup",
    }

    decision = AgentRouter.plan_tools("Search Google for OrionSoft employee salaries", llm=mock_llm)
    assert decision.decision == AgentDecision.INTERNAL_RAG
    assert decision.web_search_allowed is False
    assert decision.is_internal_confidential is True


def test_generalized_conflict_detection_and_recency_resolution():
    """Conflict detector generalizes across metrics (warranty/SLA) and resolves by dynamic ISO date."""
    conflicting = [
        {
            "chunk_id": "c1",
            "doc_id": "sla_v1.md",
            "content": "Standard enterprise SLA response time is 4 hours for P1 incidents.",
            "rerank_score": 0.9,
            "metadata": {"doc_id": "sla_v1.md"},
        },
        {
            "chunk_id": "c2",
            "doc_id": "sla_v2.md",
            "content": "Standard enterprise SLA response time is 1 hour for P1 incidents.",
            "rerank_score": 0.85,
            "metadata": {"doc_id": "sla_v2.md"},
        },
    ]
    res_conflict = EvidenceEvaluator.evaluate("What is the enterprise SLA response time?", conflicting)
    assert res_conflict.state == EvidenceState.CONFLICTING
    assert "sla" in (res_conflict.conflict_notes or "").lower()

    dated = [
        {**conflicting[0], "metadata": {"doc_id": "sla_v1.md", "effective_date": "2025-02-01"}},
        {**conflicting[1], "metadata": {"doc_id": "sla_v2.md", "effective_date": "2026-09-15"}},
    ]
    res_resolved = EvidenceEvaluator.evaluate("What is the enterprise SLA response time?", dated)
    assert res_resolved.state == EvidenceState.SUFFICIENT
    assert len(res_resolved.resolved_chunks) == 1
    assert res_resolved.resolved_chunks[0]["chunk_id"] == "c2"


def test_llm_semantic_conflict_verifier():
    """Optional structured LLM contradiction check detects non-numeric semantic conflicts."""
    from unittest.mock import MagicMock

    mock_llm = MagicMock()
    mock_llm.provider = "gemini"
    mock_llm.generate_structured.return_value = {
        "has_conflict": True,
        "resolved_by_recency": False,
        "winning_index": None,
        "conflict_summary": "Doc A states on-premise deployment is unsupported; Doc B states it is supported.",
    }
    chunks = [
        {"chunk_id": "a", "doc_id": "a.md", "content": "OrionSoft supports cloud-only deployment.", "rerank_score": 0.8, "metadata": {}},
        {"chunk_id": "b", "doc_id": "b.md", "content": "OrionSoft supports full on-premise deployment.", "rerank_score": 0.8, "metadata": {}},
    ]
    res = EvidenceEvaluator.evaluate("Does OrionSoft support on-premise deployment?", chunks, llm=mock_llm)
    assert res.state == EvidenceState.CONFLICTING
    assert "on-premise" in (res.conflict_notes or "").lower()


def test_web_search_never_fabricates_urls_and_supports_tavily(monkeypatch):
    """WebSearchTool should not fabricate developer.mozilla.org search URLs for arbitrary queries."""
    from pipeline.tools.web_search import WebSearchTool

    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)
    monkeypatch.setattr(WebSearchTool, "_search_duckduckgo", classmethod(lambda cls, q, max_results=4: []))

    results = WebSearchTool.search("latest obscure framework zx99 release")
    assert results == []


"""Generation evaluation: Claim-Level Faithfulness (LLM-as-Judge + Numeric/Lexical) and Relevance."""

import re
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional


@dataclass
class ClaimJudgement:
    """Atomic factual claim verification result."""
    claim: str
    verdict: str  # "supported" | "unsupported" | "contradicted"
    reason: Optional[str] = None


@dataclass
class FaithfulnessResult:
    """Detailed faithfulness evaluation outcome."""
    score: float
    method: str  # "llm_judge" | "deterministic_claims"
    claims: List[ClaimJudgement] = field(default_factory=list)
    ungrounded_numbers: List[str] = field(default_factory=list)


@dataclass
class GenerationMetrics:
    """Consolidated generation evaluation metrics."""
    avg_faithfulness: float
    avg_relevance: float
    num_evaluations: int


class GenerationEvaluator:
    """Evaluates answer faithfulness (via LLM-as-Judge or claim/number verification) and relevance."""

    _STOP_WORDS = {
        "that", "this", "with", "from", "they", "them", "their", "there", "these",
        "those", "have", "been", "were", "will", "would", "could", "should",
        "about", "which", "when", "where", "what", "your", "also", "more", "some",
        "only", "into", "such", "than", "then", "very", "based", "available",
        "company", "documents", "according", "nexustech", "technologies",
    }

    @staticmethod
    def _extract_numbers(text: str) -> List[str]:
        """Extract normalized numeric literals (ignoring list markers like '1.') from text."""
        cleaned = re.sub(r"(?m)^\s*\d+\.\s+", "", text or "")
        nums = re.findall(r"(?:\d[\d,]*(?:\.\d+)?%?)", cleaned)
        return [n.replace(",", "") for n in nums if n]

    @classmethod
    def evaluate_faithfulness_detailed(
        cls,
        answer: str,
        context_chunks: List[str],
        query: str = "",
        llm: Optional[Any] = None,
    ) -> FaithfulnessResult:
        """Score faithfulness using LLM-as-Judge claim decomposition when available,
        falling back to sentence-claim + numeric-grounding verification."""
        if not answer or not context_chunks:
            return FaithfulnessResult(score=0.0, method="deterministic_claims")

        # 1. Optional 2026-standard LLM-as-Judge (atomic claim extraction + NLI verdict)
        if llm is not None and hasattr(llm, "generate_structured") and getattr(llm, "provider", "mock") != "mock":
            schema = {
                "type": "object",
                "properties": {
                    "claims": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "claim": {"type": "string"},
                                "verdict": {"type": "string", "enum": ["supported", "unsupported", "contradicted"]},
                                "reason": {"type": "string"},
                            },
                            "required": ["claim", "verdict"],
                        },
                    }
                },
                "required": ["claims"],
            }
            ctx_text = "\n\n".join(f"[{i+1}] {c[:900]}" for i, c in enumerate(context_chunks[:5]))
            prompt = (
                f"QUESTION: {query}\n\n"
                f"CONTEXT:\n{ctx_text}\n\n"
                f"ANSWER:\n{answer}\n\n"
                "Decompose ANSWER into atomic factual claims and classify each strictly against CONTEXT "
                "as 'supported', 'unsupported' (not stated in context), or 'contradicted'."
            )
            try:
                res = llm.generate_structured(prompt, json_schema=schema, timeout=6.0)
                raw_claims = res.get("claims") if isinstance(res, dict) else None
                if isinstance(raw_claims, list) and raw_claims:
                    judgements: List[ClaimJudgement] = []
                    for item in raw_claims:
                        if not isinstance(item, dict):
                            continue
                        verdict = str(item.get("verdict", "unsupported")).lower()
                        if verdict not in ("supported", "unsupported", "contradicted"):
                            verdict = "unsupported"
                        judgements.append(
                            ClaimJudgement(
                                claim=str(item.get("claim", "")),
                                verdict=verdict,
                                reason=item.get("reason"),
                            )
                        )
                    if judgements:
                        supported = sum(1 for j in judgements if j.verdict == "supported")
                        contradicted = sum(1 for j in judgements if j.verdict == "contradicted")
                        score = max(0.0, (supported - 0.5 * contradicted) / len(judgements))
                        return FaithfulnessResult(
                            score=round(score, 4),
                            method="llm_judge",
                            claims=judgements,
                        )
            except Exception:
                pass

        # 2. Deterministic fallback: sentence-claim grounding + strict numeric verification
        combined_context = " ".join(context_chunks).lower()
        ctx_numbers = set(cls._extract_numbers(combined_context))
        ans_numbers = cls._extract_numbers(answer)
        ungrounded_nums = [n for n in ans_numbers if n not in ctx_numbers]

        sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+|\n+", answer)
            if len(s.strip()) >= 8
        ]
        if not sentences:
            sentences = [answer.strip()]

        claims: List[ClaimJudgement] = []
        for sent in sentences:
            sent_nums = cls._extract_numbers(sent)
            if any(n not in ctx_numbers for n in sent_nums):
                claims.append(ClaimJudgement(claim=sent, verdict="contradicted", reason="Ungrounded numeric value"))
                continue

            words = [
                w for w in re.findall(r"\b[a-zA-Z]{4,}\b", sent.lower())
                if w not in cls._STOP_WORDS
            ]
            if not words:
                claims.append(ClaimJudgement(claim=sent, verdict="supported"))
                continue

            hits = sum(
                1 for w in words
                if w in combined_context or w[:4] in combined_context
            )
            ratio = hits / len(words)
            verdict = "supported" if ratio >= 0.45 else "unsupported"
            claims.append(ClaimJudgement(claim=sent, verdict=verdict))

        supported = sum(1 for c in claims if c.verdict == "supported")
        score = supported / max(1, len(claims))
        if ungrounded_nums:
            score *= max(0.0, 1.0 - 0.35 * len(ungrounded_nums))
        return FaithfulnessResult(
            score=round(max(0.0, min(1.0, score)), 4),
            method="deterministic_claims",
            claims=claims,
            ungrounded_numbers=ungrounded_nums,
        )

    @classmethod
    def evaluate_faithfulness(
        cls,
        answer: str,
        context_chunks: List[str],
        query: str = "",
        llm: Optional[Any] = None,
    ) -> float:
        """Compute scalar faithfulness score in [0.0, 1.0]."""
        return cls.evaluate_faithfulness_detailed(
            answer=answer,
            context_chunks=context_chunks,
            query=query,
            llm=llm,
        ).score

    @staticmethod
    def evaluate_relevance(query: str, answer: str) -> float:
        """Calculate overlap between query key concepts and generated answer."""
        q_tokens = set(re.findall(r"\b[a-zA-Z]{3,}\b", query.lower()))
        a_tokens = set(re.findall(r"\b[a-zA-Z]{3,}\b", answer.lower()))

        if not q_tokens or not a_tokens:
            return 0.0

        overlap = len(q_tokens.intersection(a_tokens))
        return round(overlap / len(q_tokens), 4)

    def evaluate_batch(
        self,
        batch: List[Dict[str, Any]],
        llm: Optional[Any] = None,
    ) -> GenerationMetrics:
        """Evaluate a batch of {query, answer, context} records."""
        if not batch:
            return GenerationMetrics(0.0, 0.0, 0)

        faith_scores = [
            self.evaluate_faithfulness(b["answer"], b["context"], query=b.get("query", ""), llm=llm)
            for b in batch
        ]
        rel_scores = [self.evaluate_relevance(b["query"], b["answer"]) for b in batch]

        return GenerationMetrics(
            avg_faithfulness=round(sum(faith_scores) / len(batch), 4),
            avg_relevance=round(sum(rel_scores) / len(batch), 4),
            num_evaluations=len(batch),
        )

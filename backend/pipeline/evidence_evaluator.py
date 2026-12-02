"""Evidence Evaluator and Answerability Gating based on observable signals."""

import re
import math
import logging
from dataclasses import dataclass
from typing import List, Dict, Any, Optional, Tuple
from .structured_contract import EvidenceState, EvidenceSignals

logger = logging.getLogger(__name__)

@dataclass
class EvaluationGateResult:
    """Outcome of the Evidence Evaluator / Answerability Gate."""
    state: EvidenceState
    confidence_score: float
    confidence_label: str
    signals: EvidenceSignals
    resolved_chunks: List[Any]
    conflict_notes: Optional[str] = None
    unsupported_aspects: Optional[str] = None

class EvidenceEvaluator:
    """
    Evaluates retrieved evidence using observable signals:
    - Reranker cross-encoder scores
    - Lexical coverage of distinctive query concepts
    - Source count & distribution
    - Contradiction / Conflict detection between multiple sources
    - Metadata freshness and version authority
    """

    # Scoring thresholds for answerability gate
    SUFFICIENT_RERANK_THRESHOLD = 0.40  # Positive cross-encoder logit or strong lexical overlap
    MIN_QUESTION_COVERAGE = 0.50        # At least 50% of query concepts present in evidence
    INSUFFICIENT_RERANK_THRESHOLD = -1.5

    @classmethod
    def _extract_chunk_text(cls, c: Any) -> str:
        if isinstance(c, dict):
            if "text" in c: return str(c["text"])
            if "content" in c: return str(c["content"])
            if "snippet" in c: return str(c["snippet"])
            if "chunk" in c:
                inner = c["chunk"]
                if isinstance(inner, dict):
                    return str(inner.get("content", inner.get("text", "")))
                return getattr(inner, "content", getattr(inner, "text", ""))
            return ""
        if hasattr(c, "text"): return str(c.text)
        if hasattr(c, "content"): return str(c.content)
        if hasattr(c, "snippet"): return str(c.snippet)
        if hasattr(c, "chunk"):
            inner = c.chunk
            if isinstance(inner, dict):
                return str(inner.get("content", inner.get("text", "")))
            return getattr(inner, "content", getattr(inner, "text", ""))
        return ""

    @classmethod
    def _extract_chunk_score(cls, c: Any) -> float:
        if isinstance(c, dict):
            return float(c.get("rerank_score", c.get("score", c.get("fusion_score", 0.0))))
        return float(getattr(c, "rerank_score", getattr(c, "score", getattr(c, "fusion_score", 0.0))))

    @classmethod
    def _extract_chunk_meta(cls, c: Any) -> Dict[str, Any]:
        if isinstance(c, dict):
            return dict(c.get("metadata") or {})
        return dict(getattr(c, "metadata", {}) or {})

    @classmethod
    def evaluate(
        cls,
        query: str,
        candidates: List[Any],
        query_info: Optional[Dict[str, Any]] = None,
        llm: Optional[Any] = None,
    ) -> EvaluationGateResult:
        """Run evidence evaluation gate on retrieved candidate chunks."""
        if not candidates:
            return EvaluationGateResult(
                state=EvidenceState.INSUFFICIENT,
                confidence_score=0.0,
                confidence_label="Limited information available",
                signals=EvidenceSignals(
                    reranker_top_score=-9.0,
                    source_count=0,
                    agreement_state="isolated",
                    question_coverage=0.0
                ),
                resolved_chunks=[]
            )

        # 1. Inspect Reranker Scores
        top_chunk = candidates[0]
        top_score = cls._extract_chunk_score(top_chunk)

        # 2. Extract distinctive query terms
        stop_words = {
            "what", "when", "where", "which", "who", "whom", "why", "how",
            "the", "and", "for", "with", "about", "is", "are", "was", "were",
            "been", "being", "have", "has", "had", "can", "could", "does", "did",
            "will", "would", "shall", "should", "our", "your", "tell", "please"
        }
        raw_words = re.findall(r"\b[a-zA-Z0-9_\-\$]{3,}\b", query.lower())
        distinctive_q_terms = [w for w in raw_words if w not in stop_words and not w.isdigit()]
        if not distinctive_q_terms:
            distinctive_q_terms = [w for w in raw_words if w not in stop_words]

        # 3. Measure Question Coverage in Retrieved Evidence
        combined_text = " ".join([cls._extract_chunk_text(c) for c in candidates]).lower()
        matched_terms = [t for t in distinctive_q_terms if t in combined_text]
        coverage = len(matched_terms) / max(1, len(distinctive_q_terms))

        # Check for numbers if question asks for numbers/costs/dates
        has_num_grounding = bool(re.search(r"\d", combined_text))

        # 4. Conflict / Contradiction Detection
        has_conflict, conflict_notes, resolved_chunks = cls._detect_conflicts(query, candidates, llm=llm)

        # 5. Determine Evidence State & Calibrated Confidence
        if has_conflict and not conflict_notes.startswith("Resolved"):
            # Genuine unresolved conflicting documents
            calibrated_score = 0.50
            return EvaluationGateResult(
                state=EvidenceState.CONFLICTING,
                confidence_score=calibrated_score,
                confidence_label="Conflicting company sources",
                signals=EvidenceSignals(
                    reranker_top_score=round(float(top_score), 4),
                    source_count=len(candidates),
                    agreement_state="conflicting",
                    has_numerical_grounding=has_num_grounding,
                    question_coverage=round(coverage, 2)
                ),
                resolved_chunks=candidates,
                conflict_notes=conflict_notes
            )

        # Insufficient check: Very negative rerank score or minimal query term coverage
        if top_score < cls.INSUFFICIENT_RERANK_THRESHOLD or coverage < 0.30:
            return EvaluationGateResult(
                state=EvidenceState.INSUFFICIENT,
                confidence_score=0.15,
                confidence_label="Limited information available",
                signals=EvidenceSignals(
                    reranker_top_score=round(float(top_score), 4),
                    source_count=len(candidates),
                    agreement_state="isolated",
                    has_numerical_grounding=has_num_grounding,
                    question_coverage=round(coverage, 2)
                ),
                resolved_chunks=[]
            )

        # Partial check: Some terms matched, but critical conditions missing
        if coverage < cls.MIN_QUESTION_COVERAGE or (top_score < cls.SUFFICIENT_RERANK_THRESHOLD and coverage < 0.70):
            missing_terms = [t for t in distinctive_q_terms if t not in matched_terms]
            unsupported = f"Evidence does not specify details for: {', '.join(missing_terms)}" if missing_terms else None
            return EvaluationGateResult(
                state=EvidenceState.PARTIAL,
                confidence_score=0.60,
                confidence_label="Limited information available",
                signals=EvidenceSignals(
                    reranker_top_score=round(float(top_score), 4),
                    source_count=len(candidates),
                    agreement_state="consistent",
                    has_numerical_grounding=has_num_grounding,
                    question_coverage=round(coverage, 2)
                ),
                resolved_chunks=resolved_chunks or candidates[:2],
                unsupported_aspects=unsupported
            )

        # Sufficient evidence
        # Map top score through calibrated sigmoid
        clipped = max(min(float(top_score), 10.0), -10.0)
        calibrated_score = 1.0 / (1.0 + math.exp(-clipped * 2.0))
        calibrated_score = round(max(0.5, min(0.99, calibrated_score)), 4)

        return EvaluationGateResult(
            state=EvidenceState.SUFFICIENT,
            confidence_score=calibrated_score,
            confidence_label="Answer based on company sources",
            signals=EvidenceSignals(
                reranker_top_score=round(float(top_score), 4),
                source_count=len(resolved_chunks or candidates),
                agreement_state="consistent",
                has_numerical_grounding=has_num_grounding,
                question_coverage=round(coverage, 2)
            ),
            resolved_chunks=resolved_chunks or candidates[:3]
        )

    @staticmethod
    def _extract_version_key(meta: Dict[str, Any]) -> str:
        """Return sortable ISO-like date/version string from metadata if present."""
        for key in ("effective_date", "modified_at", "modified_time", "last_crawled_at"):
            val = meta.get(key)
            if val:
                m = re.search(r"(\d{4}(?:-\d{2}-\d{2})?)", str(val))
                if m:
                    return m.group(1)
        return ""

    @classmethod
    def _detect_conflicts(
        cls,
        query: str,
        candidates: List[Any],
        llm: Optional[Any] = None,
    ) -> Tuple[bool, Optional[str], List[Any]]:
        """
        Detect contradictory factual assertions across retrieved chunks.
        1. Generalized quantitative claim comparison across shared topic+unit pairs
           (days, months, hours, %, currencies) with dynamic recency resolution.
        2. Optional structured LLM/NLI contradiction verification for semantic conflicts.
        """
        if len(candidates) < 2:
            return False, None, candidates

        texts = [cls._extract_chunk_text(c) for c in candidates]
        meta_list = [cls._extract_chunk_meta(c) for c in candidates]

        # Generalized quantitative claim extractor: pairs nearby domain topic keywords + numeric unit
        topic_words = (
            "notice", "probation", "leave", "warranty", "sla", "uptime", "retention",
            "timeout", "price", "cost", "fee", "discount", "limit", "budget", "timeline", "refund",
        )
        unit_pattern = re.compile(
            r"(?:(?P<curr>[$₹€£])\s*(?P<cval>\d[\d,]*(?:\.\d+)?)"
            r"|(?P<val>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>%|percent|calendar\s+days?|working\s+days?|days?|months?|years?|hours?))",
            re.I,
        )

        # Map (topic, normalized_unit) -> list of (candidate_idx, normalized_number, raw_phrase)
        claims: Dict[Tuple[str, str], List[Tuple[int, str, str]]] = {}
        for idx, text in enumerate(texts):
            for match in unit_pattern.finditer(text):
                raw_val = (match.group("cval") or match.group("val") or "").replace(",", "")
                raw_unit = (match.group("curr") or match.group("unit") or "").lower().strip()
                norm_unit = re.sub(r"^(?:calendar|working)\s+", "", raw_unit).rstrip("s")
                if norm_unit == "percent":
                    norm_unit = "%"
                start = max(0, match.start() - 60)
                end = min(len(text), match.end() + 40)
                window_lower = text[start:end].lower()
                matched_topics = [t for t in topic_words if re.search(rf"\b{t}\b", window_lower)]
                for topic in matched_topics:
                    claims.setdefault((topic, norm_unit), []).append((idx, raw_val, match.group(0)))

        for (topic, norm_unit), entries in claims.items():
            by_idx: Dict[int, set] = {}
            for idx, val, _ in entries:
                by_idx.setdefault(idx, set()).add(val)
            distinct_indices = list(by_idx.keys())
            if len(distinct_indices) < 2:
                continue
            first_idx = distinct_indices[0]
            first_vals = by_idx[first_idx]
            for other_idx in distinct_indices[1:]:
                other_vals = by_idx[other_idx]
                if first_vals == other_vals:
                    continue
                # Disregard if both chunks are from the same document (e.g., tiered pricing or probation vs post-confirmation)
                doc0 = getattr(candidates[first_idx], "doc_id", None) or meta_list[first_idx].get("doc_id")
                doc1 = getattr(candidates[other_idx], "doc_id", None) or meta_list[other_idx].get("doc_id")
                if doc0 and doc1 and doc0 == doc1:
                    continue

                ver0 = cls._extract_version_key(meta_list[first_idx])
                ver1 = cls._extract_version_key(meta_list[other_idx])
                if ver0 and ver1 and ver0 != ver1:
                    winner = first_idx if ver0 > ver1 else other_idx
                    win_ver, old_ver = (ver0, ver1) if ver0 > ver1 else (ver1, ver0)
                    return False, f"Resolved: Prioritized {win_ver} source over {old_ver} for '{topic}'.", [candidates[winner]]

                notes = (
                    f"Retrieved sources contain conflicting '{topic}' values: "
                    f"Source 1 states {', '.join(sorted(first_vals))} {norm_unit}, "
                    f"whereas Source 2 states {', '.join(sorted(other_vals))} {norm_unit}."
                )
                return True, notes, candidates

        # Optional semantic NLI / LLM contradiction verifier across distinct sources
        if llm is not None and hasattr(llm, "generate_structured") and getattr(llm, "provider", "mock") != "mock":
            distinct_docs = {
                (getattr(c, "doc_id", None) or meta_list[i].get("doc_id") or f"src_{i}")
                for i, c in enumerate(candidates[:3])
            }
            if len(distinct_docs) >= 2:
                passages = "\n\n".join(
                    f"[{i}] (date={cls._extract_version_key(meta_list[i]) or 'unknown'}): {texts[i][:500]}"
                    for i in range(min(3, len(candidates)))
                )
                schema = {
                    "type": "object",
                    "properties": {
                        "has_conflict": {"type": "boolean"},
                        "resolved_by_recency": {"type": "boolean"},
                        "winning_index": {"type": ["integer", "null"]},
                        "conflict_summary": {"type": "string"},
                    },
                    "required": ["has_conflict", "resolved_by_recency", "conflict_summary"],
                }
                prompt = (
                    f"USER QUESTION: {query}\n\n"
                    f"PASSAGES:\n{passages}\n\n"
                    "Do these passages directly contradict each other on the answer to the user's question? "
                    "Only report has_conflict=true for genuine factual contradictions (not complementary details)."
                )
                try:
                    verdict = llm.generate_structured(prompt, json_schema=schema, timeout=4.0)
                    if isinstance(verdict, dict) and verdict.get("has_conflict"):
                        win_idx = verdict.get("winning_index")
                        if verdict.get("resolved_by_recency") and isinstance(win_idx, int) and 0 <= win_idx < len(candidates):
                            return False, f"Resolved: {verdict.get('conflict_summary', 'Newer source prioritized.')}", [candidates[win_idx]]
                        summary = verdict.get("conflict_summary") or "Retrieved documents contain conflicting statements."
                        return True, summary, candidates
                except Exception as e:
                    logger.debug(f"LLM conflict check skipped: {e}")

        return False, None, candidates

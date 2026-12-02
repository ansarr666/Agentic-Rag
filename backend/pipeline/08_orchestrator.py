"""08_ORCHESTRATOR: Agentic RAG Pipeline with Tool Routing, Evidence Gating, and Structured Output."""

import os
import re
import time
import json
import importlib
import logging
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Callable, Iterator

# Dynamically import numbered pipeline stages
_ingest_mod = importlib.import_module(".01_ingestion", package=__package__)
DocumentConnector = _ingest_mod.DocumentConnector
PostgreSQLConnector = _ingest_mod.PostgreSQLConnector
LoadedDocument = _ingest_mod.LoadedDocument

_prep_mod = importlib.import_module(".02_preprocessing", package=__package__)
DocumentPreprocessor = _prep_mod.DocumentPreprocessor

_chunk_mod = importlib.import_module(".03_chunking", package=__package__)
RecursiveChunker = _chunk_mod.RecursiveChunker
DocumentChunk = _chunk_mod.DocumentChunk

_emb_mod = importlib.import_module(".04_embeddings_and_vector_db", package=__package__)
EmbeddingProvider = _emb_mod.EmbeddingProvider
EmbeddingCache = _emb_mod.EmbeddingCache
VectorStore = _emb_mod.VectorStore
create_vector_store = _emb_mod.create_vector_store

_bm_mod = importlib.import_module(".05_bm25_index", package=__package__)
BM25Index = _bm_mod.BM25Index

_ret_mod = importlib.import_module(".06_hybrid_retrieval", package=__package__)
QueryEngine = _ret_mod.QueryEngine
HybridRetriever = _ret_mod.HybridRetriever
CrossEncoderReranker = _ret_mod.CrossEncoderReranker
ContextualCompressor = _ret_mod.ContextualCompressor
RetrievedCandidate = _ret_mod.RetrievedCandidate

_gen_mod = importlib.import_module(".07_llm_and_citations", package=__package__)
LLMProvider = _gen_mod.LLMProvider
GroundedGenerator = _gen_mod.GroundedGenerator
RAGResponse = _gen_mod.RAGResponse
Citation = _gen_mod.Citation
generate_alternative_suggestions = _gen_mod.generate_alternative_suggestions
is_pure_english = _gen_mod.is_pure_english
DEFAULT_ENGLISH_SUGGESTIONS = _gen_mod.DEFAULT_ENGLISH_SUGGESTIONS

# Import core tools, router, evaluator, and structured contracts
from .tools.calculator import CalculatorTool
from .tools.web_search import WebSearchTool
from .drive_sync import drive_files_dir, drive_display_names
from .website_sync import (
    website_pages_dir, website_page_metadata, WebsiteManifest, website_dir,
    live_fetch_enabled, is_time_sensitive, is_stale, fetch_live_page,
    is_contact_question, load_contact_details,
)
from .agent_router import AgentRouter, RoutingDecision, detect_small_talk, SMALL_TALK_REPLIES
from .guardrails import GuardrailEvaluator, GuardrailAction
from .semantic_cache import SemanticCache
from .evidence_evaluator import EvidenceEvaluator
from .telemetry import trace_span, record_query_metric, current_trace_id
from .structured_contract import (
    AgentResponseContract,
    AgentDecision,
    EvidenceState,
    SourceItem,
    ExecutionStep,
    EvidenceSignals,
    validate_or_repair_response
)

logger = logging.getLogger(__name__)

@dataclass
class IngestionSummary:
    """Summary of the document ingestion run."""
    total_documents: int
    total_chunks: int
    total_tokens: int
    duration_seconds: float
    vector_index_path: str
    bm25_index_path: str
    doc_chunk_ids: Dict[str, List[str]] = field(default_factory=dict)

class IngestionPipeline:
    """Complete offline pipeline: Load -> Preprocess -> Chunk -> Dual-Index."""

    def __init__(self, config: Dict[str, Any], project_root: Optional[Path] = None,
                 embedder: Optional[Any] = None):
        self.config = config
        self.root = project_root or Path(__file__).parent.parent.resolve()

        paths = config.get("paths", {})
        knowledge_cfg = config.get("knowledge", {})
        self.raw_dirs = [
            (self.root / paths.get("raw_data_dir", "data/raw"), ["admin"]),
            (self.root / paths.get("documents_dir", "documents"), ["admin"]),
            (self.root / knowledge_cfg.get("public_dir", "data/public"), ["prospect", "admin"]),
            # Files mirrored from the shared Google Drive folder are public by design.
            (drive_files_dir(self.root), ["prospect", "admin"]),
            # Clean Markdown copies of the public website.
            (website_pages_dir(self.root), ["prospect", "admin"]),
        ]
        self.indices_dir = self.root / paths.get("indices_dir", "data/indices")
        self.processed_dir = self.root / paths.get("processed_data_dir", "data/processed")
        self.vector_store_dir = self.root / paths.get("vector_store_dir", "data/indices/vector_store")
        self.bm25_index_file = self.root / paths.get("bm25_index_file", "data/indices/bm25_index.json")

        self.processed_dir.mkdir(parents=True, exist_ok=True)

        prep_cfg = config.get("preprocessing", {})
        chunk_cfg = config.get("chunking", {})
        emb_cfg = config.get("models", {}).get("embedding", {})

        supported_exts = prep_cfg.get("supported_extensions", [".txt", ".pdf", ".md", ".docx", ".html", ".htm"])
        multimodal_env = os.getenv("MULTIMODAL_INGEST_ENABLED")
        multimodal_flag = (
            multimodal_env.strip().lower() in ("1", "true", "yes")
            if multimodal_env is not None and multimodal_env.strip() != ""
            else bool(prep_cfg.get("multimodal_pdf_fallback", False))
        )
        self.connector = DocumentConnector(
            supported_extensions=supported_exts,
            multimodal_fallback=multimodal_flag,
            min_page_chars=int(prep_cfg.get("multimodal_min_page_chars", 50)),
            vision_model=prep_cfg.get("multimodal_vision_model", "gemini-2.0-flash"),
        )
        self.pg_connector = PostgreSQLConnector()
        self.preprocessor = DocumentPreprocessor(
            strip_html=prep_cfg.get("strip_html_tags", True),
            normalize_unicode=prep_cfg.get("normalize_unicode", True)
        )
        self.chunker = RecursiveChunker(
            chunk_size=chunk_cfg.get("chunk_size", 512),
            chunk_overlap=chunk_cfg.get("chunk_overlap", 64),
            separators=chunk_cfg.get("separators", None)
        )
        # Reuse the running app's model when given one, so syncing never loads a second copy.
        self.embedder = embedder or EmbeddingProvider(
            provider=emb_cfg.get("provider", "sentence-transformers"),
            model_name=emb_cfg.get("model_name", "all-MiniLM-L6-v2"),
            dimension=emb_cfg.get("dimension", 384),
            batch_size=emb_cfg.get("batch_size", 32)
        )
        self.vector_store = create_vector_store(
            config,
            storage_dir=self.vector_store_dir,
            dimension=emb_cfg.get("dimension", 384),
        )
        self.bm25_index = BM25Index()

    def run(self, include_postgres: bool = False, pg_table: str = "documents") -> IngestionSummary:
        """Run full document ingestion and index building."""
        start = time.perf_counter()

        # 1. Load files from local folders with deduplication
        raw_docs: List[LoadedDocument] = []
        seen_hashes = set()
        for d, audience in self.raw_dirs:
            if d.exists():
                for doc in self.connector.load_directory(d):
                    doc_hash = DocumentPreprocessor.compute_hash(doc.content)
                    if doc_hash not in seen_hashes:
                        seen_hashes.add(doc_hash)
                        doc.metadata["audience"] = audience
                        raw_docs.append(doc)

        # Optional PostgreSQL ingest
        if include_postgres:
            pg_docs = self.pg_connector.fetch_documents(table_name=pg_table)
            raw_docs.extend(pg_docs)

        logger.info(f"Loaded {len(raw_docs)} documents.")

        # 2. Preprocess, parse, chunk
        all_chunks: List[DocumentChunk] = []
        parent_docs: Dict[str, str] = {}
        drive_names = drive_display_names(self.root)
        site_pages = website_page_metadata(self.root)
        site_dir = str(website_pages_dir(self.root).resolve())
        doc_chunk_ids: Dict[str, List[str]] = {}

        for doc in raw_docs:
            sections = self.preprocessor.parse_sections(doc.content)
            clean_body = "\n\n".join(self.preprocessor.normalize_text(s.content) for s in sections)
            meta = self.preprocessor.enrich_metadata(clean_body, doc.metadata)
            meta["filename"] = doc.filename
            meta["source_path"] = doc.source_path
            meta["access_roles"] = ["all", "employee", "admin"] # Default public employee access
            meta.setdefault("audience", ["admin"])
            if doc.filename in drive_names:
                meta["title"] = drive_names[doc.filename]
                meta["source_type"] = "google_drive"
            elif doc.filename in site_pages and str(Path(doc.source_path).resolve()).startswith(site_dir):
                page = site_pages[doc.filename]
                meta["title"] = page["title"]
                meta["source_type"] = "website"
                meta["source_url"] = page["source_url"]
                meta["last_crawled_at"] = page["last_crawled_at"]

            parent_docs[doc.filename] = clean_body

            doc_chunks = self.chunker.chunk_document(clean_body, doc_id=doc.filename, base_metadata=meta)
            doc_chunk_ids[doc.filename] = [c.chunk_id for c in doc_chunks]
            all_chunks.extend(doc_chunks)

        logger.info(f"Generated {len(all_chunks)} chunks.")

        # Save processed chunks for inspection
        with open(self.processed_dir / "chunks.json", "w", encoding="utf-8") as f:
            json.dump([{"chunk_id": c.chunk_id, "doc_id": c.doc_id, "text": c.text, "metadata": c.metadata} for c in all_chunks], f, indent=2)

        # 3. Build Vector & BM25 Indices (always, so removed documents disappear too).
        # Only chunk texts not seen before are embedded; the rest come from the cache.
        texts = [c.text for c in all_chunks]
        cache = EmbeddingCache(self.indices_dir, self.embedder.identity)
        embeddings = cache.embed(self.embedder, texts) if texts else []
        self.vector_store.build(
            all_chunks, embeddings, parent_docs=parent_docs,
            embedder_id=self.embedder.identity
        )
        self.bm25_index.build(all_chunks)
        self.bm25_index.save(self.bm25_index_file)
        cache.save(texts)

        elapsed = time.perf_counter() - start
        total_tokens = sum(c.token_count for c in all_chunks)

        return IngestionSummary(
            total_documents=len(raw_docs),
            total_chunks=len(all_chunks),
            total_tokens=total_tokens,
            duration_seconds=round(elapsed, 3),
            vector_index_path=str(self.vector_store_dir),
            bm25_index_path=str(self.bm25_index_file),
            doc_chunk_ids=doc_chunk_ids,
        )

class RAGPipeline:
    """Complete Agentic Pipeline with Tool Routing, Evidence Gating, and Strict Structured Output."""

    def __init__(self, config: Dict[str, Any], project_root: Optional[Path] = None):
        self.config = config
        self.root = project_root or Path(__file__).parent.parent.resolve()

        paths = config.get("paths", {})
        self.vector_store_dir = self.root / paths.get("vector_store_dir", "data/indices/vector_store")
        self.bm25_index_file = self.root / paths.get("bm25_index_file", "data/indices/bm25_index.json")

        emb_cfg = config.get("models", {}).get("embedding", {})
        rerank_cfg = config.get("models", {}).get("reranker", {})
        llm_cfg = config.get("models", {}).get("llm", {})
        ret_cfg = config.get("retrieval", {})

        self._config = config
        self.embedder = EmbeddingProvider(
            provider=emb_cfg.get("provider", "sentence-transformers"),
            model_name=emb_cfg.get("model_name", "all-MiniLM-L6-v2"),
            dimension=emb_cfg.get("dimension", 384)
        )
        self.vector_store = create_vector_store(
            config,
            storage_dir=self.vector_store_dir,
            dimension=emb_cfg.get("dimension", 384),
        )
        self.bm25_index = BM25Index()

        vec_loaded = self.vector_store.load()
        bm_loaded = self.bm25_index.load(self.bm25_index_file)
        if vec_loaded:
            self.vector_store.check_embedder(self.embedder.identity)

        if not vec_loaded or not bm_loaded:
            logger.warning(
                "Indices not found or empty. Please run 'python main.py --mode ingest' first to index documents."
            )

        self._ret_cfg = ret_cfg
        self.retriever = self._make_retriever(self.vector_store, self.bm25_index)
        self.reranker = CrossEncoderReranker(
            model_name=rerank_cfg.get("model_name", "cross-encoder/ms-marco-MiniLM-L-6-v2")
        )
        self.generator = GroundedGenerator(
            llm=LLMProvider(
                provider=llm_cfg.get("provider", "mock"),
                model_name=llm_cfg.get("model_name", "gemini-flash-lite-latest"),
                temperature=llm_cfg.get("temperature", 0.1),
                timeout_seconds=llm_cfg.get("timeout_seconds", 10)
            ),
            embedder=self.embedder
        )
        self.top_k = ret_cfg.get("top_k_vector", 10)
        self.top_n = rerank_cfg.get("top_n", 3)
        comp_cfg = ret_cfg.get("compression", {})
        self.compressor = ContextualCompressor(
            reranker=self.reranker,
            enabled=comp_cfg.get("enabled", True),
            mode=comp_cfg.get("mode", "local"),
            min_chunk_score=comp_cfg.get("min_chunk_score", -2.0),
            relative_score_margin=comp_cfg.get("relative_score_margin", 6.5),
            sentence_threshold=comp_cfg.get("sentence_threshold", 0.0),
            max_units_per_chunk=comp_cfg.get("max_units_per_chunk", 4),
        )

        # Initialize First-Class Agent Tools
        self.calculator = CalculatorTool
        self.web_search = WebSearchTool
        self.semantic_cache = SemanticCache(similarity_threshold=0.92, ttl_seconds=86400.0, max_entries=500)

    def _make_retriever(self, vector_store: Any, bm25_index: Any) -> Any:
        ret_cfg = self._ret_cfg
        return HybridRetriever(
            vector_store=vector_store,
            bm25_index=bm25_index,
            embedder=self.embedder,
            fusion_method=ret_cfg.get("fusion_method", "rrf"),
            rrf_k=ret_cfg.get("rrf_k", 60),
            vector_weight=ret_cfg.get("vector_weight", 0.6),
            bm25_weight=ret_cfg.get("bm25_weight", 0.4)
        )

    def reload_indexes(self) -> bool:
        """Load freshly built indexes from disk and swap them in without a restart.

        Requests already running keep the old retriever; new requests use the new one.
        Returns False (and keeps the current index) if the files on disk look inconsistent.
        """
        vector_store = create_vector_store(
            self._config,
            storage_dir=self.vector_store_dir,
            dimension=self.embedder.dimension,
        )
        bm25_index = BM25Index()
        if not vector_store.load() or not bm25_index.load(self.bm25_index_file):
            logger.warning("Index reload skipped: index files could not be loaded.")
            return False
        n = len(vector_store.chunks)
        emb_mismatch = (
            not getattr(vector_store, "is_remote", False)
            and vector_store.embeddings.shape[0] != n
        )
        if emb_mismatch or len(bm25_index.chunks) != n:
            logger.warning("Index reload skipped: vector and keyword indexes do not match yet.")
            return False
        vector_store.check_embedder(self.embedder.identity)

        retriever = self._make_retriever(vector_store, bm25_index)
        self.vector_store, self.bm25_index, self.retriever = vector_store, bm25_index, retriever
        self.semantic_cache.clear()  # cached answers may be based on old documents
        logger.info("Knowledge index reloaded: %d chunks.", n)
        return True

    @staticmethod
    def _build_access_filter(
        persona: str = "admin",
        user_role: str = "employee",
        user_groups: Optional[List[str]] = None,
    ) -> Callable[[Dict[str, Any]], bool]:
        """Return a metadata predicate enforcing audience/RBAC rules before top-K selection."""
        groups_lower = {g.lower() for g in (user_groups or [])}
        role_lower = (user_role or "employee").lower()

        def _is_permitted(meta: Dict[str, Any]) -> bool:
            c_meta = meta or {}
            if persona == "prospect":
                audience = c_meta.get("audience", ["admin"])
                return "prospect" in audience
            allowed_roles = c_meta.get("access_roles", ["all", "employee"])
            return (
                role_lower == "admin"
                or "all" in allowed_roles
                or role_lower in allowed_roles
                or any(g in allowed_roles for g in groups_lower)
            )

        _is_permitted._filter_spec = {
            "persona": persona,
            "user_role": role_lower,
            "user_groups": sorted(groups_lower),
        }
        return _is_permitted

    def _retrieve_and_expand(
        self,
        queries: List[str],
        rerank_query: str,
        access_filter: Callable[[Dict[str, Any]], bool],
    ) -> tuple:
        """Run hybrid retrieval across one or more queries, dedupe, rerank, and expand context."""
        raw_by_id: Dict[str, Any] = {}
        for q_text in queries:
            q_text = (q_text or "").strip()
            if not q_text:
                continue
            for cand in self.retriever.retrieve(q_text, top_k=self.top_k, filter_fn=access_filter):
                prev = raw_by_id.get(cand.chunk_id)
                if prev is None or cand.fusion_score > prev.fusion_score:
                    raw_by_id[cand.chunk_id] = cand
        candidates = list(raw_by_id.values())
        permitted = [c for c in candidates if access_filter(getattr(c, "metadata", {}))]
        top_chunks = self.reranker.rerank(rerank_query, permitted, top_n=self.top_n) if permitted else []
        if top_chunks and hasattr(self.retriever, "expand_candidates"):
            top_chunks = self.retriever.expand_candidates(
                top_chunks, window=1, max_chars=1500, filter_fn=access_filter
            )
        if top_chunks and getattr(self, "compressor", None) is not None:
            with trace_span("retrieval.contextual_compression") as comp_attrs:
                chars_in = sum(len(c.text) for c in top_chunks)
                chunks_in = len(top_chunks)
                llm_arg = self.generator.llm if self.compressor.mode != "local" else None
                top_chunks = self.compressor.compress(rerank_query, top_chunks, llm=llm_arg)
                chars_out = sum(len(c.text) for c in top_chunks)
                comp_attrs["chunks_in"] = chunks_in
                comp_attrs["chunks_out"] = len(top_chunks)
                comp_attrs["chars_in"] = chars_in
                comp_attrs["chars_out"] = chars_out
        return candidates, permitted, top_chunks

    def query(
        self,
        user_question: str,
        user_role: str = "employee",
        user_groups: Optional[List[str]] = None,
        persona: str = "admin"
    ) -> AgentResponseContract:
        """
        Agentic Decision Flow:
        User Question -> Intent Understanding -> Router -> Evidence Evaluation -> Fallback -> Output Schema Validation
        """
        start_time = time.perf_counter()
        trace: List[ExecutionStep] = []
        user_groups = user_groups or []

        # ── 0. Guardrails Gate: Prompt Injection, Off-Topic, Safety ──
        guard_res = GuardrailEvaluator.evaluate(user_question)
        if guard_res.action in (GuardrailAction.REFUSE_PROMPT_INJECTION, GuardrailAction.REFUSE_OFF_TOPIC):
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            trace.append(ExecutionStep(stage="guardrail_gate", status="completed", details=f"Blocked: {guard_res.category} ({guard_res.reason})", latency_ms=round(elapsed_ms, 2)))
            return AgentResponseContract(
                status="unanswerable",
                answer=guard_res.response or "This request is outside the authorized scope.",
                decision=AgentDecision.ABSTAIN,
                evidence_state=EvidenceState.INSUFFICIENT,
                sources=[],
                tools_used=[],
                confidence_label="Out of business scope",
                confidence_score=0.0,
                execution_trace=trace,
                latency_ms=round(elapsed_ms, 2),
                suggested_queries=guard_res.suggested_questions or []
            )

        # ── 0b. Small-talk gate: exact-match greetings/acks skip routing, retrieval and LLM ──
        small_talk = detect_small_talk(user_question)
        if small_talk:
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            trace.append(ExecutionStep(stage="small_talk_gate", status="completed", details=f"Intent: {small_talk}", latency_ms=round(elapsed_ms, 2)))
            return AgentResponseContract(
                status="answered",
                answer=SMALL_TALK_REPLIES[small_talk],
                decision=AgentDecision.SMALL_TALK,
                evidence_state=EvidenceState.SUFFICIENT,
                sources=[],
                tools_used=[],
                confidence_label="Direct response",
                confidence_score=1.0,
                execution_trace=trace,
                latency_ms=round(elapsed_ms, 2)
            )

        # ── 1. Understand Intent & Tool Planning (LLM planner + deterministic safety invariants) ──
        step_start = time.perf_counter()
        initial_route = AgentRouter.plan_tools(user_question, llm=self.generator.llm)
        step_lat = (time.perf_counter() - step_start) * 1000.0
        trace.append(ExecutionStep(
            stage="intent_routing",
            status="completed",
            details=f"Decision: {initial_route.decision.value} | Reason: {initial_route.reasoning}",
            latency_ms=round(step_lat, 2)
        ))

        # ── Branch A: Pure Deterministic Calculator ──
        if initial_route.decision == AgentDecision.CALCULATOR:
            calc_start = time.perf_counter()
            calc_res = self.calculator.extract_and_evaluate(user_question)
            calc_lat = (time.perf_counter() - calc_start) * 1000.0
            trace.append(ExecutionStep(
                stage="calculator_execution",
                status="completed" if calc_res.success else "failed",
                details=f"Expression: {calc_res.expression} -> {calc_res.formatted_result}",
                latency_ms=round(calc_lat, 2)
            ))

            total_lat = (time.perf_counter() - start_time) * 1000.0
            ans_text = calc_res.formatted_result
            if calc_res.steps:
                ans_text = f"**{calc_res.formatted_result}**\n\n*(Calculation: {calc_res.steps})*"

            return AgentResponseContract(
                status="answered" if calc_res.success else "error",
                answer=ans_text,
                decision=AgentDecision.CALCULATOR,
                evidence_state=EvidenceState.SUFFICIENT if calc_res.success else EvidenceState.INSUFFICIENT,
                sources=[],
                tools_used=["calculator"],
                confidence_label="Verified calculation performed",
                confidence_score=1.0 if calc_res.success else 0.0,
                execution_trace=trace,
                latency_ms=round(total_lat, 2)
            )

        # ── Branch B: Direct Authorized Web Search ──
        if initial_route.decision == AgentDecision.WEB_SEARCH:
            web_start = time.perf_counter()
            web_results = self.web_search.search(user_question)
            web_lat = (time.perf_counter() - web_start) * 1000.0
            trace.append(ExecutionStep(
                stage="web_search_execution",
                status="completed" if web_results else "failed",
                details=f"Retrieved {len(web_results)} external sources",
                latency_ms=round(web_lat, 2)
            ))

            if web_results:
                top_r = web_results[0]
                sources = [
                    SourceItem(
                        type="web_search",
                        document_id=r.domain,
                        title=r.title,
                        url=r.url,
                        snippet=r.snippet,
                        score=round(r.authority_score, 4),
                        authority=f"Domain: {r.domain} (Authority: {r.authority_score:.2f})"
                    )
                    for r in web_results
                ]

                # Synthesize verified external answer
                web_context = "\n\n".join([f"Source: {r.title} ({r.url})\nSnippet: {r.snippet}" for r in web_results])
                ans_prompt = f"EXTERNAL TECHNICAL SOURCES:\n{web_context}\n\nUSER QUESTION:\n{user_question}\n\nProvide an authoritative answer directly citing the external source."
                web_answer = self.generator.llm.generate(ans_prompt)
                if not web_answer or "do not specify" in web_answer.lower():
                    web_answer = f"According to verified documentation ({top_r.domain}):\n\n{top_r.snippet}"

                total_lat = (time.perf_counter() - start_time) * 1000.0
                return AgentResponseContract(
                    status="answered",
                    answer=web_answer,
                    decision=AgentDecision.WEB_SEARCH,
                    evidence_state=EvidenceState.SUFFICIENT,
                    sources=sources,
                    tools_used=["web_search"],
                    confidence_label="Additional source used (Public Documentation)",
                    confidence_score=round(top_r.authority_score, 4),
                    citations=[{"chunk_id": s.document_id, "doc_id": s.title, "snippet": s.snippet, "score": s.score} for s in sources],
                    execution_trace=trace,
                    latency_ms=round(total_lat, 2)
                )

        # ── 2. Search Internal Knowledge (Vector + BM25 + Cross-Encoder) ──
        ret_start = time.perf_counter()
        q_info = QueryEngine.process_query(user_question)
        corrected = q_info.get("corrected_query", q_info["cleaned_query"])
        rerank_q = q_info.get("rerank_query", corrected)
        did_you_mean = q_info.get("did_you_mean")

        access_filter = self._build_access_filter(
            persona=persona,
            user_role=user_role,
            user_groups=user_groups,
        )
        search_queries = [corrected] + [sq for sq in initial_route.sub_queries if sq.lower() != corrected.lower()]
        candidates, permitted_candidates, top_chunks = self._retrieve_and_expand(
            search_queries, rerank_q, access_filter
        )
        ret_lat = (time.perf_counter() - ret_start) * 1000.0
        trace.append(ExecutionStep(
            stage="internal_knowledge_search",
            status="completed",
            details=f"Retrieved {len(candidates)} raw candidates -> {len(permitted_candidates)} RBAC permitted -> {len(top_chunks)} reranked",
            latency_ms=round(ret_lat, 2)
        ))

        # ── 3. Evaluate Retrieved Evidence (Answerability Gate) ──
        eval_start = time.perf_counter()
        ev_eval = EvidenceEvaluator.evaluate(user_question, top_chunks, query_info=q_info, llm=self.generator.llm)
        eval_lat = (time.perf_counter() - eval_start) * 1000.0
        trace.append(ExecutionStep(
            stage="evidence_evaluation",
            status="completed",
            details=f"State: {ev_eval.state.value.upper()} (Top score: {ev_eval.signals.reranker_top_score:.2f})",
            latency_ms=round(eval_lat, 2)
        ))

        # ── 3b. Self-Corrective Query Reformulation Retry (when initial evidence missed) ──
        if ev_eval.state in (EvidenceState.INSUFFICIENT, EvidenceState.PARTIAL):
            alt_queries = AgentRouter.reformulate_query(user_question, llm=self.generator.llm)
            if alt_queries:
                retry_cands, retry_perm, retry_chunks = self._retrieve_and_expand(
                    alt_queries, rerank_q, access_filter
                )
                if retry_chunks:
                    retry_eval = EvidenceEvaluator.evaluate(
                        user_question, retry_chunks, query_info=q_info, llm=self.generator.llm
                    )
                    if retry_eval.state == EvidenceState.SUFFICIENT or (
                        ev_eval.state == EvidenceState.INSUFFICIENT and retry_eval.state != EvidenceState.INSUFFICIENT
                    ):
                        candidates, permitted_candidates, top_chunks, ev_eval = (
                            retry_cands, retry_perm, retry_chunks, retry_eval
                        )
                        trace.append(ExecutionStep(
                            stage="self_corrective_retrieval",
                            status="completed",
                            details=f"Reformulated {alt_queries} -> State: {ev_eval.state.value.upper()}",
                        ))

        # ── 4. Determine Fallback if Evidence is Insufficient ──
        if ev_eval.state in [EvidenceState.INSUFFICIENT, EvidenceState.PARTIAL]:
            # Drive documents are already part of the index, so there is no live Drive fallback.
            google_drive_available = False
            fallback_decision, fallback_reason = AgentRouter.evaluate_fallback(
                initial_route=initial_route,
                evidence_state=ev_eval.state.value,
                query=user_question,
                google_drive_available=google_drive_available
            )
            trace.append(ExecutionStep(
                stage="fallback_routing",
                status="completed",
                details=f"Evaluated fallback: {fallback_decision.value} | {fallback_reason}"
            ))

            # Option B: Fallback to Authoritative Web Search (ONLY if permitted and not confidential)
            if fallback_decision == AgentDecision.WEB_SEARCH and initial_route.web_search_allowed:
                web_start = time.perf_counter()
                web_hits = self.web_search.search(user_question)
                web_lat = (time.perf_counter() - web_start) * 1000.0

                if web_hits:
                    trace.append(ExecutionStep(
                        stage="web_search_fallback",
                        status="completed",
                        details=f"Retrieved {len(web_hits)} external sources",
                        latency_ms=round(web_lat, 2)
                    ))
                    sources = [
                        SourceItem(
                            type="web_search",
                            document_id=r.domain,
                            title=r.title,
                            url=r.url,
                            snippet=r.snippet,
                            score=r.authority_score,
                            authority=r.domain
                        )
                        for r in web_hits
                    ]
                    top_web = web_hits[0]
                    total_lat = (time.perf_counter() - start_time) * 1000.0
                    return AgentResponseContract(
                        status="answered",
                        answer=f"Verified external reference ({top_web.domain}):\n\n{top_web.snippet}",
                        decision=AgentDecision.WEB_SEARCH,
                        evidence_state=EvidenceState.PARTIAL,
                        sources=sources,
                        tools_used=["knowledge_search", "web_search"],
                        confidence_label="Additional source used",
                        confidence_score=round(top_web.authority_score, 4),
                        citations=[{"chunk_id": s.document_id, "doc_id": s.title, "snippet": s.snippet, "score": s.score} for s in sources],
                        execution_trace=trace,
                        latency_ms=round(total_lat, 2)
                    )

            # Option C: Clean Abstention (Anti-Hallucination)
            total_lat = (time.perf_counter() - start_time) * 1000.0
            return AgentResponseContract(
                status="unanswerable",
                answer="The available company knowledge does not contain enough information to answer this.",
                decision=AgentDecision.ABSTAIN,
                evidence_state=EvidenceState.INSUFFICIENT,
                sources=[],
                tools_used=["knowledge_search"],
                confidence_label="Limited information available",
                confidence_score=0.10,
                execution_trace=trace,
                latency_ms=round(total_lat, 2)
            )

        # ── 5. Handle Conflicting Evidence ──
        if ev_eval.state == EvidenceState.CONFLICTING and ev_eval.conflict_notes:
            total_lat = (time.perf_counter() - start_time) * 1000.0
            sources = [
                SourceItem(
                    type="internal_document",
                    document_id=c.doc_id,
                    title=c.doc_id,
                    snippet=c.text[:140] + "...",
                    score=getattr(c, "rerank_score", 0.0)
                )
                for c in ev_eval.resolved_chunks[:2]
            ]
            ans = f"**Conflicting Company Documentation Detected**\n\n{ev_eval.conflict_notes}\n\nPlease consult HR or legal compliance for the definitive effective version."
            return AgentResponseContract(
                status="answered",
                answer=ans,
                decision=AgentDecision.INTERNAL_RAG,
                evidence_state=EvidenceState.CONFLICTING,
                sources=sources,
                tools_used=["knowledge_search"],
                confidence_label="Conflicting company sources",
                confidence_score=0.50,
                citations=[{"chunk_id": s.document_id, "doc_id": s.title, "snippet": s.snippet, "score": s.score} for s in sources],
                execution_trace=trace,
                latency_ms=round(total_lat, 2)
            )

        # ── 6. Grounded Generation for Sufficient Internal Evidence ──
        gen_start = time.perf_counter()
        raw_resp = self.generator.generate_response(user_question, ev_eval.resolved_chunks, effective_query=rerank_q, persona=persona)
        gen_lat = (time.perf_counter() - gen_start) * 1000.0

        if did_you_mean and not raw_resp.answer.startswith("The available company documents do not specify"):
            raw_resp.answer = f"Did you mean '{did_you_mean}'?\n\n{raw_resp.answer}"

        sources = [
            SourceItem(
                type="internal_document",
                document_id=c.doc_id,
                title=c.doc_id,
                snippet=c.snippet,
                score=c.score,
                authority="Authoritative Company Knowledge"
            )
            for c in raw_resp.citations
        ]

        trace.append(ExecutionStep(
            stage="structured_generation",
            status="completed",
            details="Grounding completed with strict citations",
            latency_ms=round(gen_lat, 2)
        ))

        total_lat = (time.perf_counter() - start_time) * 1000.0

        is_unanswerable = (
            raw_resp.answer.startswith("The available company documents do not specify") or
            raw_resp.answer.startswith("While our available documentation does not explicitly detail")
        )

        final_decision = AgentDecision.ABSTAIN if is_unanswerable else AgentDecision.INTERNAL_RAG
        final_state = EvidenceState.INSUFFICIENT if is_unanswerable else ev_eval.state
        final_status = "unanswerable" if is_unanswerable else "answered"
        final_label = "Limited information available" if is_unanswerable else ev_eval.confidence_label
        final_score = 0.10 if is_unanswerable else ev_eval.confidence_score

        # Build schema-validated response
        contract_data = {
            "status": final_status,
            "answer": raw_resp.answer,
            "decision": final_decision,
            "evidence_state": final_state,
            "sources": sources if not is_unanswerable else [],
            "tools_used": ["knowledge_search"],
            "requires_followup": False,
            "confidence_label": final_label,
            "confidence_score": final_score,
            "citations": [{"chunk_id": s.document_id, "doc_id": s.title, "snippet": s.snippet, "score": s.score} for s in sources] if not is_unanswerable else [],
            "num_context_chunks": len(ev_eval.resolved_chunks) if not is_unanswerable else 0,
            "context_texts": raw_resp.context_texts if not is_unanswerable else [],
            "evidence_signals": ev_eval.signals,
            "execution_trace": trace,
            "latency_ms": round(total_lat, 2),
            "suggested_queries": raw_resp.suggested_queries
        }

        return validate_or_repair_response(contract_data)

    def _page_last_crawled(self, url: str) -> Optional[str]:
        path = website_dir(self.root) / "manifest.db"
        if not path.exists():
            return None
        try:
            row = WebsiteManifest(path).get(url)
            return row["last_crawled_at"] if row else None
        except Exception:
            return None

    @staticmethod
    def _focus_text(text: str, query: str, limit: int = 3000) -> str:
        """Keep the paragraphs of a live page that best match the question, in page order."""
        paras = [p.strip() for p in text.split("\n\n") if p.strip()]
        if sum(len(p) for p in paras) <= limit:
            return "\n\n".join(paras)
        terms = set(re.findall(r"[a-z0-9]{3,}", query.lower()))
        scored = sorted(range(len(paras)),
                        key=lambda i: -len(terms & set(re.findall(r"[a-z0-9]{3,}", paras[i].lower()))))
        keep, size = set(), 0
        for i in [0] + scored:  # always keep the title line
            if i in keep or size + len(paras[i]) > limit:
                continue
            keep.add(i)
            size += len(paras[i])
        return "\n\n".join(paras[i] for i in sorted(keep))

    def _apply_live_page(self, question: str, rerank_q: str, top_chunks: List[Any]) -> tuple:
        """Replace an indexed website page with its live version when freshness matters.

        Only pages on the configured WEBSITE_URL are fetched, and only the page the
        retriever already matched, so a visitor cannot make the server fetch other URLs.
        """
        if not live_fetch_enabled():
            return top_chunks, False
        site_chunk = next((c for c in top_chunks
                           if c.metadata.get("source_type") == "website" and c.metadata.get("source_url")), None)
        if site_chunk is None:
            return top_chunks, False
        url = site_chunk.metadata["source_url"]
        # Live-fetch only when BOTH: the question needs current info AND the indexed copy is old.
        if not (is_time_sensitive(question) and is_stale(self._page_last_crawled(url))):
            return top_chunks, False
        live = fetch_live_page(url)
        if not live:
            return top_chunks, False  # keep the indexed copy
        live_chunk = RetrievedCandidate(
            chunk_id=f"live::{url}",
            doc_id=site_chunk.doc_id,
            text=self._focus_text(live, rerank_q),
            fusion_score=site_chunk.fusion_score,
            rerank_score=site_chunk.rerank_score,
            metadata={**site_chunk.metadata, "source_type": "website_live",
                      "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
        )
        rest = [c for c in top_chunks if c.doc_id != site_chunk.doc_id]
        return [live_chunk] + rest, True

    # "website address", "your website link", "what is your site", "url of your website" ...
    # but not "can you build my website" or "how much does a website cost".
    _WEBSITE_QUESTION = re.compile(
        r"\b(web ?site|site|web)\s*(address|link|url|name)\b"
        r"|\b(your|ur|orionsoft'?s?|company'?s?|official)\s+(web ?site|site|url|web address|homepage)\b"
        r"|\burl\b", re.I)

    def _website_address_answer(self, question: str) -> Optional[str]:
        url = os.getenv("WEBSITE_URL", "").strip()
        q = question or ""
        if not url or len(q) > 160 or not self._WEBSITE_QUESTION.search(q):
            return None
        if re.search(r"\b(build|make|develop|design|create|redesign|cost|price|update|seo|host)\b", q, re.I):
            return None

        contact = _gen_mod.website_contact_url()
        # Plain addresses: the website widget shows markdown links as raw [text](url).
        answer = f"Our website is {url}\nYou can explore all our services, case studies and blog there."
        if contact:
            answer += f" To talk to our team, visit {contact}"
        return answer

    def _contact_chunk(self, question: str) -> Optional[Any]:
        """For phone / email / WhatsApp / 'how do I reach you' questions: the contact list the
        crawler collected from the website (header and footer included), as one context block."""
        if not is_contact_question(question):
            return None
        details = load_contact_details(self.root)
        if not details:
            return None
        return RetrievedCandidate(
            chunk_id="website::contact-details",
            doc_id="website::contact-details",
            text=details["text"],
            fusion_score=1.0,
            rerank_score=1.0,
            metadata={"source_type": "website", "source_url": details["source_url"],
                      "title": "Contact Us", "audience": ["prospect", "admin"],
                      "last_crawled_at": details["crawled_at"]},
        )

    def _web_search_conversational(self, user_question: str) -> Optional[tuple]:
        """Run authoritative web search and format a conversational answer for the public widget."""
        web_hits = self.web_search.search(user_question)
        if not web_hits:
            return None

        top = web_hits[0]
        context = "\n\n".join(f"Source: {r.title} ({r.url})\n{r.snippet}" for r in web_hits[:3])
        prompt = (
            f"EXTERNAL PUBLIC SOURCES\n"
            f"-----------------------\n{context}\n"
            f"-----------------------\n\n"
            f"VISITOR'S QUESTION\n{user_question}\n\n"
            f"Answer the visitor's question directly and concisely using only these public sources. "
            f"Do not invent facts. If OrionSoft's software services are relevant, you may close with one short offer to help."
        )
        answer = self.generator.llm.generate(prompt)
        if not answer or answer.strip() == "" or answer.startswith("The available company documents do not specify"):
            answer = f"Based on {top.domain}:\n\n{top.snippet}"

        suggestions = generate_alternative_suggestions(user_question, embedder=self.embedder)[:4]
        return answer, suggestions

    def conversational_query(
        self,
        user_question: str,
        history: Optional[List[Dict[str, str]]] = None,
        visitor_name: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Natural conversational path for the public website chatbot.

        Retrieves prospect-safe knowledge, then asks the LLM to produce a friendly
        grounded answer plus four dynamic, context-aware suggested questions.
        Returns a plain dict: {answer, suggested_questions, retrieved_chunks, latency_ms}.
        """
        start_time = time.perf_counter()
        history = history or []

        with trace_span("rag.conversational_query", {"history_turns": len(history)}) as root_attrs:
            # ── 0. Guardrails Gate: Multi-layer Safety & Scope Inspection ──
            with trace_span("guardrails.evaluate"):
                guard_res = GuardrailEvaluator.evaluate(user_question, history=history)
            if guard_res.action != GuardrailAction.PASS:
                elapsed_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
                root_attrs["guardrail_action"] = guard_res.action.value
                record_query_metric(elapsed_ms)
                return {
                    "answer": guard_res.response,
                    "suggested_questions": guard_res.suggested_questions or [],
                    "retrieved_chunks": 0,
                    "latency_ms": elapsed_ms,
                }

            small_talk = detect_small_talk(user_question, history=history)
            if small_talk:
                suggestions = []
                if small_talk in ("greeting", "filler"):
                    suggestions = [
                        "What software development services do you offer?",
                        "Can you build custom AI chatbots and web apps?",
                        "Do you work with clients outside India?",
                        "How much does it cost to build a mobile app?",
                    ]
                elif small_talk == "booking":
                    suggestions = [
                        "What happens during a discovery call?",
                        "How much does a typical project cost?",
                        "What development services do you offer?",
                        "How quickly can OrionSoft start on my project?",
                    ]
                elapsed_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
                root_attrs["small_talk"] = small_talk
                record_query_metric(elapsed_ms)
                return {
                    "answer": SMALL_TALK_REPLIES[small_talk],
                    "suggested_questions": suggestions,
                    "retrieved_chunks": 0,
                    "latency_ms": elapsed_ms,
                }

            site_answer = self._website_address_answer(user_question)
            if site_answer:
                elapsed_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
                root_attrs["fast_path"] = "website_address"
                record_query_metric(elapsed_ms)
                return {
                    "answer": site_answer,
                    "suggested_questions": [
                        "What services do you offer?",
                        "What are your contact numbers?",
                        "Can I book a free discovery call?",
                        "Do you build mobile apps?",
                    ],
                    "retrieved_chunks": 0,
                    "latency_ms": elapsed_ms,
                }

            # ── 1. Semantic Cache Lookup (Sub-15ms safe path for standardized public questions) ──
            q_emb = None
            skip_cache = (live_fetch_enabled() and is_time_sensitive(user_question)) or is_contact_question(user_question)
            if not skip_cache and self.semantic_cache.is_cacheable(user_question, history=history, visitor_name=visitor_name):
                with trace_span("semantic_cache.lookup") as cache_attrs:
                    try:
                        import numpy as np
                        q_emb = np.array(self.embedder.embed_query(user_question), dtype=np.float32)
                        cached = self.semantic_cache.lookup(user_question, q_emb, history=history, visitor_name=visitor_name)
                        if cached:
                            ans, sugs, sim = cached
                            clean_sugs = [s for s in sugs if is_pure_english(s)]
                            if len(clean_sugs) == 4:
                                elapsed_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
                                cache_attrs["hit"] = True
                                root_attrs["cache_hit"] = True
                                record_query_metric(elapsed_ms, cache_hit=True)
                                return {
                                    "answer": ans,
                                    "suggested_questions": clean_sugs,
                                    "retrieved_chunks": 0,
                                    "latency_ms": elapsed_ms,
                                    "cached": True,
                                }
                        cache_attrs["hit"] = False
                    except Exception as e:
                        logger.debug(f"Semantic cache lookup error: {e}")

            prospect_web_search = bool(self.config.get("knowledge", {}).get("prospect_web_search", True))
            with trace_span("agent_router.plan_tools") as route_attrs:
                initial_route = AgentRouter.plan_tools(user_question, llm=self.generator.llm)
                route_attrs["decision"] = initial_route.decision.value

            if prospect_web_search and initial_route.decision == AgentDecision.WEB_SEARCH:
                with trace_span("web_search.conversational"):
                    web_answer = self._web_search_conversational(user_question)
                if web_answer is not None:
                    answer, suggestions = web_answer
                    elapsed_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
                    record_query_metric(elapsed_ms)
                    return {
                        "answer": answer,
                        "suggested_questions": suggestions,
                        "retrieved_chunks": 0,
                        "latency_ms": elapsed_ms,
                    }

            q_info = QueryEngine.process_query(user_question)
            corrected = q_info.get("corrected_query", q_info["cleaned_query"])
            rerank_q = q_info.get("rerank_query", corrected)

            access_filter = self._build_access_filter(persona="prospect")
            search_queries = [corrected] + [sq for sq in initial_route.sub_queries if sq.lower() != corrected.lower()]
            with trace_span("retrieval.hybrid_and_rerank") as ret_attrs:
                _cands, _perm, top_chunks = self._retrieve_and_expand(search_queries, rerank_q, access_filter)
                if not top_chunks:
                    alt_queries = AgentRouter.reformulate_query(user_question, llm=self.generator.llm)
                    if alt_queries:
                        _rcands, _rperm, top_chunks = self._retrieve_and_expand(alt_queries, rerank_q, access_filter)
                ret_attrs["top_chunks"] = len(top_chunks)

            for c in top_chunks:
                url = c.metadata.get("source_url")
                if c.metadata.get("source_type") == "website" and url:
                    crawled = self._page_last_crawled(url)
                    if crawled:
                        c.metadata = {**c.metadata, "last_crawled_at": crawled}

            top_chunks, live_used = self._apply_live_page(user_question, rerank_q, top_chunks)

            contact = self._contact_chunk(user_question)
            if contact is not None:
                top_chunks = [contact] + [c for c in top_chunks if c.chunk_id != contact.chunk_id][: max(self.top_n - 1, 1)]

            with trace_span("llm.generate_conversational", {"provider": getattr(self.generator.llm, "provider", "unknown")}):
                answer, suggestions, _gen_ms = self.generator.generate_conversational_response(
                    user_question, top_chunks, history=history, visitor_name=visitor_name
                )

            clean_suggestions = [s for s in suggestions if is_pure_english(s)]
            if len(clean_suggestions) < 4:
                seen_keys = set(s.lower().rstrip("? \t.") for s in clean_suggestions)
                q_clean = user_question.lower().rstrip("? \t.")
                for dq in DEFAULT_ENGLISH_SUGGESTIONS:
                    k = dq.lower().rstrip("? \t.")
                    if k not in seen_keys and k != q_clean:
                        seen_keys.add(k)
                        clean_suggestions.append(dq)
                    if len(clean_suggestions) >= 4:
                        break
            suggestions = clean_suggestions[:4]

            if q_emb is not None and answer and not live_used:
                try:
                    self.semantic_cache.store(
                        user_question, q_emb, answer, suggestions, history=history, visitor_name=visitor_name
                    )
                except Exception as e:
                    logger.debug(f"Semantic cache store error: {e}")

            total_lat = round((time.perf_counter() - start_time) * 1000.0, 2)
            root_attrs["retrieved_chunks"] = len(top_chunks)
            record_query_metric(total_lat)

            return {
                "answer": answer,
                "suggested_questions": suggestions,
                "retrieved_chunks": len(top_chunks),
                "latency_ms": total_lat,
            }

    def conversational_query_stream(
        self,
        user_question: str,
        history: Optional[List[Dict[str, str]]] = None,
        visitor_name: Optional[str] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Stream conversational status, token deltas, and final verified payload."""
        start_time = time.perf_counter()
        history = history or []

        with trace_span("rag.conversational_query_stream", {"history_turns": len(history)}) as root_attrs:
            yield {"event": "status", "stage": "searching", "trace_id": current_trace_id()}

            guard_res = GuardrailEvaluator.evaluate(user_question, history=history)
            if guard_res.action != GuardrailAction.PASS:
                ans = guard_res.response or ""
                sugs = guard_res.suggested_questions or []
                yield {"event": "token", "text": ans}
                lat = round((time.perf_counter() - start_time) * 1000.0, 2)
                record_query_metric(lat, stream=True)
                yield {"event": "done", "answer": ans, "suggested_questions": sugs, "retrieved_chunks": 0, "latency_ms": lat}
                return

            small_talk = detect_small_talk(user_question, history=history)
            if small_talk:
                ans = SMALL_TALK_REPLIES[small_talk]
                sugs: List[str] = []
                if small_talk in ("greeting", "filler"):
                    sugs = [
                        "What software development services do you offer?",
                        "Can you build custom AI chatbots and web apps?",
                        "Do you work with clients outside India?",
                        "How much does it cost to build a mobile app?",
                    ]
                elif small_talk == "booking":
                    sugs = [
                        "What happens during a discovery call?",
                        "How much does a typical project cost?",
                        "What development services do you offer?",
                        "How quickly can OrionSoft start on my project?",
                    ]
                yield {"event": "token", "text": ans}
                lat = round((time.perf_counter() - start_time) * 1000.0, 2)
                record_query_metric(lat, stream=True)
                yield {"event": "done", "answer": ans, "suggested_questions": sugs, "retrieved_chunks": 0, "latency_ms": lat}
                return

            site_answer = self._website_address_answer(user_question)
            if site_answer:
                sugs = [
                    "What services do you offer?",
                    "What are your contact numbers?",
                    "Can I book a free discovery call?",
                    "Do you build mobile apps?",
                ]
                yield {"event": "token", "text": site_answer}
                lat = round((time.perf_counter() - start_time) * 1000.0, 2)
                record_query_metric(lat, stream=True)
                yield {"event": "done", "answer": site_answer, "suggested_questions": sugs, "retrieved_chunks": 0, "latency_ms": lat}
                return

            q_emb = None
            skip_cache = (live_fetch_enabled() and is_time_sensitive(user_question)) or is_contact_question(user_question)
            if not skip_cache and self.semantic_cache.is_cacheable(user_question, history=history, visitor_name=visitor_name):
                try:
                    import numpy as np
                    q_emb = np.array(self.embedder.embed_query(user_question), dtype=np.float32)
                    cached = self.semantic_cache.lookup(user_question, q_emb, history=history, visitor_name=visitor_name)
                    if cached:
                        ans, sugs, _sim = cached
                        clean_sugs = [s for s in sugs if is_pure_english(s)]
                        if len(clean_sugs) == 4:
                            yield {"event": "token", "text": ans}
                            lat = round((time.perf_counter() - start_time) * 1000.0, 2)
                            root_attrs["cache_hit"] = True
                            record_query_metric(lat, cache_hit=True, stream=True)
                            yield {"event": "done", "answer": ans, "suggested_questions": clean_sugs, "retrieved_chunks": 0, "latency_ms": lat, "cached": True}
                            return
                except Exception as e:
                    logger.debug(f"Semantic cache lookup error: {e}")

            prospect_web_search = bool(self.config.get("knowledge", {}).get("prospect_web_search", True))
            initial_route = AgentRouter.plan_tools(user_question, llm=self.generator.llm)
            if prospect_web_search and initial_route.decision == AgentDecision.WEB_SEARCH:
                web_answer = self._web_search_conversational(user_question)
                if web_answer is not None:
                    ans, sugs = web_answer
                    yield {"event": "token", "text": ans}
                    lat = round((time.perf_counter() - start_time) * 1000.0, 2)
                    record_query_metric(lat, stream=True)
                    yield {"event": "done", "answer": ans, "suggested_questions": sugs, "retrieved_chunks": 0, "latency_ms": lat}
                    return

            q_info = QueryEngine.process_query(user_question)
            corrected = q_info.get("corrected_query", q_info["cleaned_query"])
            rerank_q = q_info.get("rerank_query", corrected)
            access_filter = self._build_access_filter(persona="prospect")
            search_queries = [corrected] + [sq for sq in initial_route.sub_queries if sq.lower() != corrected.lower()]

            with trace_span("retrieval.hybrid_and_rerank"):
                _cands, _perm, top_chunks = self._retrieve_and_expand(search_queries, rerank_q, access_filter)
                if not top_chunks:
                    alt_queries = AgentRouter.reformulate_query(user_question, llm=self.generator.llm)
                    if alt_queries:
                        _rcands, _rperm, top_chunks = self._retrieve_and_expand(alt_queries, rerank_q, access_filter)

            for c in top_chunks:
                url = c.metadata.get("source_url")
                if c.metadata.get("source_type") == "website" and url:
                    crawled = self._page_last_crawled(url)
                    if crawled:
                        c.metadata = {**c.metadata, "last_crawled_at": crawled}

            top_chunks, live_used = self._apply_live_page(user_question, rerank_q, top_chunks)
            contact = self._contact_chunk(user_question)
            if contact is not None:
                top_chunks = [contact] + [c for c in top_chunks if c.chunk_id != contact.chunk_id][: max(self.top_n - 1, 1)]

            yield {"event": "status", "stage": "generating", "retrieved_chunks": len(top_chunks)}

            final_answer = ""
            suggestions: List[str] = []
            with trace_span("llm.generate_conversational_stream", {"provider": getattr(self.generator.llm, "provider", "unknown")}):
                for item in self.generator.generate_conversational_stream(
                    user_question, top_chunks, history=history, visitor_name=visitor_name
                ):
                    if item.get("event") == "token":
                        yield item
                    elif item.get("event") == "done":
                        final_answer = item.get("answer", "")
                        suggestions = item.get("suggested_questions", [])

            if q_emb is not None and final_answer and not live_used:
                try:
                    self.semantic_cache.store(
                        user_question, q_emb, final_answer, suggestions, history=history, visitor_name=visitor_name
                    )
                except Exception as e:
                    logger.debug(f"Semantic cache store error: {e}")

            lat = round((time.perf_counter() - start_time) * 1000.0, 2)
            record_query_metric(lat, stream=True)
            yield {
                "event": "done",
                "answer": final_answer,
                "suggested_questions": suggestions,
                "retrieved_chunks": len(top_chunks),
                "latency_ms": lat,
            }

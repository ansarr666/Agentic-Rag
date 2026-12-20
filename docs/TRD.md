# Technical Requirements Document (TRD)

## Project: Agentic RAG Platform
**Document Version**: 2.3.0  
**Status**: Reconciled with Current Codebase (pgvector/Redis scale adapters, Gemini Vision PDF fallback, HotpotQA evaluation suite)  
**Date**: December 2026  
**Runtime**: Python 3.11 / Flask · React 19 / TypeScript / Vite  

The repository is a monorepo: `backend/` holds the Flask API and RAG pipeline, `frontend/` holds the standalone React visitor site and embeddable widget. See [Deployment Guide](DEPLOY.md) and [API Contract](../backend/API_CONTRACT.md) for the live endpoints. The legacy staff/admin routes, `/api/public/otp/*`, and `auth.py` were removed in the backend/frontend split.

---

## 1. System Architecture Overview

The system is a modular 8-stage pipeline with an autonomous agent routing layer, evidence evaluation gates, and strict structured output validation:

```text
Incoming HTTP / CLI Request
             │
             ▼
[Stage 0: Edge Controls] (backend/app.py)
   ├── Exact-origin CORS (ALLOWED_ORIGINS); all endpoints are public, no credentials
   ├── Flask-Limiter IP rate limits (in-memory, or Redis via RATE_LIMIT_STORAGE_URI / REDIS_URL)
   └── Input guardrails: prompt injection, role hijack, off-topic, repeated/ambiguous loops (pipeline/guardrails.py)
             │
             ▼
[Stage 1: Semantic Cache] (pipeline/semantic_cache.py)
   └── 0.92 cosine cache, PII-isolated; in-memory or Redis-backed; purged on index reload
             │
             ▼
[Stage 2: Intent Routing & Anti-Exfiltration] (pipeline/agent_router.py)
   ├── Confidential keyword boundary check
   ├── Small-talk & clarification detection
   └── Routing decision: internal_rag | google_drive | calculator | web_search | abstain
             │
             ▼
[Stage 3: Evidence Retrieval Execution]
   ├── Route A: Internal Hybrid RAG (pipeline/06_hybrid_retrieval.py)
   │     ├── Dense search: all-MiniLM-L6-v2 (NumPy VectorStore, or PgVectorStore)
   │     ├── BM25Okapi lexical search (data/indices/bm25_index.json)
   │     ├── Reciprocal Rank Fusion (RRF, k=60)
   │     ├── Cross-Encoder reranker (ms-marco-MiniLM-L-6-v2)
   │     └── ContextualCompressor (2-layer CCR: chunk score floor + sentence pruning)
   ├── Route B: Deterministic AST Calculator (pipeline/tools/calculator.py)
   ├── Route C: Google Drive content (synced into the same index by pipeline/drive_sync.py)
   └── Route D: Whitelisted web search, Tavily then Brave (pipeline/tools/web_search.py)
             │
             ▼
[Stage 4: Evidence Evaluation] (pipeline/evidence_evaluator.py)
   ├── Reranker score, keyword coverage, source agreement
   └── State: SUFFICIENT | PARTIAL | INSUFFICIENT | CONFLICTING
             │
             ▼
[Stage 5: Grounded LLM Generation] (pipeline/07_llm_and_citations.py)
   ├── LLMProvider: Gemini, Groq, OpenAI, OpenRouter, Ollama/local, or offline Grounded Generator fallback
   ├── Live page freshness override for time-sensitive questions (website_sync)
   ├── Rule 6 negative abstention
   └── Source-link enforcement (ungrounded URLs stripped)
             │
             ▼
[Stage 6: Output Validation & Auto-Repair] (pipeline/structured_contract.py)
   ├── Pydantic AgentResponseContract validation
   └── Automatic metadata repair and fallback structuring
             │
             ▼
[Observability] (pipeline/telemetry.py) OpenTelemetry spans (OTEL_*), Sentry (SENTRY_DSN)
```

---

## 2. Directory Structure & Key Modules

```text
Agentic-RAG/
├── .github/workflows/ci.yml       # Backend pytest + offline eval/ablation; frontend lint, test, build
├── docker-compose.yml             # backend + frontend; optional "scale" profile adds pgvector + Redis
├── docs/                          # PRD, TRD, HANDOFF, DEPLOY, CASE_STUDY, onboarding, session log
├── backend/
│   ├── app.py                     # Flask API: public routes, CORS, rate limits, index hot-reload, sync threads
│   ├── start.py / wsgi.py         # Production launcher (Waitress on Windows, Gunicorn on Linux)
│   ├── main.py                    # CLI: --mode ingest | sync | website | query | interactive | eval
│   ├── db.py                      # PostgreSQL (Supabase) + SQLite persistence
│   ├── email_service.py           # SMTP (primary) / Resend (fallback) sales alerts, confirmations, calendar links, .ics
│   ├── config/config.yaml         # Models, retrieval, compression, paths
│   ├── pipeline/
│   │   ├── 01_ingestion.py        # PDF, DOCX, TXT, MD, HTML loader; opt-in Gemini Vision fallback for sparse PDF pages
│   │   ├── 02_preprocessing.py    # Normalizer, noise cleaner, document hasher
│   │   ├── 03_chunking.py         # Recursive chunker (512 chars, 64 overlap)
│   │   ├── 04_embeddings_and_vector_db.py # EmbeddingProvider, EmbeddingCache, VectorStore (NumPy), PgVectorStore
│   │   ├── 05_bm25_index.py       # BM25Okapi sparse index
│   │   ├── 06_hybrid_retrieval.py # HybridRetriever (RRF), CrossEncoderReranker, ContextualCompressor
│   │   ├── 07_llm_and_citations.py# LLMProvider, grounded generator, prompt assembly, citations
│   │   ├── 08_orchestrator.py     # RAGPipeline orchestrator & conversational query engine (SSE streaming)
│   │   ├── agent_router.py        # Intent classifier, anti-exfiltration gate, small-talk gate
│   │   ├── evidence_evaluator.py  # Evidence sufficiency evaluator
│   │   ├── guardrails.py          # Injection / scope / flow guardrails
│   │   ├── semantic_cache.py      # PII-isolated semantic cache (memory or Redis)
│   │   ├── structured_contract.py # Pydantic response models and repair logic
│   │   ├── telemetry.py           # OpenTelemetry tracing helpers
│   │   ├── drive_sync.py          # Google Drive folder mirror, index rebuild, index_version.txt
│   │   ├── website_sync.py        # robots.txt-aware crawler, Markdown extraction, webhook, live fetch
│   │   └── tools/
│   │       ├── calculator.py      # Sandboxed AST arithmetic parser
│   │       └── web_search.py      # Whitelisted web search (Tavily / Brave)
│   ├── evaluation/
│   │   ├── run_eval.py            # Decision + retrieval benchmark runner
│   │   ├── decision_evaluator.py  # 10-dimension decision benchmark
│   │   ├── retrieval_eval.py      # MRR, Hit Rate@K, Precision@K, Recall@K, Chunk Concept Recall
│   │   ├── generation_eval.py     # Claim-level faithfulness evaluator
│   │   ├── ablation_study.py      # 5-stage ablation (dense → hybrid → rerank → expand → CCR)
│   │   ├── benchmark_loader.py    # HotpotQA distractor slice loader
│   │   ├── judge_calibration.py   # Multi-judge faithfulness calibration (Cohen's kappa)
│   │   ├── statistics.py          # Paired bootstrap CIs, McNemar test, Cohen's kappa
│   │   ├── latency_profiler.py    # Per-component latency profiling
│   │   ├── decision_test_cases.json # 22 decision & adversarial test cases
│   │   ├── test_queries.json      # 30 retrieval queries (29 answerable + 1 unanswerable)
│   │   ├── ablation_corpus.json   # 6-document multi-clause ablation corpus
│   │   └── benchmarks/hotpotqa_150.json # 150 HotpotQA queries / 1,490 documents
│   └── tests/                     # 90 pytest tests across 13 files
└── frontend/
    ├── index.html / widget.html / demo.html  # /, /widget, /demo
    ├── public/config.js           # Runtime backendUrl override
    ├── public/widget-loader.js    # 1-line embed script
    ├── src/                       # React 19 + TypeScript + Tailwind widget
    └── tests/routes.test.mjs      # Route smoke test
```

---

## 3. Data Models & Pydantic Contracts

### 3.1 `AgentResponseContract`
Every agent output adheres to this schema (`pipeline/structured_contract.py`):

```python
class AgentDecision(str, Enum):
    INTERNAL_RAG = "internal_rag"
    GOOGLE_DRIVE = "google_drive"
    WEB_SEARCH = "web_search"
    CALCULATOR = "calculator"
    MULTI_TOOL = "multi_tool"
    CLARIFICATION = "clarification"
    ABSTAIN = "abstain"
    SMALL_TALK = "small_talk"

class EvidenceState(str, Enum):
    SUFFICIENT = "sufficient"
    PARTIAL = "partial"
    INSUFFICIENT = "insufficient"
    CONFLICTING = "conflicting"

class EvidenceSignals(BaseModel):
    reranker_top_score: float = 0.0
    source_count: int = 0
    source_authority: str = "internal_authoritative"
    agreement_state: str = "consistent"  # consistent | conflicting | isolated
    has_numerical_grounding: bool = False
    question_coverage: float = 0.0

class AgentResponseContract(BaseModel):
    status: str = "answered"  # answered | partial | unanswerable | error
    answer: str
    decision: AgentDecision
    evidence_state: EvidenceState
    sources: List[SourceItem] = []
    tools_used: List[str] = []
    requires_followup: bool = False
    confidence_label: str = "Answer based on company sources"
    confidence_score: float  # clamped to [0, 1]
    citations: List[Dict[str, Any]] = []
    num_context_chunks: int = 0
    context_texts: List[str] = []
    evidence_signals: Optional[EvidenceSignals] = None
    execution_trace: List[ExecutionStep] = []
    latency_ms: float = 0.0
    suggested_queries: List[str] = []
```

---

## 4. API Specification

### 4.1 Public Conversational Routes
- **`POST /api/public/conversation`**: Multi-turn chat. Body `{question, history:[{role, content}], conversation_id, name, lead_id}`. Returns `{answer, suggested_questions, intent}`. Dual-writes the exchange to the database and `data/conversations.json`.
- **`POST /api/public/conversation/stream`**: Same payload; Server-Sent Events emitting `status`, `token`, and `done`.
- **`POST /api/public/chat`**: Stateless question endpoint returning `{answer, suggested_queries}`.
- **`POST /api/public/lead`**: Lead submission / update. Validates name, email (work + personal providers; disposable domains and failed DNS MX/A rejected) and phone. Writes to `data/leads.json` (atomic) and the `leads` table, then sends a sales alert.
- **`POST /api/public/intent`**: Discovery-call booking. Accepts `{lead_id, conversation_id, phone, requested_action, summary}`, sets `booking_confirmed=true`, sends confirmation and sales emails, returns calendar links.
- **`GET /api/public/calendar/invite.ics`**: RFC 5545 invite download.
- **Frontend routes** (`/`, `/widget`, `/demo`, `/widget-loader.js`) are served by the separate frontend build, not by Flask.

### 4.2 Server Routes
- **`POST /api/sync-url`**: Server-to-server webhook for single-page website re-indexing (`X-Sync-Secret` or HMAC `X-Signature`); active only when `WEBSITE_URL` and `WEBSITE_WEBHOOK_SECRET` are set; rate limited by `RATE_LIMIT_SYNC_URL`.
- **`GET /api/health`**: Status, active LLM provider, uptime, indexed chunk count, index version, sync flags.
- Removed legacy routes (`/api/query`, `/api/trace/query`, `/api/documents/upload`, `/api/evaluations/*`, `/api/integrations/google-drive/*`, `/api/admin/leads`, `/api/tools`, `/api/auth/status`, `/api/public/otp/*`) return `404`.

---

## 5. Storage & Persistence Engine

1. **Vector index** (selected by `VECTOR_STORE_BACKEND` or `retrieval.vector_backend`):
   - **`local` (default)**: `VectorStore` keeps normalized 384-dim `all-MiniLM-L6-v2` embeddings in `data/indices/vector_store` (`embeddings.npy`, `chunks.json`, `parent_documents.json`, `index_meta.json`), searched with `numpy.dot` cosine similarity.
   - **`pgvector`**: `PgVectorStore` stores chunks in PostgreSQL with a `vector` column and a GIN index on `access_roles`, so RBAC filtering happens in SQL before ranking. Requires `DATABASE_URL`; falls back to `local` with a warning when unset.
   - `EmbeddingCache` (SHA-256 keyed) re-embeds only new text; `check_embedder()` refuses to mix vector spaces from different models.
2. **BM25 lexical store**: `data/indices/bm25_index.json`.
3. **Hot reload**: rebuilds publish `data/indices/index_version.txt` atomically under a cross-process file lock (`msvcrt` / `fcntl`). Every worker checks it every 15 s and swaps the new pipeline in without a restart.
4. **Relational database** — `db.py` uses PostgreSQL (Supabase session pooler, `psycopg2-binary`) when `DATABASE_URL` is set, else SQLite (`data/app.db`, WAL mode, `threading.Lock`). Tables auto-created by `init_db()`:
   - `users`, `conversations`, `messages`, `leads`
   - `otp_codes` — legacy table from the removed OTP flow; still created, no longer written by any endpoint.
5. **JSON backups**: `data/leads.json`, `data/conversations.json`.
6. **Website manifest**: `data/website/manifest.db` (SQLite) tracks URL, content hash, crawl times and chunk ids.
7. **Caches**: `SemanticCache` and rate-limit counters live in process memory, or in Redis when `REDIS_URL` / `RATE_LIMIT_STORAGE_URI` is set (needed for multi-worker deployments).
8. **Email** — `email_service.py` sends sales alerts (new lead, lead update, booking) and visitor confirmations via SMTP first, Resend API as fallback, and structured logging when neither is configured.

---

## 6. Security & Anti-Exfiltration Guarantees

1. **Anti-Exfiltration Gate**: `AgentRouter.CONFIDENTIAL_INTERNAL_TERMS` (e.g. `salary`, `compensation`, `leave policy`, `probation`, `internal budget`, `grievance`) unconditionally block external web search.
2. **AST Execution Sandbox**: whitelisted operators, bounded exponent and magnitude; no `eval()`, `exec()`, imports or attribute access.
3. **Guardrails**: prompt-injection / role-hijack detection, off-topic (coding, creative, trivia) refusal, loop detection.
4. **PII-isolated cache**: queries with history, names, emails, phone numbers or budget identifiers are never cached.
5. **RBAC**: chunks carry `access_roles` metadata; queries under `persona="prospect"` filter out non-public chunks before reranking (in SQL for pgvector). `knowledge.prospect_gdrive: false` keeps Drive content out of prospect answers unless explicitly enabled.
6. **SSRF guards**: the crawler fetches only the configured host and port, refuses off-site redirects, and live-fetches only the page the retriever matched.
7. **Webhook auth**: shared secret or HMAC-SHA256 signature on `/api/sync-url`.
8. **Source-link enforcement**: URLs not present in the retrieved context are stripped from answers.

---

## 7. Performance & Optimization

- **Single initialization**: `use_reloader=False` loads model weights once (cold start ~1.2 s on the reference machine).
- **Model reuse in benchmarks**: evaluation suites reuse one `RAGPipeline` instance.
- **Atomic pointer swap**: a new `RAGPipeline` is built in memory before replacing the global one, so in-flight requests are never dropped.
- **Context compression**: `ContextualCompressor` (`retrieval.compression`) drops weak chunks and sentences locally with the cross-encoder (no extra API calls), cutting prompt context by ~499 characters per query on HotpotQA with no significant MRR change.

---

## 8. Optional Features (off by default)

| Feature | Switch | Notes |
| :--- | :--- | :--- |
| pgvector store | `VECTOR_STORE_BACKEND=pgvector` + `DATABASE_URL` | `docker compose --profile scale` starts a local pgvector container |
| Redis cache & rate limits | `REDIS_URL` / `RATE_LIMIT_STORAGE_URI` | Shared state across workers; Redis container in `scale` profile |
| Gemini Vision PDF fallback | `MULTIMODAL_INGEST_ENABLED=true` (or `preprocessing.multimodal_pdf_fallback`) | Re-reads PDF pages with < 50 extracted characters via `gemini-2.0-flash` |
| Web search | `TAVILY_API_KEY`, `BRAVE_SEARCH_API_KEY` | Whitelisted domains only; never for confidential terms |
| OpenTelemetry | `OTEL_TRACES_ENABLED`, `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT` | Spans per pipeline stage |
| Sentry | `SENTRY_DSN`, `SENTRY_TRACES_SAMPLE_RATE` | Error reporting |

---

## 9. Testing & Evaluation

- **Unit / integration**: `cd backend && python -m pytest tests/ -v` (90 tests). Note: the config loader reads `backend/.env`, so tests pick it up; run against a non-production `.env` to avoid sending real emails.
- **Frontend**: `npm run lint` (oxlint), `npm test` (route smoke test), `npm run build`.
- **Offline evaluation**: `python evaluation/run_eval.py --offline` (22 decision cases, 30 retrieval queries) and `python evaluation/ablation_study.py`.
- **HotpotQA benchmark**: `python -m evaluation.ablation_study --dataset evaluation/benchmarks/hotpotqa_150.json` with 2,000 paired bootstrap resamples and exact McNemar tests; `python -m evaluation.judge_calibration` for multi-judge kappa.
- **CI**: `.github/workflows/ci.yml` runs backend tests + offline eval/ablation and frontend lint/test/build on pushes and pull requests to `main`.

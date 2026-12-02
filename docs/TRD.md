# Technical Requirements Document (TRD)

## Project: OrionSoft Enterprise Agentic RAG Platform
**Document Version**: 2.2.0  
**Status**: Reconciled with Current Codebase  
**Date**: December 2026  
**Runtime**: Python 3.11 / Flask · React 19 / TypeScript / Vite  

The current deployment layout is `backend/` for Flask and the pipeline, and `frontend/` for the standalone React visitor site. See [Deployment Guide](DEPLOY.md) and [API Contract](../backend/API_CONTRACT.md) for the live endpoints (the legacy staff/admin routes, `/api/public/otp/*`, and `auth.py` were removed in the split).

---

## 1. System Architecture Overview

The system is organized into a modular 8-stage pipeline with an autonomous agent routing layer, evidence evaluation gates, and strict structured output validation:

```text
Incoming HTTP / CLI Request
             │
             ▼
[Stage 0: Auth & Rate Limiter] (app.py, auth.py)
   ├── X-API-Key / Bearer header validation
   ├── Same-origin API request handling
   └── Flask-Limiter IP rate tracking
             │
             ▼
[Stage 1: Intent Routing & Anti-Exfiltration] (pipeline/agent_router.py)
   ├── Confidential Keyword Boundary Check
   ├── Exact small-talk & clarification detection
   └── Routing Decision: internal_rag | google_drive | calculator | web_search | abstain
             │
             ▼
[Stage 2: Evidence Retrieval Execution]
   ├── Route A: Internal Hybrid RAG (pipeline/06_hybrid_retrieval.py)
   │     ├── Vector Store Dense Search (sentence-transformers/all-MiniLM-L6-v2)
   │     ├── BM25Okapi Lexical Search (data/indices/bm25_index.json)
   │     ├── Reciprocal Rank Fusion (RRF, k=60)
   │     └── Cross-Encoder Reranker (ms-marco-MiniLM-L-6-v2)
   ├── Route B: Deterministic AST Calculator (pipeline/tools/calculator.py)
   ├── Route C: Google Drive Workspace Search (pipeline/tools/google_drive.py)
   └── Route D: Authoritative Web Search (pipeline/tools/web_search.py)
             │
             ▼
[Stage 3: Evidence Evaluation] (pipeline/evidence_evaluator.py)
   ├── Cross-Encoder Logits Analysis
   ├── Keyword Coverage & Query Alignment
   └── State Assignment: SUFFICIENT | PARTIAL | INSUFFICIENT | CONFLICTING
             │
             ▼
[Stage 4: Grounded LLM Generation] (pipeline/07_llm_and_citations.py)
   ├── Enterprise Grounding Instructions (10 mandatory rules)
   ├── Model Providers: Gemini REST API, Groq, Ollama/vLLM, or Offline Generator
   └── Rule 6 Negative Abstention Check
             │
             ▼
[Stage 5: Output Validation & Auto-Repair] (pipeline/structured_contract.py)
   ├── Pydantic AgentResponseContract validation
   └── Automatic metadata repair and fallback structuring
```

---

## 2. Directory Structure & Key Modules

```text
D:\Agentic-RAG\
├── app.py                     # Flask application entry point, routes, static file serving
├── auth.py                    # Dual-mode authentication & request validation
├── start.py                   # Production launcher (Waitress on Windows, Gunicorn on Linux)
├── config.py                  # YAML configuration loader with env substitution
├── db.py                      # PostgreSQL + SQLite persistence (users, conversations, messages, otp_codes, leads)
├── email_service.py           # Resend transactional email: OTP codes + discovery call confirmations
├── pipeline/
│   ├── 01_ingestion.py        # File loader (PDF, DOCX, TXT, MD, HTML) & PostgreSQL connector
│   ├── 02_preprocessing.py    # Text normalizer, noise cleaner, and document hasher
│   ├── 03_chunking.py         # Recursive semantic chunker with token boundary preservation
│   ├── 04_embeddings_and_vector_db.py # SentenceTransformer provider & FAISS vector store
│   ├── 05_bm25_index.py       # BM25Okapi sparse lexical inverted index
│   ├── 06_hybrid_retrieval.py # HybridRetriever (RRF) & CrossEncoderReranker
│   ├── 07_llm_and_citations.py# Grounded generator, sales consultant, prompt assembly
│   ├── 08_orchestrator.py     # RAGPipeline orchestrator & conversational query engine
│   ├── agent_router.py        # Intent classifier, anti-exfiltration gate, small-talk gate
│   ├── evidence_evaluator.py  # Observable evidence sufficiency evaluator
│   ├── structured_contract.py # Pydantic response models and validation repair logic
│   └── tools/
│       ├── calculator.py      # Sandboxed AST arithmetic parser & percentage evaluator
│       ├── google_drive.py    # Google Drive service account connector & RBAC manager
│       └── web_search.py      # Authoritative web search tool with domain whitelisting
├── evaluation/
│   ├── decision_evaluator.py  # 10-dimension agent decision benchmark suite
│   ├── retrieval_eval.py      # MRR, Hit Rate@K, Precision@K, Recall@K evaluator
│   ├── run_eval.py            # Unified runner executing both benchmark suites
│   ├── decision_test_cases.json # 15 enterprise decision benchmark test cases
│   └── test_queries.json      # 30 domain retrieval test queries
├── frontend/                  # React 19 / TypeScript / Tailwind CSS / Vite client
└── tests/                     # 18 pytest unit and integration tests
```

---

## 3. Data Models & Pydantic Contracts

### 3.1 `AgentResponseContract`
Every endpoint returning agent output adheres to this strict schema:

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

class SourceItem(BaseModel):
    type: str # internal_document | google_drive | web_search
    document_id: str
    title: str
    section: Optional[str] = None
    page: Optional[int] = None
    url: Optional[str] = None
    snippet: str
    score: float = 0.0
    authority: Optional[str] = None

class ExecutionStep(BaseModel):
    stage: str
    status: str = "completed" # completed | skipped | failed
    details: Optional[str] = None
    latency_ms: Optional[float] = None

class AgentResponseContract(BaseModel):
    status: str = "answered" # answered | partial | unanswerable | error
    answer: str
    decision: AgentDecision
    evidence_state: EvidenceState
    sources: List[SourceItem] = Field(default_factory=list)
    citations: List[Dict[str, Any]] = Field(default_factory=list)
    tools_used: List[str] = Field(default_factory=list)
    confidence_label: str
    confidence_score: float
    execution_trace: List[ExecutionStep] = Field(default_factory=list)
    evidence_signals: Optional[EvidenceSignals] = None
    suggested_queries: Optional[List[str]] = None
    latency_ms: float = 0.0
```

---

## 4. API Specification

### 4.1 Public Conversational Routes (Customer Website Integration)
- **`POST /api/public/conversation`**:
  - **Auth**: None (Public rate limit: 30/min).
  - **Body**: `{"question": str, "history": [{"role": str, "content": str}], "conversation_id": str, "name": str, "lead_id": str}`.
  - **Returns**: `{"answer": str, "suggested_questions": List[str], "intent": "high"|"normal"}`.
  - **Persistence**: Dual-writes exchange to SQLite (`data/app.db`) and `data/conversations.json`.
- **`POST /api/public/chat`**:
  - One-shot public question endpoint returning `{answer, suggested_queries}`.
- **`POST /api/public/lead`**:
  - Initial lead submission / update endpoint. Validates Full Name, Email (accepts work + personal providers; rejects disposable domains), and phone number. Dual-writes to `data/leads.json` (atomically) and PostgreSQL/SQLite `leads` table.
- **`POST /api/public/intent`**:
  - High-intent handoff & discovery call booking endpoint. Accepts `{lead_id, conversation_id, phone, requested_action, summary}`. Validates phone number, updates `leads` table in Supabase with `booking_confirmed=true`, and triggers branded confirmation email via Resend.
- **`GET /widget`**:
  - Served by the standalone frontend from `frontend/dist/widget.html`.
- **`GET /widget-loader.js`**:
  - Lightweight embed script for external sites with auto-origin detection and postMessage resize/close handling.
- **`GET /demo`**:
  - Interactive sample company website with pre-embedded floating widget for instant visual verification.

### 4.2 Removed Legacy Routes & Active Server Webhook
- Legacy protected routes (`/api/query`, `/api/trace/query`, `/api/documents/upload`, `/api/evaluations/*`, `/api/integrations/google-drive/*`, `/api/admin/leads`, `/api/tools`, `/api/auth/status`) were removed and return `404`.
- **`POST /api/sync-url`**: Server-to-server webhook for single-page website re-indexing (`X-Sync-Secret` or HMAC `X-Signature`), active when `WEBSITE_URL` and `WEBSITE_WEBHOOK_SECRET` are set.
- **`GET /api/health`**: Returns service status, active LLM provider, indexed chunk count, index version, and sync configuration flags.

---

## 5. Storage & Persistence Engine

1. **Dual Ingestion Indexes**:
   - **Vector Store (`data/indices/vector_store`)**: Normalized embeddings generated by `all-MiniLM-L6-v2` (dimension: 384), searched via `numpy.dot` cosine similarity and persisted to disk (`embeddings.npy`, `chunks.json`, `parent_documents.json`, `index_meta.json`).
   - **BM25 Lexical Store (`data/indices/bm25_index.json`)**: Pre-tokenized inverted indices with term frequencies, inverse document frequencies, and document lengths.
2. **Relational Database — Supabase PostgreSQL (production) / SQLite (dev fallback)**:
   - `db.py` auto-selects backend based on `DATABASE_URL` env variable. PostgreSQL used when set; SQLite used when unset.
   - PostgreSQL: Supabase hosted, session pooler connection, `psycopg2-binary` driver.
   - SQLite: Write-Ahead Logging (`PRAGMA journal_mode=WAL`), foreign keys enforced, thread-safe via `threading.Lock`.
   - Tables:
     - `users` — visitor/admin identity (id, email, role, provider)
     - `conversations` — chat sessions (id, user_id, title, timestamps)
     - `messages` — individual messages linked to conversations
     - `otp_codes` — 6-digit verification codes (email, code, purpose, expires_at, used)
     - `leads` — full prospect contact + booking details (name, email, phone, company, intent_level, booking_confirmed, etc.)
   - Schema auto-created on startup via `init_db()`.
3. **JSON Flat Files (`data/leads.json`, `data/conversations.json`)**:
   - Maintained as local backup alongside Supabase writes.
4. **Transactional Email — Resend**:
   - `email_service.py` handles all outgoing email via Resend API.
   - OTP verification codes (purpose: `lead` or `admin`) with branded HTML templates.
   - Discovery call confirmation emails with booking details.
   - Gracefully falls back to structured console logging when `RESEND_API_KEY` is unset.

---

## 6. Security & Anti-Exfiltration Guarantees

1. **Anti-Exfiltration Gate**:
   - `AgentRouter.CONFIDENTIAL_INTERNAL_TERMS` tracks internal company tokens (`salary`, `compensation`, `leave policy`, `probation`, `internal budget`, `grievance`).
   - If detected, external web search is unconditionally forbidden, forcing internal RAG or refusal.
2. **AST Execution Sandbox**:
   - Parsing expressions into restricted AST syntax trees prevents arbitrary code execution (`__import__`, `eval`, `open`, subprocesses).
3. **Role-Based Access Control (RBAC)**:
   - Chunks and Google Drive files hold `access_roles` metadata (`admin`, `employee`, `prospect`). Queries executed under `persona="prospect"` automatically filter out non-public chunks before reranking.

---

## 7. Performance & Optimization

- **Single Initialization Cold-Start**: By enforcing `use_reloader=False` in `app.py`, neural network weights load exactly once, eliminating the 11–12s Windows stat-watcher freeze and dropping boot time to **~1.2 seconds**.
- **Model Reuse in Benchmarks**: Benchmark suites pass pre-instantiated `RAGPipeline` pointers, executing decision and retrieval evaluations in a single pass without redundant model reloads.
- **Atomic Pointer Swapping**: Hot-reloading document uploads builds a secondary `RAGPipeline` instance completely in memory before executing `global rag; rag = new_rag`, guaranteeing zero drop-out for in-flight HTTP requests.

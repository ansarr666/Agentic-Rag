# OrionSoft Agentic RAG & Public Consultant Platform

> **Documentation Suite**
> - [Backend API Contract](backend/API_CONTRACT.md)
> - [Backend Setup & Sync Guide](backend/README.md)
> - [Frontend Setup & Embed Guide](frontend/README.md)
> - [Product Requirements Document (PRD)](docs/PRD.md)
> - [Technical Requirements Document (TRD)](docs/TRD.md)
> - [Engineering Handoff Guide](docs/HANDOFF.md)
> - [Deployment Guide](docs/DEPLOY.md)

A production RAG chatbot and lead-qualification platform for OrionSoft Technologies. It pairs hybrid dense/sparse retrieval (`all-MiniLM-L6-v2` + `BM25Okapi` + RRF + `CrossEncoder` reranking) with incremental Google Drive and website knowledge sync, zero-downtime index hot-reloading, a PII-isolated semantic cache, deterministic AST math evaluation, prompt-injection/scope guardrails, and an embeddable React 19 visitor widget.

---

## System Architecture

```text
                          OFFLINE / BACKGROUND SYNC
  ┌─────────────────────────┐   ┌─────────────────────────┐   ┌────────────────────────┐
  │ Local Public Docs       │   │ Google Drive Folder     │   │ Company Website Crawl  │
  │ (backend/data/public)   │   │ (Service Account Sync)  │   │ (robots.txt + Sitemap) │
  └────────────┬────────────┘   └────────────┬────────────┘   └───────────┬────────────┘
               └─────────────────────────────┼────────────────────────────┘
                                             ▼
                        Preprocess -> Recursive Chunking (512 chars)
                        ├── Dense Embeddings (all-MiniLM-L6-v2 + EmbeddingCache)
                        └── Sparse Lexical Index (BM25Okapi)
                                             │
                        Atomic index swap via data/indices/index_version.txt
                                             │
                                             ▼
                              ONLINE CONVERSATIONAL LAYER
  Visitor Message -> Guardrails (Injection / Scope / Flow) -> Small-Talk / Website URL Gate
                                             │
                              PII-Isolated Semantic Cache (0.92 cosine)
                                             │
                     AgentRouter (Calculator / Web Search / Internal RAG)
                                             │
                 Hybrid Retriever (Dense + BM25 + RRF) -> Cross-Encoder Rerank
                                             │
                 Live Page Freshness Override (if time-sensitive & stale)
                                             │
                 LLMProvider (Gemini / Groq / OpenAI / OpenRouter / Grounded Fallback)
                 ├── Strict JSON Response + Pure-English Suggestion Filter
                 └── Enforce Source Links (strip ungrounded URLs)
                                             │
               ┌─────────────────────────────┴─────────────────────────────┐
               ▼                                                           ▼
       Flask REST API                                            React 19 Visitor Widget
    (Port 5000, Gunicorn/Waitress)                             (/, /widget, /demo + config.js)
```

---

## Core Capabilities

1. **Hybrid Retrieval & Cross-Encoder Reranking** ([06_hybrid_retrieval.py](backend/pipeline/06_hybrid_retrieval.py))
   - Dense vector search (`sentence-transformers/all-MiniLM-L6-v2`, 384-dim `numpy` cosine similarity in `VectorStore`) fused with `BM25Okapi` via Reciprocal Rank Fusion (`rrf_k = 60`).
   - Top candidates reranked with `cross-encoder/ms-marco-MiniLM-L-6-v2` (with lexical overlap fallback).
   - SHA-256 `EmbeddingCache` + `check_embedder()` protection to avoid mixing incompatible vector spaces ([04_embeddings_and_vector_db.py](backend/pipeline/04_embeddings_and_vector_db.py)).

2. **Incremental Knowledge Sync & Hot-Reload** ([drive_sync.py](backend/pipeline/drive_sync.py), [website_sync.py](backend/pipeline/website_sync.py))
   - **Google Drive Sync**: Backend service account mirrors one configured Drive folder (`DRIVE_FOLDER_ID`) with MD5/timestamp diffing.
   - **Website Crawler & Webhook**: Crawls `WEBSITE_URL` respecting `robots.txt` and `is_same_site` SSRF guards, converts main content to Markdown, supports CMS single-page webhook updates (`POST /api/sync-url` with `X-Sync-Secret` or HMAC `X-Signature`), and live-fetches stale pages on time-sensitive queries.
   - **Zero-Downtime Reload**: Cross-process file locks (`msvcrt` / `fcntl`) and atomic `index_version.txt` updates swap indices live without restarting the server.

3. **Safety, Guardrails & Caching** ([guardrails.py](backend/pipeline/guardrails.py), [semantic_cache.py](backend/pipeline/semantic_cache.py), [calculator.py](backend/pipeline/tools/calculator.py))
   - Multi-layer input guardrails blocking prompt-injection/role-hijack attempts, off-topic coding/creative/trivia prompts, and repeated/ambiguous loops.
   - PII-isolated `SemanticCache` (skips queries with conversation history, visitor names, emails, phone numbers, or corporate/budget identifiers; purges on index reload).
   - Safe AST math evaluator (`ast.parse` with whitelisted operators and bounded exponent/magnitude; no `eval()` or `exec()`).
   - Anti-exfiltration boundary in `AgentRouter` blocking internal company terms from triggering external web search.

4. **Lead Capture, Alerts & Discovery Call Booking** ([app.py](backend/app.py), [db.py](backend/db.py), [email_service.py](backend/email_service.py))
   - Multi-layer email syntax, typo-suggestion, disposable-domain, and DNS MX/A validation.
   - Dual persistence to PostgreSQL (when `DATABASE_URL` is set) or SQLite (`backend/data/app.db`), plus atomic JSON backups (`leads.json`, `conversations.json`).
   - Sales team email alerts (SMTP primary, Resend fallback) and 1-click Google Calendar, Outlook, and `.ics` discovery call invites.

---

## Project Layout

```text
backend/
  app.py                 Flask API server
  db.py                  PostgreSQL (Supabase) + SQLite persistence
  email_service.py       SMTP / Resend notifications & calendar invite generator
  main.py                CLI entrypoint (--mode ingest | sync | website | query | eval)
  config/                config.yaml & Nginx config
  pipeline/              8-stage RAG pipeline, router, guardrails, sync, tools
  evaluation/            Retrieval & decision evaluation scripts and datasets
  tests/                 Pytest unit & integration suite
frontend/
  index.html             Standalone visitor chat (/)
  widget.html            Embeddable iframe widget (/widget)
  demo.html              Sample host site (/demo)
  public/config.js       Runtime backendUrl override
  src/                   React 19 + TypeScript + Tailwind UI
  tests/                 Node route smoke test
docs/                    PRD, TRD, Handoff, Onboarding, Case Study, Deploy guides
docker-compose.yml       Local backend (5000) + frontend (8080) compose setup
```

---

## Run Locally

### Backend
```powershell
cd backend
python -m pip install -r requirements.txt
Copy-Item .env.example .env
# Configure ALLOWED_ORIGINS=http://localhost:5173 and LLM / DB credentials
python main.py --mode ingest
python app.py
```
Health check: `http://localhost:5000/api/health`.

### Frontend
```powershell
cd frontend
npm ci
npm run dev
```
Open `http://localhost:5173/` (visitor chat), `/widget` (embeddable iframe), or `/demo` (sample integration). Configure `backendUrl` in `frontend/public/config.js` (or `VITE_API_BASE_URL` at build time).

### Docker Compose
```powershell
docker compose up --build
```
Frontend: `http://localhost:8080` · Backend: `http://localhost:5000`.

---

## REST API Endpoints

Full request/response schemas are documented in [backend/API_CONTRACT.md](backend/API_CONTRACT.md). Only public visitor endpoints, `/api/health`, and the secret-protected `/api/sync-url` webhook are exposed (admin/staff endpoints were intentionally removed).

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `POST` | `/api/public/lead` | Captures/updates visitor lead details (`name`, `email`, `phone`, `company`). |
| `POST` | `/api/public/conversation` | Multi-turn visitor chat returning `{answer, suggested_questions, intent}`. |
| `POST` | `/api/public/conversation/stream` | Server-Sent Events (SSE) streaming variant emitting `status`, `token`, and `done` events. |
| `POST` | `/api/public/chat` | Stateless prospect query returning `{answer, suggested_queries}`. |
| `POST` | `/api/public/intent` | Discovery call handoff & booking confirmation with calendar links. |
| `GET` | `/api/public/calendar/invite.ics` | Downloads RFC 5545 `.ics` calendar invite. |
| `POST` | `/api/sync-url` | Re-indexes a single page on `WEBSITE_URL` (requires `WEBSITE_WEBHOOK_SECRET`). |
| `GET` | `/api/health` | Health check, active LLM provider, indexed chunk count, and sync status. |

---

## Tests & Evaluation

### Backend & Frontend Tests
```powershell
cd backend
python -m pytest tests/ -v
```
```powershell
cd frontend
npm run lint
npm test
npm run build
```

### Offline Evaluation & Ablation Suite
```powershell
cd backend
python evaluation/run_eval.py --offline
python evaluation/ablation_study.py
```
- `evaluation/run_eval.py` runs `DecisionEvaluator` against `evaluation/decision_test_cases.json` (22 scenario & adversarial prompts) and `RetrievalEvaluator` against `evaluation/test_queries.json` (29 answerable + 1 unanswerable query, including `Chunk Concept Recall @ 3`), writing JSON reports to `backend/evaluation/results/`.
- `evaluation/ablation_study.py` runs a 5-stage multi-document ablation across `ablation_corpus.json` (`all-MiniLM-L6-v2` + `ms-marco-MiniLM-L-6-v2`):

| Pipeline Stage | Hit@3 | MRR | Concept Recall@3 | Noise Rate | Avg Context Chars | Faithfulness | Latency (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `dense_only` | 100.0% | 1.000 | 100.0% | 23.3% | 535 | 100.0% | 23.41 |
| `hybrid_rrf` | 100.0% | 1.000 | 100.0% | 23.3% | 544 | 100.0% | 21.35 |
| `hybrid_rerank` | 100.0% | 1.000 | 100.0% | 26.7% | 592 | 100.0% | 91.06 |
| `hybrid_rerank_expand` | 100.0% | 1.000 | 100.0% | 33.3% | 833 | 100.0% | 50.98 |
| `full_ccr_pipeline` | 100.0% | 1.000 | 100.0% | 0.0% | 222 | 100.0% | 69.32 |

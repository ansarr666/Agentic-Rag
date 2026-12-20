# Agentic-RAG: Hybrid Retrieval, Scale & Evaluation Platform

> **Documentation Suite**
> - [Backend API Contract](backend/API_CONTRACT.md)
> - [Backend Setup & Sync Guide](backend/README.md)
> - [Frontend Setup & Embed Guide](frontend/README.md)
> - [Product Requirements Document (PRD)](docs/PRD.md)
> - [Technical Requirements Document (TRD)](docs/TRD.md)
> - [Engineering Handoff Guide](docs/HANDOFF.md)
> - [Deployment Guide](docs/DEPLOY.md)
> - [Case Study & Benchmarks](docs/CASE_STUDY.md)
> - [Client Onboarding Guide](docs/CLIENT_ONBOARDING_GUIDE.md)

A production-grade Agentic RAG chatbot, horizontal-scale retrieval stack (`pgvector` + Redis), and multi-hop evaluation platform. It pairs hybrid dense/sparse retrieval (`all-MiniLM-L6-v2` + `BM25Okapi` + RRF + `CrossEncoder` reranking + 2-layer Contextual Compression) with incremental Google Drive and website knowledge sync, zero-downtime index hot-reloading, a PII-isolated semantic cache, deterministic AST math evaluation, prompt-injection/scope guardrails, opt-in Gemini Vision PDF fallback, and an embeddable React 19 widget (demonstrated with a white-label sample tenant, `NexusTech`).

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

5. **Scale, Ingestion & Observability (optional, off by default)** ([04_embeddings_and_vector_db.py](backend/pipeline/04_embeddings_and_vector_db.py), [semantic_cache.py](backend/pipeline/semantic_cache.py), [01_ingestion.py](backend/pipeline/01_ingestion.py), [telemetry.py](backend/pipeline/telemetry.py))
   - `PgVectorStore` (`VECTOR_STORE_BACKEND=pgvector`) moves dense search and RBAC filtering into PostgreSQL.
   - Redis-backed semantic cache and rate limits (`REDIS_URL`, `RATE_LIMIT_STORAGE_URI`) for multi-worker deployments.
   - Gemini Vision fallback re-reads scanned PDF pages with fewer than 50 extracted characters (`MULTIMODAL_INGEST_ENABLED=true`).
   - SSE streaming replies, OpenTelemetry tracing (`OTEL_*`) and Sentry error reporting.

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

Add `--profile scale` to also start PostgreSQL/pgvector and Redis (see [Deployment Guide](docs/DEPLOY.md#optional-scale-profile)).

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

#### Non-Saturated Multi-Hop Benchmark (HotpotQA Distractor Validation, `N = 150` Queries / `1,490` Unique Documents)
```powershell
cd backend
python -m evaluation.benchmark_loader --num-queries 150
python -m evaluation.ablation_study --dataset evaluation/benchmarks/hotpotqa_150.json --output evaluation/results/hotpotqa_150_report.json --export-samples evaluation/results/hotpotqa_samples.json
python -m evaluation.judge_calibration --samples evaluation/results/hotpotqa_samples.json --use-llm-judge
```

| Pipeline Stage | Hit@3 | MRR (95% Bootstrap CI) | Concept Recall@3 | Noise Rate | Avg Context Chars | Latency (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `dense_only` | 91.3% | 0.848 [0.794, 0.898] | 64.7% | 42.9% | 507 | 8.12 |
| `hybrid_rrf` | 94.0% | 0.877 [0.831, 0.920] | 68.0% | 39.8% | 536 | 9.30 |
| `hybrid_rerank` | 97.3% | 0.921 [0.886, 0.956] | 80.5% | 36.7% | 640 | 32.01 |
| `hybrid_rerank_expand` | 97.3% | 0.921 [0.886, 0.956] | 84.0% | 38.0% | 981 | 28.83 |
| `full_ccr_pipeline` | 96.7% | 0.918 [0.880, 0.953] | 72.8% | 32.4% | 483 | 39.05 |

- **Statistical Significance (`N=2000` paired bootstrap & exact McNemar):**
  - `hybrid_rerank` vs `dense_only`: $\Delta\text{MRR} = +0.073\;[+0.023, +0.126]$ ($p = 0.0010$), McNemar Hit@3 $p = 0.0352$, Distractor Noise $-6.2\%$ ($p = 0.0020$).
  - `full_ccr_pipeline` vs `hybrid_rerank_expand`: Context shrinks by $-499$ chars ($p < 0.0001$) and Noise drops $-5.6\%$ ($p < 0.0001$) with no significant MRR change ($\Delta\text{MRR} = -0.003$, $p = 0.7120$); aggressive single-query sentence compression trades off some multi-hop bridge recall ($84.0\% \rightarrow 72.8\%$).
- **Multi-Judge Faithfulness Calibration (`N = 36` samples, `mean_cross_judge_std = 0.0678`):**
  - `deterministic_claims` (`91.7%` pass, gold-probe $\kappa = 0.6667$) vs `entity_negation_audit` (`88.9%` pass, gold-probe $\kappa = 1.000$) achieves $\kappa = 0.8421$ ($97.2\%$ agreement); live `llm_gemini` (`69.4%` pass, `0/36` abstained) achieves $\kappa = 0.4425$ vs `entity_negation_audit` and $\kappa = 0.3425$ vs `deterministic_claims`, quantifying how heuristic checkers overestimate groundedness relative to LLM-as-Judge.

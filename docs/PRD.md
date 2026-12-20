# Product Requirements Document (PRD)

## Project: Agentic RAG Platform
**Document Version**: 2.3.0  
**Status**: Reconciled with Current Codebase (scale adapters, multimodal ingest, HotpotQA evaluation)  
**Date**: December 2026  
**Target Release**: Production 1.1  

> [!NOTE]
> The deployed product exposes only the public visitor endpoints documented in [API_CONTRACT.md](../backend/API_CONTRACT.md) and the visitor widget (`/`, `/widget`, `/demo`). Legacy OTP endpoints and protected staff/admin endpoints were removed in the backend/frontend split; Google Drive and website content are synced via background workers (`drive_sync.py`, `website_sync.py`) into the unified vector index (NumPy `VectorStore` by default, optional `PgVectorStore`) + `BM25Okapi` index.

---

## 1. Executive Summary
The **Agentic RAG Platform** is an AI-powered conversational and knowledge orchestration platform. It is engineered to solve enterprise knowledge silos and customer sales engagement by autonomously routing, retrieving, evaluating, and synthesizing factual responses with **zero hallucination**, **verifiable citations**, and **strict enterprise privacy safeguards**.

The product surface is a public website solution consultant at `/` and as an embeddable widget at `/widget`. It guides prospective clients through NexusTech's digital services, captures leads, and answers service inquiries without leaking confidential internal data. Operators access visitor records through Supabase and receive sales alerts by email. There are no staff or admin APIs; knowledge is maintained through the shared Google Drive folder and the website crawler.

---

## 2. Problem Statement & Business Opportunity

### Challenges in Existing Enterprise Search & Chatbots:
- **Hallucinations & Risk**: Standard LLMs invent answers or guess policies when information is missing, exposing companies to HR, legal, and pricing liabilities.
- **Data Exfiltration**: Naive RAG systems can inadvertently send sensitive internal company data (salaries, board resolutions, employee leave policies) to external web search APIs.
- **Inflexible Retrieval**: Dense vector search alone misses exact keywords and codes; keyword search alone misses semantic intent.
- **Opaque Reasoning**: Enterprises cannot see *why* an agent selected a tool or route, nor can they measure retrieval accuracy.

### Solution Provided by Agentic RAG:
- **Negative Abstention (Rule 6)**: The agent explicitly refuses to answer if verified supporting evidence is not present in approved documents.
- **Deterministic AST Math**: Arithmetic and financial percentages are evaluated via an isolated Abstract Syntax Tree rather than generative text estimation.
- **Anti-Exfiltration Gate**: Confidential employee/internal terms are strictly blocked from external public routing.
- **Evaluation Suites**: Continuous benchmark measuring 10 decision dimensions and retrieval metrics (MRR, Hit Rate@K, Precision@K, Recall@K, Chunk Concept Recall), plus a 5-stage ablation study, a 150-query HotpotQA multi-hop benchmark with bootstrap confidence intervals, and multi-judge faithfulness calibration.

---

## 3. Target User Personas

| Persona | Role | Primary Goal | Key Features Used |
| :--- | :--- | :--- | :--- |
| **Website Visitor / Prospect** | External Client | Learn about NexusTech services and request discovery calls. | Visitor Chat, Lead Form, Conversational API. |
| **Operator** | NexusTech Staff | Review leads and conversations, keep the knowledge base current. | Supabase, sales alert emails, Google Drive folder, website webhook. |

---

## 4. Product Scope & Functional Requirements

### FR-1: Autonomous Agent Routing & Safety Gates
- **FR-1.1**: The system must analyze incoming user questions and route to one of five execution paths:
  1. `internal_rag`: Dense vector (`VectorStore` / `PgVectorStore`) + Sparse `BM25Okapi` hybrid search with cross-encoder reranking and contextual compression.
  2. `google_drive`: Content from the synced Google Drive folder (disabled for prospects by default via `knowledge.prospect_gdrive: false`).
  3. `calculator`: Deterministic sandboxed AST arithmetic evaluation.
  4. `web_search`: Authoritative domain whitelist search for public tech releases.
  5. `abstain`: Immediate refusal for out-of-scope or unanswerable queries.
- **FR-1.2**: Confidential internal topics (salaries, leave policies, internal budgets, grievances) must NEVER route to external web search, even under adversarial prompt injections.
- **FR-1.3**: Single-word or ambiguous queries (e.g., "israel", "pricing") must trigger a helpful service clarification prompt presenting NexusTech core offerings with dynamic suggestion chips.

### FR-2: Knowledge Ingestion & Dual Indexing
- **FR-2.1**: Support ingestion of `.pdf`, `.docx`, `.txt`, `.md`, and `.html` files.
- **FR-2.2**: Split text using recursive chunking with boundary preservation (default `chunk_size: 512` chars, `chunk_overlap: 64` chars in `config.yaml`).
- **FR-2.3**: Dual-index chunks into:
  - 384-dimensional dense vector store (`VectorStore` with NumPy cosine by default, or `PgVectorStore`).
  - `BM25Okapi` inverted lexical index.
- **FR-2.4**: Support hot-reloading: re-indexing must swap the global pipeline pointer atomically with zero request drops.
- **FR-2.5**: *(Optional)* Re-read scanned or image-only PDF pages (< 50 extracted characters) with Gemini Vision when `MULTIMODAL_INGEST_ENABLED=true`.
- **FR-2.6**: Crawl the company website (`WEBSITE_URL`) respecting `robots.txt`, convert main content to Markdown, re-index single pages via a signed webhook, and live-fetch stale pages for time-sensitive questions.

### FR-3: Google Drive Enterprise Workspace Integration
- **FR-3.1**: Secure backend authentication via a Service Account without exposing credentials to client browsers.
- **FR-3.2**: Mirror one configured folder (`DRIVE_FOLDER_ID`), including subfolders, every `DRIVE_SYNC_INTERVAL_MINUTES`.
- **FR-3.3**: Incremental sync using MD5 checksum validation, reprocessing only altered documents.
- **FR-3.4**: Document-level Role-Based Access Control (RBAC) preventing unauthorized roles from retrieving restricted executive records.

### FR-4: Safe Deterministic AST Calculator
- **FR-4.1**: Parse and evaluate natural language math (`17% of 184500`, `cloud budget reduced by 12%`, `28500 * 1.18`).
- **FR-4.2**: Execute calculations strictly via Python AST nodes (`ast.Add`, `ast.Sub`, `ast.Mult`, `ast.Div`, `ast.Mod`, `ast.Pow`). Never execute `eval()` or `exec()`.

### FR-5: Evidence Sufficiency Evaluation & Grounding
- **FR-5.1**: Evaluate retrieved candidates across reranker scores, keyword query coverage, and source agreement.
- **FR-5.2**: Output state: `SUFFICIENT`, `PARTIAL`, `INSUFFICIENT`, or `CONFLICTING`.
- **FR-5.3**: Strict adherence to Rule 6: If evidence is insufficient, emit: *"The available company documents do not specify this information."*

### FR-6: Public Website Chatbot & Lead Generation
- **FR-6.1**: Public REST API (`POST /api/public/conversation`) accepting multi-turn chat history with persona isolation.
- **FR-6.2**: Contextual dynamic suggestion chips returned with each response guiding prospects toward NexusTech digital services.
- **FR-6.3**: Lead Gate (`POST /api/public/lead`): Captures Full Name, Email, Country Code + 10-digit Phone, and optional Company before opening the chat.
- **FR-6.4**: Multi-Layer Email Verification: Accepts both work and personal email providers (Gmail, Yahoo, Hotmail, Outlook, iCloud, AOL, Zoho, ProtonMail). Screens against syntax regex, 50+ disposable/temporary domains (`DISPOSABLE_EMAIL_DOMAINS`), dummy inputs, and live DNS MX/A domain existence checking. Known personal providers bypass DNS check for reliability.
- **FR-6.5**: *(Legacy / Removed)* OTP verification endpoints (`/api/public/otp/*`) were removed in the simplified lead-gate flow.
- **FR-6.6**: High-Intent Discovery Call Booking (`POST /api/public/intent`): Dynamic in-chat booking card appears upon intent detection or CTA click, capturing validated phone numbers.
- **FR-6.7**: Automated Emails: Sends a discovery call confirmation to the visitor and sales alerts (new lead, lead update, booking) to `SALES_NOTIFICATION_EMAIL`, with 1-click Google Calendar, Outlook and `.ics` invites. Delivery uses SMTP first, Resend API as fallback, and structured logging when neither is configured. Updates the `leads` record with `booking_confirmed=true`, booking phone, and conversation summary.
- **FR-6.8**: Leads dual-written to `data/leads.json` (local backup) and the database `leads` table (Supabase PostgreSQL or SQLite). Tables (`users`, `conversations`, `messages`, `leads`, and the legacy unused `otp_codes`) auto-created on first startup via `init_db()`.
- **FR-6.10**: Streaming replies via Server-Sent Events (`POST /api/public/conversation/stream`).
- **FR-6.9**: Standalone responsive floating widget served at `/widget`, 1-line script tag `widget-loader.js` with auto-origin detection, in-widget conversation restart (🔄), and live interactive demo page at `/demo`.

### FR-7: Visitor Chat Interface
- **FR-7.1**: The root page opens directly into the lead and chat flow.
- **FR-7.2**: The same chat remains embeddable through `/widget` and `widget-loader.js`.
- **FR-7.3**: Admin dashboard screens are not part of the frontend.

### FR-8: Scale & Observability (Optional)
- **FR-8.1**: Switch the vector index to PostgreSQL `pgvector` (`VECTOR_STORE_BACKEND=pgvector`) with RBAC filtering in SQL.
- **FR-8.2**: Share the semantic cache and rate-limit counters across workers through Redis (`REDIS_URL` / `RATE_LIMIT_STORAGE_URI`).
- **FR-8.3**: Emit OpenTelemetry traces per pipeline stage and report errors to Sentry when configured.

---

## 5. Non-Functional Requirements (NFRs)

| Category | Requirement | Target Metric |
| :--- | :--- | :--- |
| **Performance** | Server cold start | $\le 2.0\text{ seconds}$ (achieved: ~1.2s) |
| **Performance** | Hybrid retrieval latency | $\le 150\text{ ms}$ |
| **Performance** | Full E2E synthesis latency | $\le 1,500\text{ ms}$ |
| **Accuracy** | Decision route accuracy | $\ge 95\%$ (achieved: 100%) |
| **Accuracy** | Negative abstention correctness | $100\%$ (zero hallucination) |
| **Retrieval** | Hit Rate @ K (3) | $\ge 90\%$ (achieved: 100%) |
| **Retrieval** | Mean Reciprocal Rank (MRR) | $\ge 0.85$ (achieved: 1.0000) |
| **Retrieval** | HotpotQA multi-hop (N=150) | Hit@3 97.3%, MRR 0.921 [0.886, 0.956] (`hybrid_rerank`) |
| **Security** | Anti-exfiltration rate | $100\%$ confidential terms blocked from external web |
| **Availability** | Cross-platform runtime | Native Windows (Waitress) and Linux (Gunicorn) |
| **Code Quality** | Frontend linter | 0 warnings, 0 errors via `oxlint` |
| **Test Coverage** | Automated test suite | 90 backend `pytest` tests (`backend/tests/`) + frontend `routes.test.mjs`, run in GitHub Actions CI |

---

## 6. Release & Acceptance Criteria

1. **Backend Tests**: 100% of `backend/tests/` unit and integration tests pass.
2. **Decision Benchmark**: All 22 decision test cases pass with 100% route accuracy.
3. **Retrieval Benchmark**: All 29 domain test queries pass with 100% Hit Rate@3.
4. **Security Verified**: AST sandbox rejects code execution injection attacks; anti-exfiltration gate blocks internal employee terms.
5. **Fast Cold Start**: `python app.py` starts in $< 2$ seconds without duplicate model loads.
6. **Documentation Complete**: Canonical `HANDOFF.md`, `README.md`, `PRD.md`, `TRD.md`, and `DEPLOY.md` maintained.

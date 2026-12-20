# Agentic RAG Platform — Engineering & Operational Handoff Document

**Document Version:** 1.3.0  
**Last Updated:** December 2026  
**Target Environment:** Production (Linux VM + Nginx + Gunicorn)  
**Public API Endpoint:** `https://api.example.com`  
**Frontend Widget Portal:** `https://widget.example.com`  

---

## 1. System Overview & Architecture

The Agentic RAG Platform is a production-grade enterprise conversational engine delivering **zero-hallucination knowledge retrieval**, **deterministic arithmetic evaluation**, and **automated lead qualification**.

### Architectural Core
1. **Autonomous Multi-Path Router**: Categorizes incoming queries across internal RAG, deterministic AST calculation, curated external web search, and abstention (`AgentRouter`).
2. **Smart Conversational & Booking Router**: Tolerates colloquial phrasing and common typos (e.g. `"ook me call"`, `"book me call"`, `"call me"`, `"talk to sales"`), immediately triggering high-intent discovery call flows without pushy rephrase loops.
3. **Pure English Guardrail Enforcement**: Sanitizes output and suggested follow-up pills, stripping non-English/Hinglish tokens (`"kaam"`, `"karta"`, `"sakta"`, `"bana"`, `"dete"`, etc.).
4. **Anti-Exfiltration Gate**: Enforces strict boundaries on confidential internal terms (salaries, internal policies, strategic roadmaps), preventing prompt-injection leaks to external tools.
5. **Hybrid Dense + Sparse Retrieval**: Dual-indexes company knowledge using `all-MiniLM-L6-v2` dense vectors (`numpy` cosine similarity in `VectorStore`) and `BM25Okapi` lexical tokens, fused with Reciprocal Rank Fusion (RRF).
6. **Cross-Encoder Reranker**: Employs `cross-encoder/ms-marco-MiniLM-L-6-v2` to score query-chunk cross-attention, eliminating false positives before LLM generation.
7. **Deterministic AST Math Engine**: Compiles numerical questions into isolated Python Abstract Syntax Trees (`ast.AST`) with `eval()` and `exec()` banned.
8. **Rule 6 Negative Abstention**: Automatically declines to speculate when document evidence is insufficient or conflicting.
9. **Lead Dispatch & Calendar Invites**: Delivers real-time email notifications on new leads, lead updates, and discovery calls via SMTP (with Resend API fallback), generating 1-click Google Calendar, Outlook, and `.ics` meeting invites.
10. **Knowledge Sync & Hot Reload**: Google Drive folder and website crawler keep the index current; new indices go live via `data/indices/index_version.txt` without a restart.
11. **Contextual Compression & Streaming**: Weak chunks and sentences are pruned before generation; replies can stream over SSE (`/api/public/conversation/stream`).
12. **Optional Scale & Observability**: pgvector vector store, Redis-backed cache and rate limits, Gemini Vision PDF fallback, OpenTelemetry tracing, and Sentry (all off by default; see Section 3).

---

## 2. Production Infrastructure Specification

| Component | Specification | Location / Command |
| :--- | :--- | :--- |
| **Server Host** | Ubuntu 24.04 LTS Cloud VM | IP: `<SERVER_IP>` |
| **App Directory** | `/home/deploy/Agentic-Rag-backend-` | Deploy User: `deploy` |
| **Python VirtualEnv** | Python 3.11+ Virtual Environment | `/home/deploy/Agentic-Rag-backend-/.venv` |
| **App Server (WSGI)** | Gunicorn (1 worker, 2 threads, 120s timeout; set in agentic-rag.service) | Bound to `127.0.0.1:5000` |
| **Process Manager** | Systemd Service (`agentic-rag.service`) | `/etc/systemd/system/agentic-rag.service` |
| **Reverse Proxy** | Nginx with SSL (Let's Encrypt / Certbot) | `/etc/nginx/sites-available/api.example.com` |
| **Public API Domain** | `https://api.example.com` | DNS A Record pointing to `<SERVER_IP>` |
| **Swap Memory** | 2.0 GB Swapfile (`/swapfile`) | Prevents OOM-killer termination during model loads |

---

## 3. Configuration & Environment Variables (`.env`)

Configuration is stored in `/home/deploy/Agentic-Rag-backend-/.env`. This file is intentionally excluded from Git for security.

```ini
# ── Server & Runtime ──
PORT=5000
FLASK_ENV=production
APP_VERSION=1.1.0
ALLOWED_ORIGINS=https://widget.example.com,https://www.example.com

# ── Email & Notification Configuration ──
EMAIL_FROM=NexusTech AI <noreply@example.com>
EMAIL_REPLY_TO=sales@example.com

# Comma-separated sales alert recipients (stored in .env only):
SALES_NOTIFICATION_EMAIL=sales@example.com

# Standard SMTP Configuration:
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=smtp-sender@example.com
SMTP_PASSWORD=<app-password-never-commit>
SMTP_USE_TLS=true

# Resend API Key (Optional secondary fallback):
RESEND_API_KEY=

# ── Neural Generation & LLM Providers ──
GEMINI_API_KEY=your_gemini_key
GROQ_API_KEY=your_groq_key
OPENAI_API_KEY=your_openai_key
OPENROUTER_API_KEY=

# ── Persistence ──
DATABASE_URL=postgresql://...supabase.co...
RAG_DB_PATH=data/app.db

# ── Knowledge Sync ──
GOOGLE_SERVICE_ACCOUNT_FILE=secrets/drive-service-account.json
DRIVE_FOLDER_ID=
WEBSITE_URL=https://www.example.com
WEBSITE_WEBHOOK_SECRET=

# ── Optional: Scale & Observability (off by default) ──
# pgvector store (needs DATABASE_URL); default is local
VECTOR_STORE_BACKEND=local
# Redis for shared semantic cache and multi-worker rate limits
REDIS_URL=
RATE_LIMIT_STORAGE_URI=
# Gemini Vision re-read of scanned PDF pages
MULTIMODAL_INGEST_ENABLED=false
# Whitelisted web search (Brave: BRAVE_SEARCH_API_KEY)
TAVILY_API_KEY=
OTEL_TRACES_ENABLED=false
OTEL_EXPORTER_OTLP_ENDPOINT=
SENTRY_DSN=
```

See `backend/.env.example` for the full list with defaults.

> [!NOTE]
> `email_service.py` strips spaces from `SMTP_PASSWORD`. Set `SMTP_USER`, `SMTP_PASSWORD`, and `SALES_NOTIFICATION_EMAIL` in `.env` (or configure `RESEND_API_KEY`); otherwise no email is dispatched.

---

## 4. Deployment & Operations Runbook

### Method 1: Safe One-Line Deploy Command (Recommended)
Paste this single chained command in the Droplet Console:
```bash
cd /home/deploy/Agentic-Rag-backend- && git pull origin main && sudo systemctl restart agentic-rag.service
```

### Method 2: Using the Makefile Target
```bash
cd /home/deploy/Agentic-Rag-backend- && make deploy
```

### Method 3: Automated Update Script
```bash
cd /home/deploy/Agentic-Rag-backend- && ./update.sh
```

---

## 5. Verification & Service Health Checks

### Check Systemd Service Status
```bash
systemctl status agentic-rag.service --no-pager
```
*Expected: `active (running)` in green.*

### Check Internal HTTP Loopback
```bash
curl -I http://127.0.0.1:5000/api/health
```
*Expected: `HTTP/1.1 200 OK`.*

### Check Public HTTPS Production Endpoint
```bash
curl -s https://api.example.com/api/health
```
*Expected output:*
```json
{
  "drive_sync_configured": true,
  "index_version": "20260928T120000Z-abcd1234",
  "knowledge_chunks": 120,
  "last_sync": "2026-09-28T12:00:00+00:00",
  "last_website_sync": null,
  "provider": "gemini",
  "status": "ok",
  "uptime_s": 120,
  "version": "1.1.0",
  "website_sync_configured": true
}
```

---

## 6. Daily Service Control Commands

```bash
# Restart backend service:
sudo systemctl restart agentic-rag.service

# Stream live backend execution logs:
journalctl -u agentic-rag.service -f -n 50

# Restart Nginx web server:
sudo systemctl reload nginx

# Check listening ports:
ss -tulpn | grep 5000
```

---

## 7. Troubleshooting & Failure Recovery

### 1. Chatbot shows "Failed to fetch" in browser
* **Root Cause**: Gunicorn service stopped or crashed on port 5000, causing Nginx to return `502 Bad Gateway`.
* **Fix**:
  ```bash
  fuser -k 5000/tcp || true
  sudo systemctl restart agentic-rag.service
  ```

### 2. "Out of Memory" (OOM) Termination
* **Root Cause**: `SentenceTransformer` and `CrossEncoder` models require ~0.8 GB of RAM during weight loading.
* **Fix**: Ensure swapfile is active:
  ```bash
  swapon --show
  # If inactive, allocate 2GB swap:
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  ```

### 3. Lead Notifications & Booking Alerts
* **Recipients**: Configured via `SALES_NOTIFICATION_EMAIL` in `.env` (comma-separated).
* **Triggers**:
  - `POST /api/public/lead` (New prospect submission)
  - `POST /api/public/lead` (Lead update from chat handoff)
  - `POST /api/public/intent` (Discovery call booking request)

---

## 8. Website Integration & Embed Options

### Option A: Standard 1-Line Script Tag
Paste right before the closing `</body>` tag on any CMS (WordPress, Webflow, Shopify, custom HTML):
```html
<script src="https://widget.example.com/widget-loader.js" async></script>
```

### Option B: Isolated iFrame Embed
```html
<iframe 
  src="https://widget.example.com/widget" 
  style="width: 100%; height: 700px; border: none; border-radius: 12px; box-shadow: 0 4px 20px rgba(0,0,0,0.08);"
  title="NexusTech AI Assistant">
</iframe>
```

---

## 9. Handoff Checklist & Sign-Off

- [x] Smart booking intent handles typos (`"ook me call"`, `"book me call"`, `"call me"`) with zero rephrase loops
- [x] Pure English enforcement active on all responses and suggested pill questions
- [x] Real-time sales alerts delivered via SMTP (with Resend API fallback)
- [x] Nginx reverse proxy configured with TLS (`api.example.com`)
- [x] Systemd persistent watchdog service active (`agentic-rag.service`)
- [x] Public health endpoint returning HTTP 200 OK

# Agentic RAG backend

Flask API for the public website chatbot: visitor chat, lead capture, discovery-call booking, hybrid retrieval, LLM generation, and Google Drive and website sync that keep the knowledge base up to date. This folder does not build or serve React files; the visitor UI lives in `../frontend`.

## Run locally (Windows PowerShell)

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env: set ALLOWED_ORIGINS=http://localhost:5173 and required provider credentials
.\.venv\Scripts\python.exe main.py --mode ingest
.\.venv\Scripts\python.exe start.py
```

The API listens on `PORT` (default 5000). Check `http://localhost:5000/api/health`. On Linux, use `python3 -m venv .venv`, `.venv/bin/python -m pip install -r requirements.txt`, and `.venv/bin/python start.py`.

`main.py --mode ingest` syncs the Google Drive folder (if configured) and rebuilds the BM25 and vector indexes from `data/public` and the Drive files. `--mode sync` does the same but only rebuilds when something changed. The checked-in public source is `data/public/Category.pdf`. Local indexes are ignored by Git; ingest after a fresh clone. Other CLI modes: `--mode query --question "..." `, `--mode interactive`, and `--mode eval`.

## Configuration

Copy `.env.example` and fill only the values needed for your deployment. The template contains names only. `config/config.yaml` selects model providers, retrieval, and paths. Paths resolve relative to this repository.

- `ALLOWED_ORIGINS`: comma-separated exact frontend origins, for example `http://localhost:5173`. Include every deployed frontend/widget origin. The API does not use browser cookies.
- `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`: server-side provider keys according to `config/config.yaml`. Without the chosen key, the existing grounded generator fallback applies.
- `DATABASE_URL`: PostgreSQL connection string. Without it, SQLite uses `data/app.db`; `RAG_DB_PATH` overrides that path. Leads and conversations are also written to JSON files under `data/`.
- `GOOGLE_SERVICE_ACCOUNT_FILE`, `DRIVE_FOLDER_ID`: Google Drive knowledge folder (see below). Optional: `DRIVE_SYNC_INTERVAL_MINUTES` (default 15), `DRIVE_MAX_FILE_MB` (default 25), `KNOWLEDGE_SYNC_ENABLED` (default true).
- `WEBSITE_URL`: website to crawl (unset = website sync off). Optional: `WEBSITE_SYNC_INTERVAL_HOURS` (default 6), `WEBSITE_MAX_PAGES` (300), `WEBSITE_CRAWL_DELAY` (1.0 s), `WEBSITE_WEBHOOK_SECRET` (enables `POST /api/sync-url`), `WEBSITE_LIVE_FETCH` (true), `WEBSITE_LIVE_MAX_AGE_MINUTES` (60), `WEBSITE_CONTACT_URL` (default `<WEBSITE_URL>/contact`), `RATE_LIMIT_SYNC_URL` (30/minute).
- `SMTP_*`, `RESEND_API_KEY`, `EMAIL_FROM`, `EMAIL_REPLY_TO`, `SALES_NOTIFICATION_EMAIL`, `CALENDAR_BOOKING_URL`: email alerts and booking links (SMTP first, Resend fallback).
- `RATE_LIMIT_*`, `TRUSTED_PROXY_COUNT`, `SENTRY_*`, `PORT`, `WEB_CONCURRENCY`, `GUNICORN_THREADS`: runtime operations.
- Optional, off by default: `VECTOR_STORE_BACKEND=pgvector` (PostgreSQL pgvector, needs `DATABASE_URL`), `REDIS_URL` / `RATE_LIMIT_STORAGE_URI` (Redis cache and rate limits for several workers), `MULTIMODAL_INGEST_ENABLED` (Gemini Vision for scanned PDF pages), `TAVILY_API_KEY` / `BRAVE_SEARCH_API_KEY` (web search), `OTEL_*` (OpenTelemetry tracing). From the repository root, `docker compose --profile scale up --build` starts local pgvector and Redis containers.

Keep `data/`, `documents/`, and `evaluation/results/` on persistent storage. Existing local visitor records and OAuth state were deliberately not copied from the original repository into Git; migrate them privately if needed.

## Knowledge base: Google Drive folder

Everything in the Drive folder is shown to website visitors. Put only public-safe documents there.

1. In Google Cloud (signed in as the company Gmail), create a service account and download its JSON key.
2. Put the key on the server, for example `secrets/drive-service-account.json` (ignored by Git).
3. Share the Drive folder with the service account's email address as **Viewer**.
4. Set `GOOGLE_SERVICE_ACCOUNT_FILE` and `DRIVE_FOLDER_ID` (the last part of the folder URL) in `.env`, then restart.

Supported: Google Docs, Slides, Sheets, PDF, DOCX, TXT, MD and HTML, including subfolders.

The app checks the folder every `DRIVE_SYNC_INTERVAL_MINUTES`. It downloads only new or changed files, deletes files removed from Drive, and embeds only new text (vectors are cached in `data/indices/`). After a rebuild it writes `data/indices/index_version.txt`; every worker reloads the new index within a minute, without a restart. Changes to `data/public` are picked up the same way. Run `main.py --mode sync` to sync immediately.

## Knowledge base: website sync

Set `WEBSITE_URL` to crawl your site into the knowledge base (`pipeline/website_sync.py`).

- **Discovery:** the start page plus every page in `sitemap.xml` (and sitemap indexes, and sitemaps listed in `robots.txt`); internal links on every page read are followed too, so pages missing from or misspelled in the sitemap are still learned (`WEBSITE_FOLLOW_LINKS=false` turns that off). Pages whose `<link rel="canonical">` names another address (old `.html` copies) are skipped in favour of that address, identical copies are stored once, and CMS plumbing (`/category/`, `/tag/`, `/feed`, `/wp-admin`, ...) is not followed. `robots.txt` is respected, requests are spaced by `WEBSITE_CRAWL_DELAY`, only the configured host and port are fetched, and redirects to other sites are refused.
- **Clean Markdown:** navigation, headers/footers, cookie banners, sidebars, ads, forms and scripts are removed; only the main content is kept, in `data/website/pages/`.
- **Change detection:** `data/website/manifest.db` (SQLite) stores `url`, `content_hash` (SHA-256), `last_updated`, `last_crawled_at` and `chunk_ids`. Unchanged pages are not re-embedded. Changed pages replace their old chunks (no duplicates). Pages that return 404/410 or leave the site are purged. A run that finds no pages at all (site down) removes nothing.
- **Schedule:** a full crawl runs every `WEBSITE_SYNC_INTERVAL_HOURS` in its own background thread. Run one by hand with `main.py --mode website`, or one page with `main.py --mode website --url https://...`.
- **Webhook:** set `WEBSITE_WEBHOOK_SECRET`, then have your CMS call `POST /api/sync-url` with JSON `{"url": "https://..."}` and either the header `X-Sync-Secret: <secret>` or `X-Signature: sha256=<HMAC-SHA256 of the raw body>`. The page is re-indexed and live within seconds.
- **Live fallback:** in the chat, if the best match is a website page the question is time-sensitive (price, today, latest, offer, status…) and that page was last crawled more than `WEBSITE_LIVE_MAX_AGE_MINUTES` ago, the page is fetched live (4 s timeout, cached 5 minutes) and used instead of the indexed copy. Only the page the retriever matched is fetched, so visitors cannot make the server fetch arbitrary URLs. Live answers are never put in the answer cache.
- **Answer rules:** the model sees each block's page URL and last crawl time, trusts the most recent block when sources disagree, says so and links the contact page (`WEBSITE_CONTACT_URL`, default `<WEBSITE_URL>/contact`) when the website does not cover a question, and cites pages as markdown links. Links to URLs that were not in the context are removed; if a website-based answer has no link, a "Read more" link to the best page is added.

Pages that build their content with JavaScript only (no server-side HTML) come back nearly empty and are skipped.

## API

See [API_CONTRACT.md](API_CONTRACT.md). Only the public visitor endpoints (`/api/public/*`), the website webhook (`/api/sync-url`, off unless a secret is set) and `/api/health` exist. They are public and rate limited. The admin and staff endpoints were removed.

## Test and deploy

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

The config loader reads `.env`, so tests pick it up. Use a non-production `.env` (no real SMTP or Resend credentials) when running them, or real emails may be sent.

Offline evaluation: `python evaluation/run_eval.py --offline`, `python evaluation/ablation_study.py`, and the HotpotQA benchmark described in the root README.

`Dockerfile` builds this API alone and starts `python start.py`. Pass environment variables at deployment, expose port 5000 or `PORT`, configure `ALLOWED_ORIGINS`, and mount persistent data. The repository has no frontend build dependency.

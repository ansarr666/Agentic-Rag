# Separate deployment

The repository has two independent applications. `backend/` contains Flask, RAG models, search indices, and data. `frontend/` contains the static React visitor site and widget. The frontend calls the backend's existing `/api/*` routes.

## Backend

1. Set secrets and configuration as environment variables, or copy `backend/.env.example` to `backend/.env`. Keep `backend/.env` out of source control and the frontend build.
2. Set `ALLOWED_ORIGINS` to the deployed frontend origin, without a trailing slash. Use commas for multiple origins. For local development use `http://localhost:5173`; the Docker frontend uses `http://localhost:8080`.
3. Set `DATABASE_URL` to Supabase PostgreSQL when visitor records should be stored there. The SQLite fallback and search indices use `backend/data/`.

Run locally from `backend/`:

```powershell
python -m pip install -r requirements.txt
python app.py
```

Check `http://localhost:5000/api/health`. The backend Docker image builds with `docker build -t rag-backend ./backend` from the repository root. Persist `backend/data/` across deployments; it contains the search indices, and may contain local leads and conversations. The image excludes `.env`, local visitor records, SQLite files, and saved Google Drive tokens.

## Frontend

Set `backendUrl` in `frontend/public/config.js` to the public backend origin, such as `https://api.example.com`. The site reads this one value at runtime. After deployment, update the served `config.js` file to change the backend URL without rebuilding the React bundle. Do not put API keys or database credentials in it.

Run locally from `frontend/`:

```powershell
npm ci
npm run dev
```

The site is at `http://localhost:5173`; `/widget` and `/demo` remain available. Build static files with `npm run build` and deploy `frontend/dist/` to a static host that serves `/widget` from `widget.html` and `/demo` from `demo.html`. The frontend Dockerfile and Nginx config provide this routing.

## Local containers

From the repository root, run `docker compose up --build`. The frontend is `http://localhost:8080` and the backend is `http://localhost:5000`. Compose mounts `frontend/public/config.js` into the frontend container so the backend URL remains editable, and mounts `backend/data/` to retain data.

The two folders can also be built and deployed separately. Keep the backend CORS origin and frontend `backendUrl` aligned.

## Optional scale profile

`docker compose --profile scale up --build` also starts PostgreSQL with pgvector (port 5432) and Redis (port 6379). To use them, set these in `backend/.env`:

```ini
VECTOR_STORE_BACKEND=pgvector
DATABASE_URL=postgresql://postgres:postgres@pgvector:5432/agentic_rag
REDIS_URL=redis://redis:6379/0
RATE_LIMIT_STORAGE_URI=redis://redis:6379/0
```

Change the default Postgres password (`POSTGRES_PASSWORD`) before using this outside a local machine. Without these settings the backend uses the local NumPy vector store and in-memory caches.

## CI

`.github/workflows/ci.yml` runs the backend pytest suite, the offline evaluation and ablation benchmarks, and the frontend lint, route test and build on pushes and pull requests to `main`.

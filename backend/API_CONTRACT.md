# HTTP API contract

Backend base URL is supplied to the frontend by `VITE_API_BASE_URL` or `/config.js` `backendUrl`. All JSON POSTs use `Content-Type: application/json`. Responses are JSON. Failed requests use an HTTP error status and `{"error": "..."}` (some 500s include `request_id`); `429` indicates a rate limit. CORS permits exact origins in backend `ALLOWED_ORIGINS`.

All endpoints are public and send no credential. The admin and staff endpoints (`/api/query`, `/api/documents/upload`, `/api/integrations/google-drive/*`, `/api/admin/leads`, `/api/tools*`, `/api/evaluations/*`, `/api/trace/query`, `/api/auth/status`) were removed. Documents are now added through the shared Google Drive folder (see README).

## Endpoints called by the frontend

| Method | Path | Request | Success response |
| --- | --- | --- | --- |
| POST | `/api/public/lead` | JSON `name,email,phone,country_code,company?` | `success,lead_id,conversation_id` |
| POST | `/api/public/conversation` | JSON `question,history:[{role,content}],lead_id,conversation_id,name` | `answer,suggested_questions,intent` |
| POST | `/api/public/conversation/stream` | Same JSON payload as `/api/public/conversation` | `text/event-stream` SSE (`status`, `token`, `done`) |
| POST | `/api/public/intent` | JSON `lead_id,conversation_id,phone,requested_action,summary` | `success,message,calendar_links` |

Validation errors are normally `400`, unexpected failures `500`, and rate limits `429`.

## Other endpoints

| Method | Path | Use |
| --- | --- | --- |
| GET | `/api/health` | Health, provider, uptime, number of indexed chunks, index version, last knowledge sync, telemetry summary |
| POST | `/api/public/chat` | Stateless prospect query: `question` to `answer,suggested_queries` |
| GET | `/api/public/calendar/invite.ics` | Download a discovery-call `.ics` invite (`?summary=...`) |

## Website webhook (server-to-server)

| Method | Path | Request | Success response | Auth |
| --- | --- | --- | --- | --- |
| POST | `/api/sync-url` | JSON `url` (must be on `WEBSITE_URL`) | `status,url,added,updated,removed,errors,index_version,reloaded` | `X-Sync-Secret: <WEBSITE_WEBHOOK_SECRET>` or `X-Signature: sha256=<hex HMAC-SHA256 of raw body>` |

Returns `404` while `WEBSITE_WEBHOOK_SECRET` or `WEBSITE_URL` is unset, `401` for a wrong secret, `400` for a URL on another site, `409` while a full crawl holds the lock, and `429` above `RATE_LIMIT_SYNC_URL`.

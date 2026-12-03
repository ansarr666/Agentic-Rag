import os
import sys
import json
import time
import uuid
import logging
import re
from pathlib import Path
from typing import Any
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import hmac
from threading import Lock
from threading import Thread
from flask import Flask, request, jsonify, g, has_request_context, Response, stream_with_context
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

# Setup project root and ensure UTF-8 encoding on Windows
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8')

PROJECT_ROOT = Path(__file__).parent.resolve()
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import load_config
from pipeline import RAGPipeline, is_pure_english
from pipeline.drive_sync import sync_and_reindex, sync_single_url, read_index_version
from pipeline.telemetry import set_trace_id, get_telemetry_summary
import db

# ── Logging (one JSON object per line on stdout) ─────────
class JsonFormatter(logging.Formatter):
    """Adds request_id/endpoint inside a request, plus any method/status/latency_ms passed via extra."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if has_request_context():
            entry["request_id"] = g.get("request_id")
            entry["endpoint"] = request.path
        for key in ("method", "status", "latency_ms"):
            if hasattr(record, key):
                entry[key] = getattr(record, key)
        if record.exc_info:
            entry["traceback"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)

_log_handler = logging.StreamHandler(sys.stdout)
_log_handler.setFormatter(JsonFormatter())
# force=True: modules imported above may already have configured the root logger
logging.basicConfig(level=logging.INFO, handlers=[_log_handler], force=True)
logger = logging.getLogger(__name__)

# ── Flask App ────────────────────────────────────────────
app = Flask(__name__, static_folder=None)
START_TIME = time.monotonic()

# ── Load RAG Pipeline (once at startup) ──────────────────
config = load_config()
db.configure_from_env()
rag = RAGPipeline(config, project_root=PROJECT_ROOT)
logger.info("Agentic RAG Pipeline initialized and ready for queries.")

try:
    db.init_db()
    logger.info("%s persistence initialized.", "PostgreSQL" if db.USE_POSTGRES else "SQLite")
except Exception as e:
    logger.warning("Could not initialize database: %s", e)

# ── Knowledge sync: Drive folder, website crawl and data/public, reloaded without restart ──
# Every worker checks index_version.txt every 15 s and reloads when it changes.
# Lock files make sure only one process at a time downloads, crawls or rebuilds.
_index_state = {"version": read_index_version(PROJECT_ROOT, config), "last_sync": None, "last_site_sync": None}
_reload_lock = Lock()


def _drive_configured() -> bool:
    return bool(os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip() and os.getenv("DRIVE_FOLDER_ID", "").strip())


def _website_configured() -> bool:
    return bool(os.getenv("WEBSITE_URL", "").strip())


def _maybe_reload() -> bool:
    """Swap in a newer index if one was published. Returns True when reloaded."""
    with _reload_lock:
        version = read_index_version(PROJECT_ROOT, config)
        if version and version != _index_state["version"] and rag.reload_indexes():
            _index_state["version"] = version
            return True
    return False


def _log_sync_errors(result: dict) -> None:
    for source in ("drive", "website"):
        errors = (result.get(source) or {}).get("errors") or []
        if errors:
            logger.warning("%s sync finished with errors: %s", source, errors[:5])


def _knowledge_sync_loop() -> None:
    """Drive + local files every DRIVE_SYNC_INTERVAL_MINUTES; reload checks every 15 s."""
    interval = max(1.0, float(os.getenv("DRIVE_SYNC_INTERVAL_MINUTES") or "15")) * 60.0
    next_sync = time.monotonic() + 30.0  # let the app finish starting first
    while True:
        try:
            if time.monotonic() >= next_sync:
                next_sync = time.monotonic() + interval
                result = sync_and_reindex(config, PROJECT_ROOT, embedder=rag.embedder)
                if result.get("status") != "busy":
                    _index_state["last_sync"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                _log_sync_errors(result)
            _maybe_reload()
        except Exception:
            logger.exception("Knowledge sync loop failed; will retry.")
        time.sleep(15)


def _website_sync_loop() -> None:
    """Full website crawl every WEBSITE_SYNC_INTERVAL_HOURS (own thread: a crawl can take minutes)."""
    interval = max(0.25, float(os.getenv("WEBSITE_SYNC_INTERVAL_HOURS") or "6")) * 3600.0
    time.sleep(90)  # first crawl shortly after start-up
    while True:
        try:
            result = sync_and_reindex(config, PROJECT_ROOT, embedder=rag.embedder, website=True)
            if (result.get("website") or {}).get("status") != "busy":
                _index_state["last_site_sync"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            _log_sync_errors(result)
            _maybe_reload()
        except Exception:
            logger.exception("Website sync failed; will retry next interval.")
        time.sleep(interval)


if (os.getenv("KNOWLEDGE_SYNC_ENABLED", "true").lower() not in ("false", "0", "no")
        and "pytest" not in sys.modules):
    Thread(target=_knowledge_sync_loop, name="knowledge-sync", daemon=True).start()
    if _website_configured():
        Thread(target=_website_sync_loop, name="website-sync", daemon=True).start()

# ── Production hardening (env is read after load_config(), which loads .env) ──
SENTRY_DSN = os.getenv("SENTRY_DSN", "").strip()
if SENTRY_DSN:
    import sentry_sdk
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        environment=os.getenv("FLASK_ENV", "production"),
        release=os.getenv("APP_VERSION", "1.0.0"),
        traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE") or "0"),
        send_default_pii=False,
    )
    logger.info("Sentry error reporting enabled.")

# Behind a load balancer, trust X-Forwarded-For from this many proxies so limits see real client IPs
TRUSTED_PROXY_COUNT = int(os.getenv("TRUSTED_PROXY_COUNT") or "0")
if TRUSTED_PROXY_COUNT:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUSTED_PROXY_COUNT, x_proto=TRUSTED_PROXY_COUNT)

# CORS: allow origins across all /api/* routes
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
if ALLOWED_ORIGINS:
    CORS(app, resources={r"/api/*": {"origins": ALLOWED_ORIGINS}}, supports_credentials=True)
else:
    CORS(app, resources={r"/api/*": {"origins": "*"}})


@app.before_request
def _start_request():
    g.request_id = (request.headers.get("X-Request-ID") or uuid.uuid4().hex)[:64]
    g.trace_id = set_trace_id(request.headers.get("X-Trace-ID") or g.request_id)
    g.start_time = time.perf_counter()


@app.after_request
def _log_request(response):
    response.headers["X-Request-ID"] = g.get("request_id", "")
    response.headers["X-Trace-ID"] = g.get("trace_id", "")
    # With ALLOWED_ORIGINS set, flask-cors alone decides; never overwrite it with "*".
    # Without it (today's server), keep the open policy: the API uses no cookies or logins.
    if not ALLOWED_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-API-Key, X-Request-ID"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    if request.path.startswith("/api/") and request.path != "/api/health":
        latency_ms = round((time.perf_counter() - g.get("start_time", time.perf_counter())) * 1000, 2)
        logger.info("request", extra={"method": request.method, "status": response.status_code, "latency_ms": latency_ms})
    return response


# Rate limits apply to /api/* only (pages, assets and the health check are never limited).
# memory:// counts per gunicorn worker; set RATE_LIMIT_STORAGE_URI=redis://... to share counts.
limiter_enabled = os.getenv("RATE_LIMIT_ENABLED", "true").lower() not in ("false", "0", "no")
limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    default_limits=[os.getenv("RATE_LIMIT_DEFAULT", "100/hour")],
    default_limits_exempt_when=lambda: not request.path.startswith("/api/") or request.path == "/api/health",
    storage_uri=os.getenv("RATE_LIMIT_STORAGE_URI", "memory://"),
    headers_enabled=True,
    enabled=limiter_enabled,
)


@app.errorhandler(429)
def _rate_limited(e):
    return jsonify({"error": "Too many requests. Please slow down and try again shortly.",
                    "limit": str(e.description)}), 429


@app.errorhandler(Exception)
def _unhandled_error(e):
    if isinstance(e, HTTPException):
        return e
    logger.exception("Unhandled server error")
    return _server_error()


def _server_error():
    """Generic 500 body: details stay in the logs, the client gets a request_id to quote."""
    return jsonify({"error": "Internal server error.", "request_id": g.get("request_id")}), 500



# In-memory per-IP rate limiter for public endpoints (used when Redis is unconfigured)
_public_rate_limits = defaultdict(list)
_public_rate_lock = Lock()
_redis_client_lock = Lock()
_redis_client_state = {"url": None, "client": None}
_leads_lock = Lock()
_conversations_lock = Lock()


def _get_redis_client():
    """Return a cached Redis client when REDIS_URL or RATE_LIMIT_STORAGE_URI uses redis://, else None."""
    url = (os.getenv("REDIS_URL") or os.getenv("RATE_LIMIT_STORAGE_URI") or "").strip()
    if not url.startswith(("redis://", "rediss://")):
        return None
    with _redis_client_lock:
        if _redis_client_state["url"] == url and _redis_client_state["client"] is not None:
            return _redis_client_state["client"]
        try:
            import redis
            client = redis.from_url(url, decode_responses=True)
            _redis_client_state["url"] = url
            _redis_client_state["client"] = client
            return client
        except Exception as exc:
            logger.warning("Failed to initialize Redis client (%s); using in-memory fallback", exc)
            return None


def _atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON atomically via a sibling temp file so crashes never truncate data."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

from concurrent.futures import ThreadPoolExecutor
_db_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="db_sync_pool")

def _safe_task_runner(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except Exception as e:
        logger.error(f"Background task {getattr(fn, '__name__', str(fn))} failed: {e}", exc_info=True)

def _dispatch_db_task(fn, *args, **kwargs):
    """Run synchronously in testing, or dispatch non-blocking in background thread pool."""
    if app.testing:
        try:
            fn(*args, **kwargs)
        except Exception as e:
            logger.warning(f"Test DB task failed: {e}")
    else:
        _db_pool.submit(_safe_task_runner, fn, *args, **kwargs)

def public_rate_limited(limit: int = 10, window: int = 60) -> bool:
    if app.testing:
        return False
    ip = request.remote_addr or "unknown"
    redis_client = _get_redis_client()
    if redis_client is not None:
        try:
            key = f"rag:ratelimit:public:{ip}"
            count = int(redis_client.incr(key))
            if count == 1:
                redis_client.expire(key, int(window))
            return count > limit
        except Exception as exc:
            logger.warning("Redis rate-limit check failed (%s); falling back to memory", exc)
    now = time.time()
    with _public_rate_lock:
        if len(_public_rate_limits) > 1024:
            stale_ips = [
                k for k, ts in _public_rate_limits.items()
                if not ts or (now - ts[-1]) >= window
            ]
            for k in stale_ips:
                del _public_rate_limits[k]
        recent = [t for t in _public_rate_limits.get(ip, []) if now - t < window]
        if len(recent) >= limit:
            _public_rate_limits[ip] = recent
            return True
        recent.append(now)
        _public_rate_limits[ip] = recent
        return False

# Registered tool definitions in memory


# ── Public Prospect Endpoints ───────────────────────────

@app.route("/api/public/chat", methods=["POST"])
def public_chat():
    if public_rate_limited():
        return jsonify({"error": "Too many requests. Please try again later."}), 429

    data = request.get_json(silent=True) or {}
    question = (data.get("question") or "").strip()
    if not question:
        return jsonify({"error": "Question cannot be empty."}), 400

    try:
        resp = rag.query(question, user_role="employee", persona="prospect")
        return jsonify({
            "answer": resp.answer,
            "suggested_queries": resp.suggested_queries or []
        })
    except Exception as e:
        logger.error(f"Public chat failed: {e}", exc_info=True)
        return jsonify({"error": "Something went wrong. Please try again."}), 500


# ── Email Validation & Notification Services ─────────────────────

DISPOSABLE_EMAIL_DOMAINS = {
    "mailinator.com", "tempmail.com", "guerrillamail.com", "10minutemail.com",
    "sharklasers.com", "yopmail.com", "trashmail.com", "getairmail.com",
    "dispostable.com", "mytemp.email", "throwawaymail.com", "fakeinbox.com",
    "temp-mail.org", "mohmal.com", "generator.email", "emailondeck.com",
    "inboxkitten.com", "crazymailing.com", "tempail.com", "armyspy.com",
    "cuvox.de", "dayrep.com", "fleckens.hu", "gustr.com", "jourrapide.com",
    "rhyta.com", "superrito.com", "teleworm.us", "burnermail.io", "trashmail.net",
    "mail7.io", "nada.ltd", "dropmail.me", "tempmailaddress.com", "tempmail.plus",
    "fake-box.com", "temp-inbox.com", "10mail.org", "fakemailgenerator.com", "mohmal.in",
    "trashmail.org", "maildrop.cc", "disposablemail.com", "throwawayemailaddress.com",
    "discard.email", "spambog.com", "spam4.me", "trash-mail.at", "mytempmail.com",
    "getnada.com", "inboxbear.com", "mailnesia.com", "guerrillamailblock.com"
}

# Personal email domains that are explicitly allowed (fast-pathed without DNS check)
ALLOWED_PERSONAL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.fr", "ymail.com",
    "hotmail.com", "hotmail.co.uk", "outlook.com", "outlook.de", "live.com", "msn.com",
    "icloud.com", "me.com", "mac.com",
    "aol.com", "zoho.com", "zohomail.com",
    "proton.me", "protonmail.com", "pm.me",
    "mail.com", "gmx.com", "gmx.net", "gmx.de", "web.de", "fastmail.com", "t-online.de", "rediffmail.com"
}

# Common domain typos mapped to their intended domain
COMMON_DOMAIN_TYPOS = {
    "gmai.com": "gmail.com",
    "gmaill.com": "gmail.com",
    "gamil.com": "gmail.com",
    "gmial.com": "gmail.com",
    "gmal.com": "gmail.com",
    "yaho.com": "yahoo.com",
    "yahooo.com": "yahoo.com",
    "hotmial.com": "hotmail.com",
    "hotmai.com": "hotmail.com",
    "outloo.com": "outlook.com",
    "outlok.com": "outlook.com",
    "iclou.com": "icloud.com",
    "protn.me": "proton.me",
    "protomail.com": "protonmail.com",
}


def check_domain_mail_servers(domain: str) -> tuple[bool, str]:
    """Verify that domain has valid MX or A DNS records to receive mail."""
    if domain in ALLOWED_PERSONAL_DOMAINS:
        return True, ""
    try:
        import dns.resolver
        try:
            records = dns.resolver.resolve(domain, "MX", lifetime=3.0)
            if records and len(records) > 0:
                return True, ""
        except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
            try:
                dns.resolver.resolve(domain, "A", lifetime=2.0)
                return True, ""
            except Exception:
                return False, f"The domain '@{domain}' does not exist or has no active mail server."
        except (dns.resolver.LifetimeTimeout, dns.resolver.NoNameservers):
            pass
    except ImportError:
        try:
            import socket
            socket.gethostbyname(domain)
            return True, ""
        except (socket.gaierror, socket.herror, OSError, UnicodeError):
            return False, f"The domain '@{domain}' could not be reached. Please check for typos."
        except Exception:
            return False, f"The domain '@{domain}' could not be reached. Please check for typos."
    except Exception:
        pass
    return True, ""


def validate_work_email(email: str) -> tuple[bool, str]:
    """
    Validates email format, checks for typos, blocks disposable fake domains,
    and checks domain mail server existence.
    Returns (is_valid, error_message).
    """
    if not email or len(email) > 254:
        return False, "Please enter a valid email address."

    # 1. Syntax check
    if ".." in email or email.startswith(".") or email.endswith("."):
        return False, "Please provide a valid email address (e.g. name@company.com)."

    if not re.fullmatch(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", email):
        return False, "Please provide a valid email address (e.g. name@company.com)."

    parts = email.split("@")
    if len(parts) != 2:
        return False, "Please provide a valid email address."
    prefix = parts[0].lower()
    domain = parts[1].lower()

    # 2. Obvious typo check
    if domain in COMMON_DOMAIN_TYPOS:
        suggested = COMMON_DOMAIN_TYPOS[domain]
        return False, f"Did you mean @{suggested}? Please check your email for typos."

    # 3. Disposable / temporary email check
    if domain in DISPOSABLE_EMAIL_DOMAINS:
        return False, "Temporary/disposable email addresses are not accepted."

    # 4. Reject obvious dummy test inputs
    if prefix in {"test", "asdf", "fake", "none", "nobody", "dummy"} and domain in {"test.com", "example.com", "fake.com"}:
        return False, "Please provide a real email address."

    # 5. Domain mail server check
    return check_domain_mail_servers(domain)




@app.route("/api/public/lead", methods=["POST"])
def public_lead():
    if public_rate_limited(limit=10, window=60):
        return jsonify({"error": "Too many requests."}), 429

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Please provide valid contact details."}), 400

    def clean(field, limit=500):
        return str(data.get(field) or "").strip()[:limit]

    name = clean("name", 120)
    email = clean("email", 254).lower()
    phone = clean("phone", 40)
    country_code = clean("country_code", 5)
    company = clean("company", 200)

    if not name:
        return jsonify({"error": "Please provide your full name."}), 400
    is_valid, err_msg = validate_work_email(email)
    if not is_valid:
        return jsonify({"error": err_msg}), 400
    if "country_code" in data:
        if not re.fullmatch(r"\+[1-9]\d{0,3}", country_code) or not re.fullmatch(r"\d{10}", phone):
            return jsonify({"error": "Please select a country code and provide a 10-digit phone number."}), 400
        phone = f"{country_code}{phone}"
    elif phone and len(re.sub(r"\D", "", phone)) < 7:
        return jsonify({"error": "Please provide a valid phone number."}), 400

    existing_lead_id = clean("lead_id", 64)
    lead_id = existing_lead_id or uuid.uuid4().hex
    conversation_id = clean("conversation_id", 64) or uuid.uuid4().hex

    leads_path = PROJECT_ROOT / "data" / "leads.json"
    now = datetime.now(timezone.utc).isoformat()

    with _leads_lock:
        leads = []
        if leads_path.exists():
            try:
                loaded = json.loads(leads_path.read_text(encoding="utf-8"))
                leads = loaded if isinstance(loaded, list) else []
            except (OSError, json.JSONDecodeError):
                logger.warning("Could not read existing lead data; starting a new lead list.")

        # Update an existing lead (e.g., handoff request) rather than duplicating it
        if existing_lead_id:
            for lead in leads:
                if lead.get("lead_id") == existing_lead_id:
                    lead["name"] = name
                    lead["email"] = email
                    lead["phone"] = phone
                    lead["company"] = company or lead.get("company", "")
                    lead["project_requirement"] = clean("project_requirement", 3000) or lead.get("project_requirement", "")
                    lead["conversation_summary"] = clean("conversation_summary", 5000) or lead.get("conversation_summary", "")
                    lead["requested_action"] = clean("requested_action", 200) or lead.get("requested_action", "Talk to an NexusTech expert")
                    lead["intent_level"] = clean("intent_level", 40) or lead.get("intent_level", "medium")
                    lead["updated_at"] = now
                    _atomic_write_json(leads_path, leads)
                    # Sync updated lead to Supabase non-blocking
                    _dispatch_db_task(db.save_lead, lead)
                    # Dispatch instant alert on lead update to sales inbox
                    from email_service import send_sales_alert
                    _dispatch_db_task(send_sales_alert, lead, "lead_update")
                    return jsonify({
                        "success": True,
                        "lead_id": existing_lead_id,
                        "conversation_id": lead.get("conversation_id", conversation_id)
                    })

        lead_record = {
            "lead_id": lead_id,
            "conversation_id": conversation_id,
            "name": name,
            "email": email,
            "phone": phone,
            "company": company,
            "industry": clean("industry", 200),
            "project_requirement": clean("project_requirement", 3000),
            "desired_solution": clean("desired_solution", 500),
            "existing_technology": clean("existing_technology", 1000),
            "timeline": clean("timeline", 120),
            "budget": clean("budget", 120),
            "intent_level": clean("intent_level", 40) or "medium",
            "conversation_summary": clean("conversation_summary", 5000),
            "requested_action": clean("requested_action", 200) or "Talk to an NexusTech expert",
            "timestamp": now,
            "message": clean("project_requirement", 3000)
        }
        leads.append(lead_record)
        _atomic_write_json(leads_path, leads)

    # Save new lead to Supabase non-blocking
    _dispatch_db_task(db.save_lead, lead_record)

    # Dispatch instant alert to Rahul / Sales Inbox
    from email_service import send_sales_alert
    _dispatch_db_task(send_sales_alert, lead_record, "new_lead")

    return jsonify({"success": True, "lead_id": lead_id, "conversation_id": conversation_id})


INTENT_SIGNALS = [
    "i want to build", "i want to automate", "i want to create", "i want to develop",
    "i want a", "we want to", "we need", "can you develop", "can you build",
    "can you integrate", "can you help us build", "can you help me build",
    "how much would", "how much does", "how much will",
    "we are looking for", "we're looking for", "we are looking to", "we're looking to",
    "i'm looking to", "i am looking to", "looking to build", "looking to automate",
    "we need this for", "can someone from your team", "i want a quote",
    "i'd like a consultation", "i would like a consultation", "get a quote",
    "talk to", "speak with", "contact me", "book a", "schedule a", "hire",
    "build me", "proposal", "estimate", "starting a project", "our company needs",
    "we are a company", "call", "book", "schedule", "ook me", "book me", "call me",
    "phone", "meeting", "consult",
]

def detect_project_intent(question: str) -> str:
    """Lightweight high-intent signal detection for the public conversation."""
    q = question.lower()
    if any(sig in q for sig in INTENT_SIGNALS):
        return "high"
    return "normal"


def _persist_conversation(lead_id: str, conversation_id: str, name: str, question: str, answer: str) -> None:
    """Append a visitor/assistant exchange to the conversation store keyed by conversation_id."""
    if not conversation_id:
        return
    path = PROJECT_ROOT / "data" / "conversations.json"
    now = datetime.now(timezone.utc).isoformat()
    with _conversations_lock:
        store = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                store = loaded if isinstance(loaded, dict) else {}
            except (OSError, json.JSONDecodeError):
                logger.warning("Could not read existing conversation data; starting fresh.")
        entry = store.get(conversation_id, {"lead_id": lead_id, "name": name, "messages": []})
        entry["lead_id"] = lead_id or entry.get("lead_id", "")
        entry["name"] = name or entry.get("name", "")
        entry["messages"].append({"role": "user", "content": question, "timestamp": now})
        entry["messages"].append({"role": "assistant", "content": answer, "timestamp": now})
        store[conversation_id] = entry
        _atomic_write_json(path, store)

    def _sync_db():
        try:
            user_id = lead_id or f"anon_{conversation_id[:12]}"
            db.upsert_user(user_id=user_id, email=None, role="guest", provider="lead" if lead_id else "anonymous")
            title = f"Chat with {name}" if name else "Visitor Chat"
            db.ensure_conversation(conversation_id=conversation_id, user_id=user_id, title=title)
            db.add_message(conversation_id, role="user", content=question, metadata={"lead_id": lead_id, "name": name})
            db.add_message(conversation_id, role="assistant", content=answer, metadata={"lead_id": lead_id, "name": name})
        except Exception as db_err:
            logger.warning(f"Database write failed for conversation {conversation_id}: {db_err}")

    # Dual-write to the configured database non-blocking
    _dispatch_db_task(_sync_db)


def _parse_conversation_payload():
    """Validate and normalize request body for public conversation endpoints."""
    data = request.get_json(silent=True) or {}
    question = (data.get("question") or "").strip()
    if not question:
        return None, (jsonify({"error": "Please enter a message."}), 400)
    if len(question) > 2000:
        question = question[:2000]

    raw_history = data.get("history") or []
    history = []
    if isinstance(raw_history, list):
        for turn in raw_history:
            if isinstance(turn, dict) and turn.get("role") in ("user", "assistant"):
                history.append({
                    "role": turn.get("role"),
                    "content": (turn.get("content") or "")[:2000]
                })
    history = history[-12:]

    return {
        "question": question,
        "history": history,
        "lead_id": str(data.get("lead_id") or "").strip()[:64],
        "conversation_id": str(data.get("conversation_id") or "").strip()[:64],
        "name": str(data.get("name") or "").strip()[:120],
    }, None


@app.route("/api/public/conversation", methods=["POST"])
def public_conversation():
    if public_rate_limited(limit=30, window=60):
        return jsonify({"error": "Too many requests. Please try again in a moment."}), 429

    parsed, err_resp = _parse_conversation_payload()
    if err_resp is not None:
        return err_resp

    question = parsed["question"]
    history = parsed["history"]
    lead_id = parsed["lead_id"]
    conversation_id = parsed["conversation_id"]
    name = parsed["name"]

    try:
        result = rag.conversational_query(question, history=history, visitor_name=name or None)
    except Exception as e:
        logger.error(f"Conversational query failed: {e}", exc_info=True)
        return jsonify({"error": "Something went wrong. Please try again."}), 500

    answer = result.get("answer") or ""
    suggestions = [s for s in (result.get("suggested_questions") or []) if is_pure_english(s)][:4]
    intent = detect_project_intent(question)

    _persist_conversation(lead_id, conversation_id, name, question, answer)

    return jsonify({
        "answer": answer,
        "suggested_questions": suggestions,
        "intent": intent,
    })


@app.route("/api/public/conversation/stream", methods=["POST"])
def public_conversation_stream():
    """Server-Sent Events (SSE) streaming variant of /api/public/conversation."""
    if public_rate_limited(limit=30, window=60):
        return jsonify({"error": "Too many requests. Please try again in a moment."}), 429

    parsed, err_resp = _parse_conversation_payload()
    if err_resp is not None:
        return err_resp

    question = parsed["question"]
    history = parsed["history"]
    lead_id = parsed["lead_id"]
    conversation_id = parsed["conversation_id"]
    name = parsed["name"]
    intent = detect_project_intent(question)
    trace_id = g.get("trace_id", "")

    def _sse_frame(event_name: str, payload: dict) -> str:
        return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _generate():
        set_trace_id(trace_id)
        final_answer = ""
        try:
            for item in rag.conversational_query_stream(question, history=history, visitor_name=name or None):
                ev = item.get("event", "token")
                if ev == "done":
                    final_answer = item.get("answer") or ""
                    suggestions = [s for s in (item.get("suggested_questions") or []) if is_pure_english(s)][:4]
                    _persist_conversation(lead_id, conversation_id, name, question, final_answer)
                    yield _sse_frame("done", {
                        "answer": final_answer,
                        "suggested_questions": suggestions,
                        "intent": intent,
                        "latency_ms": item.get("latency_ms", 0.0),
                        "trace_id": trace_id,
                    })
                else:
                    yield _sse_frame(ev, item)
        except Exception as e:
            logger.error(f"Streaming conversational query failed: {e}", exc_info=True)
            yield _sse_frame("error", {"error": "Something went wrong. Please try again.", "trace_id": trace_id})

    return Response(
        stream_with_context(_generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Trace-ID": trace_id,
        },
    )


@app.route("/api/public/intent", methods=["POST"])
def public_intent():
    """Record a high-intent handoff request against an existing lead."""
    if public_rate_limited(limit=10, window=60):
        return jsonify({"error": "Too many requests."}), 429

    data = request.get_json(silent=True) or {}
    lead_id = str(data.get("lead_id") or "").strip()[:64]
    conversation_id = str(data.get("conversation_id") or "").strip()[:64]
    summary = str(data.get("summary") or "").strip()[:5000]
    action = str(data.get("requested_action") or "Talk to an NexusTech expert").strip()[:200]
    phone = str(data.get("phone") or "").strip()[:40]

    if not lead_id:
        return jsonify({"error": "Missing lead identifier."}), 400
    if phone and len(re.sub(r"\D", "", phone)) < 7:
        return jsonify({"error": "Please provide a valid phone number with at least 7 digits."}), 400

    from email_service import generate_calendar_links
    cal_links = generate_calendar_links(
        title="NexusTech Discovery Call",
        summary=summary,
    )

    leads_path = PROJECT_ROOT / "data" / "leads.json"
    target_lead = None
    with _leads_lock:
        leads = []
        if leads_path.exists():
            try:
                loaded = json.loads(leads_path.read_text(encoding="utf-8"))
                leads = loaded if isinstance(loaded, list) else []
            except (OSError, json.JSONDecodeError):
                leads = []
        updated = False
        for lead in leads:
            if lead.get("lead_id") == lead_id:
                lead["intent_level"] = "high"
                lead["requested_action"] = action
                if phone:
                    lead["phone"] = phone
                if summary:
                    lead["conversation_summary"] = summary
                if conversation_id:
                    lead["conversation_id"] = conversation_id
                lead["updated_at"] = datetime.now(timezone.utc).isoformat()
                target_lead = lead
                updated = True
                break

        if not updated:
            # Fallback: create lead entry if lead_id was not yet in local leads store
            new_lead = {
                "lead_id": lead_id,
                "conversation_id": conversation_id,
                "name": "Website Visitor",
                "email": "",
                "phone": phone,
                "company": "",
                "intent_level": "high",
                "requested_action": action,
                "conversation_summary": summary,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            leads.append(new_lead)
            target_lead = new_lead
            updated = True

        _atomic_write_json(leads_path, leads)

    # Update lead booking record in Supabase non-blocking and alert sales team
    if target_lead:
        _dispatch_db_task(
            db.update_lead_booking,
            lead_id=lead_id,
            phone=phone,
            summary=summary,
            requested_action=action,
        )
        # Dispatch instant discovery call notification to sales inbox
        from email_service import send_sales_alert, send_confirmation
        _dispatch_db_task(send_sales_alert, target_lead, "discovery_call")
        target_email = target_lead.get("email")
        if target_email:
            _dispatch_db_task(
                send_confirmation,
                to=target_email,
                name=target_lead.get("name") or "",
                phone=phone or target_lead.get("phone", ""),
                summary=summary or target_lead.get("conversation_summary", ""),
                calendar_links=cal_links,
            )

    return jsonify({
        "success": True,
        "message": "Discovery call request confirmed. Our team will reach out shortly.",
        "calendar_links": cal_links,
    })


@app.route("/api/public/calendar/invite.ics", methods=["GET"])
def public_calendar_invite():
    """Download standard .ics iCalendar file for discovery calls."""
    from email_service import generate_ics
    summary = request.args.get("summary", "")[:500]
    ics_content = generate_ics(summary=summary)
    from flask import Response
    return Response(
        ics_content,
        mimetype="text/calendar",
        headers={"Content-Disposition": "attachment; filename=discovery_call.ics"},
    )


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "version": os.getenv("APP_VERSION", "1.0.0"),
        "uptime_s": int(time.monotonic() - START_TIME),
        "provider": config.get("models", {}).get("llm", {}).get("provider", "unknown"),
        "knowledge_chunks": len(rag.vector_store.chunks),
        "index_version": _index_state["version"] or None,
        "last_sync": _index_state["last_sync"],
        "last_website_sync": _index_state["last_site_sync"],
        "drive_sync_configured": _drive_configured(),
        "website_sync_configured": _website_configured(),
        "telemetry": get_telemetry_summary(),
    })


# ── Website webhook: re-index one page right after the CMS publishes it ──

def _webhook_authorized(secret: str) -> bool:
    """Accept either `X-Sync-Secret: <secret>` or `X-Signature: sha256=<hmac of raw body>`."""
    header_secret = request.headers.get("X-Sync-Secret", "")
    if header_secret and hmac.compare_digest(header_secret.encode(), secret.encode()):
        return True
    signature = request.headers.get("X-Signature", "")
    if signature.startswith("sha256="):
        expected = hmac.new(secret.encode(), request.get_data(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature[7:].strip().lower(), expected)
    return False


@app.route("/api/sync-url", methods=["POST"])
@limiter.limit(lambda: os.getenv("RATE_LIMIT_SYNC_URL", "30/minute"))
def sync_url():
    secret = os.getenv("WEBSITE_WEBHOOK_SECRET", "").strip()
    if not secret or not _website_configured():
        return jsonify({"error": "Not found."}), 404  # feature off: behave as if the route did not exist
    if not _webhook_authorized(secret):
        return jsonify({"error": "Unauthorized."}), 401

    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip()[:2000]
    from pipeline.website_sync import is_same_site
    if not url or not is_same_site(url, os.getenv("WEBSITE_URL", "")):
        return jsonify({"error": "Provide a 'url' on the configured website."}), 400

    try:
        result = sync_single_url(config, PROJECT_ROOT, url, embedder=rag.embedder)
    except Exception:
        logger.exception("Single-page sync failed")
        return _server_error()
    if result.get("status") == "busy":
        return jsonify(result), 409
    reloaded = _maybe_reload()
    page = result.get("page") or {}
    return jsonify({
        "status": result.get("status"),
        "url": url,
        "added": page.get("added", []),
        "updated": page.get("updated", []),
        "removed": page.get("removed", []),
        "errors": page.get("errors", []),
        "index_version": _index_state["version"],
        "reloaded": reloaded,
    })


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    debug_mode = os.getenv("FLASK_DEBUG", "false").lower() in ("true", "1", "yes")
    print(f"\n{'='*60}")
    print(f"  Agentic RAG Server is ready!")
    print(f"  Health Check:      http://localhost:{port}/api/health")
    print(f"{'='*60}\n", flush=True)
    # use_reloader=False prevents double-loading heavy neural models & Windows stat-scanning freezes
    app.run(host="0.0.0.0", port=port, debug=debug_mode, use_reloader=False)

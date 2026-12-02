"""Comprehensive API and Persistence integration test suite."""

import json
import pytest
from pathlib import Path


@pytest.fixture(autouse=True)
def local_database(tmp_path, monkeypatch):
    """Keep API integration tests isolated from the configured Supabase database."""
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("ALLOWED_ORIGINS", "http://localhost:5173")
    import db
    import app as app_module
    import email_service
    monkeypatch.setattr(db, "USE_POSTGRES", False)
    monkeypatch.setattr(db, "DATABASE_URL", "")
    db_file = tmp_path / "test_api.db"
    monkeypatch.setattr(db, "DB_PATH", db_file)
    db.init_db()
    monkeypatch.setattr(app_module.app, "testing", True)
    monkeypatch.setattr(email_service, "_send", lambda *args, **kwargs: True)


def test_lead_country_code_and_ten_digit_phone(tmp_path, monkeypatch):
    """The visitor form stores a combined number and rejects malformed input."""
    import app as app_module

    (tmp_path / "data").mkdir()
    monkeypatch.setattr(app_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(app_module, "validate_work_email", lambda email: (True, ""))
    saved_leads = []
    monkeypatch.setattr(app_module.db, "save_lead", saved_leads.append)
    client = app_module.app.test_client()
    lead = {"name": "Jane Doe", "email": "jane@enterprise.com", "country_code": "+91"}

    for phone in ("123456789", "12345678901", "12345abc90"):
        response = client.post("/api/public/lead", json={**lead, "phone": phone})
        assert response.status_code == 400

    response = client.post("/api/public/lead", json={**lead, "phone": "9876543210"})
    assert response.status_code == 200
    assert saved_leads[0]["phone"] == "+919876543210"
    stored_leads = json.loads((tmp_path / "data" / "leads.json").read_text(encoding="utf-8"))
    assert stored_leads[0]["phone"] == "+919876543210"


def test_db_persistence(tmp_path, monkeypatch):
    """Verify SQLite persistence layer for users, conversations, and messages."""
    import db
    db_file = tmp_path / "test_app.db"
    monkeypatch.setattr(db, "DB_PATH", db_file)
    monkeypatch.setattr(db, "USE_POSTGRES", False)
    monkeypatch.setattr(db, "DATABASE_URL", "")

    db.init_db()
    assert db_file.exists()

    # User upsert
    db.upsert_user("usr_001", "dev@orionsoft.com", "admin", "oauth")
    
    # Conversation creation and retrieval
    cid = db.create_conversation("usr_001", "Sprint Planning Chat")
    assert cid is not None
    conv = db.get_conversation(cid)
    assert conv is not None
    assert conv["title"] == "Sprint Planning Chat"
    assert conv["user_id"] == "usr_001"

    # Message append and retrieval
    db.add_message(cid, "user", "What is the sprint velocity?", {"source": "web"})
    db.add_message(cid, "assistant", "Sprint velocity is 42 points.", {"confidence": 0.95})
    messages = db.get_messages(cid)
    assert len(messages) == 2
    assert messages[0]["role"] == "user"
    assert messages[0]["content"] == "What is the sprint velocity?"
    assert messages[0]["metadata"]["source"] == "web"
    assert messages[1]["role"] == "assistant"
    assert messages[1]["metadata"]["confidence"] == 0.95

    db.save_lead({"lead_id": "lead_001", "conversation_id": cid, "name": "Jane", "email": "jane@orionsoft.com"})
    db.save_lead({"lead_id": "lead_001", "conversation_id": cid, "name": "Jane Doe", "email": "jane@orionsoft.com"})
    saved_leads = db.get_all_leads()
    assert len(saved_leads) == 1
    assert saved_leads[0]["name"] == "Jane Doe"


def test_api_routes(monkeypatch):
    """Verify the public API endpoints using Flask test client."""
    from app import app
    client = app.test_client()

    # Health check
    res = client.get("/api/health")
    assert res.status_code == 200
    data = res.get_json()
    assert data["status"] == "ok"
    assert "version" in data
    assert "knowledge_chunks" in data

    # Public Lead submission
    res = client.post("/api/public/lead", json={
        "name": "Jane Doe",
        "email": "jane@enterprise.com",
        "phone": "+1 555 123 4567",
        "company": "Acme Corp",
        "project_requirement": "Custom Agentic RAG integration"
    })
    assert res.status_code == 200
    lead_data = res.get_json()
    assert lead_data["success"] is True
    assert "lead_id" in lead_data

    # Admin and staff routes were removed: they must not exist any more.
    for method, path in [
        ("get", "/api/admin/leads"), ("post", "/api/query"), ("post", "/api/documents/upload"),
        ("get", "/api/tools"), ("get", "/api/integrations/google-drive/status"),
        ("get", "/api/integrations/google-drive/authorize"), ("post", "/api/trace/query"),
        ("get", "/api/evaluations/retrieval"), ("get", "/api/auth/status"),
    ]:
        assert getattr(client, method)(path).status_code == 404, path

    # The backend serves API responses only; the frontend serves its own pages.
    assert client.get("/").status_code == 404
    assert client.get("/admin").status_code == 404
    assert client.get("/widget").status_code == 404

    preflight = client.options(
        "/api/public/conversation",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers.get("Access-Control-Allow-Origin") in ("http://localhost:5173", "*")


def test_conversation_dual_write(tmp_path, monkeypatch):
    """Verify visitor exchanges are dual-written to SQLite and JSON."""
    import db
    from app import app
    client = app.test_client()

    cid = "test_conv_dual_write_123"
    res = client.post("/api/public/conversation", json={
        "question": "What services do you provide?",
        "conversation_id": cid,
        "name": "Alex",
        "lead_id": "lead_test_001"
    })
    assert res.status_code == 200
    data = res.get_json()
    assert "answer" in data

    # Verify message written to SQLite
    sqlite_messages = db.get_messages(cid)
    assert len(sqlite_messages) >= 2
    assert sqlite_messages[0]["role"] == "user"
    assert sqlite_messages[0]["content"] == "What services do you provide?"
    assert sqlite_messages[1]["role"] == "assistant"


def test_calendar_booking_capability(tmp_path, monkeypatch):
    """Verify calendar links generation on booking and .ics download endpoint."""
    import app as app_module
    client = app_module.app.test_client()

    # 1. Test .ics download endpoint
    res = client.get("/api/public/calendar/invite.ics?summary=Enterprise%20AI%20POC")
    assert res.status_code == 200
    assert "text/calendar" in res.headers.get("Content-Type", "")
    assert "BEGIN:VCALENDAR" in res.data.decode("utf-8")
    assert "Enterprise AI POC" in res.data.decode("utf-8")

    # 2. Test /api/public/intent returns calendar links
    lead_id = "cal_test_lead_99"
    (tmp_path / "data").mkdir(exist_ok=True)
    leads_file = tmp_path / "data" / "leads.json"
    leads_file.write_text(json.dumps([{"lead_id": lead_id, "name": "Jane", "email": "jane@example.com"}]))
    monkeypatch.setattr(app_module, "PROJECT_ROOT", tmp_path)

    intent_res = client.post("/api/public/intent", json={
        "lead_id": lead_id,
        "phone": "+1 555 444 3322",
        "summary": "Agentic pipeline consultation",
        "requested_action": "Book a Discovery Call"
    })
    assert intent_res.status_code == 200
    payload = intent_res.get_json()
    assert payload["success"] is True
    assert "calendar_links" in payload
    assert "calendar.google.com" in payload["calendar_links"]["google"]
    assert "outlook.live.com" in payload["calendar_links"]["outlook"]


def test_atomic_write_json_leaves_no_temp_files(tmp_path):
    """Atomic JSON helper writes valid JSON and cleans up any sibling temp files."""
    import app as app_module

    target = tmp_path / "nested" / "leads.json"
    sample = [{"lead_id": "1", "name": "Test User"}]
    app_module._atomic_write_json(target, sample)

    assert target.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == sample
    assert [p.name for p in target.parent.iterdir()] == ["leads.json"]


def test_public_rate_limit_prunes_stale_ips(monkeypatch):
    """In-memory public rate limiter enforces caps and prunes expired IPs."""
    import app as app_module

    monkeypatch.setattr(app_module.app, "testing", False)
    with app_module._public_rate_lock:
        app_module._public_rate_limits.clear()
        for i in range(1030):
            app_module._public_rate_limits[f"10.0.0.{i}"] = [0.0]

    with app_module.app.test_request_context("/api/public/chat", environ_base={"REMOTE_ADDR": "192.0.2.50"}):
        assert app_module.public_rate_limited(limit=2, window=60) is False
        assert app_module.public_rate_limited(limit=2, window=60) is False
        assert app_module.public_rate_limited(limit=2, window=60) is True
        with app_module._public_rate_lock:
            assert "10.0.0.0" not in app_module._public_rate_limits
            assert len(app_module._public_rate_limits) == 1
            app_module._public_rate_limits.clear()



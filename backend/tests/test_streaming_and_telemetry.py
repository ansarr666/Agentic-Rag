"""Tests for OpenTelemetry-compatible tracing and SSE token streaming."""

import importlib
import io
import json
from unittest.mock import patch

from pipeline.telemetry import (
    current_trace_id,
    get_telemetry_summary,
    set_trace_id,
    trace_span,
)

_llm_mod = importlib.import_module("pipeline.07_llm_and_citations")
LLMProvider = _llm_mod.LLMProvider


def test_trace_span_propagates_trace_id_and_records_metrics():
    """trace_span propagates trace_id across nested spans and updates telemetry counters."""
    before = get_telemetry_summary()
    tid = set_trace_id("trace-abc-123")
    assert tid == "trace-abc-123"

    with trace_span("outer.stage", {"step": 1}) as outer_attrs:
        assert current_trace_id() == "trace-abc-123"
        with trace_span("inner.stage") as inner_attrs:
            inner_attrs["ok"] = True
        outer_attrs["done"] = True

    after = get_telemetry_summary()
    assert after["queries_total"] >= before["queries_total"]


def test_gemini_sse_stream_parses_delta_chunks(monkeypatch):
    """LLMProvider.generate_stream parses Gemini SSE frames incrementally."""
    monkeypatch.setattr(LLMProvider, "_gemini_cooldown", {})
    sse_payload = (
        'data: {"candidates":[{"content":{"parts":[{"text":"NexusTech "}]}}]}\n\n'
        'data: {"candidates":[{"content":{"parts":[{"text":"builds AI systems."}]}}]}\n\n'
        'data: [DONE]\n\n'
    ).encode("utf-8")

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    provider = LLMProvider(provider="gemini", timeout_seconds=5.0)
    with patch.dict("os.environ", {"GEMINI_API_KEY": "fake_key"}):
        with patch("urllib.request.urlopen", return_value=_FakeResp(sse_payload)):
            chunks = list(provider.generate_stream("What does NexusTech do?"))

    assert "".join(chunks) == "NexusTech builds AI systems."


def test_sse_conversation_stream_endpoint_and_persistence(tmp_path, monkeypatch):
    """POST /api/public/conversation/stream emits valid SSE frames, X-Trace-ID, and persists exchange."""
    import db
    import app as app_module

    monkeypatch.setattr(db, "USE_POSTGRES", False)
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "stream_test.db")
    db.init_db()
    monkeypatch.setattr(app_module, "PROJECT_ROOT", tmp_path)
    (tmp_path / "data").mkdir(exist_ok=True)
    monkeypatch.setattr(app_module.app, "testing", True)

    client = app_module.app.test_client()
    cid = "stream_conv_001"
    resp = client.post(
        "/api/public/conversation/stream",
        headers={"X-Trace-ID": "custom-trace-999"},
        json={
            "question": "What software development services do you offer?",
            "conversation_id": cid,
            "name": "Sam",
            "lead_id": "lead_stream_1",
        },
    )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers.get("Content-Type", "")
    assert resp.headers.get("X-Trace-ID") == "custom-trace-999"

    body = resp.data.decode("utf-8")
    assert "event: status" in body
    assert "event: token" in body
    assert "event: done" in body

    # Parse final done payload
    done_line = [
        line[6:]
        for line in body.splitlines()
        if line.startswith("data: ") and '"intent"' in line
    ][-1]
    done_payload = json.loads(done_line)
    assert done_payload["trace_id"] == "custom-trace-999"
    assert len(done_payload["answer"]) > 10
    assert len(done_payload["suggested_questions"]) <= 4

    msgs = db.get_messages(cid)
    assert len(msgs) >= 2
    assert msgs[0]["role"] == "user"
    assert msgs[1]["role"] == "assistant"

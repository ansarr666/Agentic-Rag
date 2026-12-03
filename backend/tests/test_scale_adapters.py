"""Unit tests for Phase 2 scale adapters (PgVectorStore, Redis SemanticCache, Redis rate limit).

All external services (PostgreSQL/pgvector and Redis) are mocked so tests run
zero-config without network or database daemons.
"""

import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from pipeline import PgVectorStore, VectorStore, create_vector_store
from pipeline.semantic_cache import SemanticCache


class _FakeCursor:
    def __init__(self, state: dict):
        self.state = state
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql: str, params=None):
        self.state["executed"].append((sql.strip(), params))
        norm = " ".join(sql.split()).lower()
        if "select chunk_id, doc_id, content, metadata, embedder_id" in norm:
            self._rows = list(self.state.get("load_chunk_rows", []))
        elif "select doc_id, content from" in norm:
            self._rows = list(self.state.get("load_doc_rows", []))
        elif "select chunk_id, doc_id, content, metadata," in norm:
            self._rows = list(self.state.get("search_rows", []))
        elif "select chunk_index, content, metadata" in norm:
            self._rows = list(self.state.get("window_rows", []))
        else:
            self._rows = []

    def fetchall(self):
        return list(self._rows)


class _FakePgConnection:
    def __init__(self, state: dict):
        self.state = state

    def cursor(self):
        return _FakeCursor(self.state)

    def commit(self):
        self.state["commits"] += 1

    def rollback(self):
        self.state["rollbacks"] += 1

    def close(self):
        self.state["closes"] += 1


class _FakeRedis:
    """Thread-unsafe minimal Redis fake supporting strings, sets, TTL, and INCR."""

    def __init__(self):
        self.kv = {}
        self.sets = {}
        self.ttls = {}

    def setex(self, key: str, ttl: int, value: str):
        self.kv[key] = value
        self.ttls[key] = ttl
        return True

    def get(self, key: str):
        return self.kv.get(key)

    def sadd(self, key: str, member: str):
        self.sets.setdefault(key, set()).add(member)
        return 1

    def smembers(self, key: str):
        return set(self.sets.get(key, set()))

    def srem(self, key: str, member: str):
        if key in self.sets:
            self.sets[key].discard(member)
        return 1

    def delete(self, *keys: str):
        removed = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                removed += 1
            if k in self.sets:
                del self.sets[k]
                removed += 1
        return removed

    def incr(self, key: str) -> int:
        val = int(self.kv.get(key, 0)) + 1
        self.kv[key] = str(val)
        return val

    def expire(self, key: str, ttl: int):
        self.ttls[key] = ttl
        return True


def test_create_vector_store_factory_switching(tmp_path, monkeypatch):
    monkeypatch.delenv("VECTOR_STORE_BACKEND", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    # Default -> local NumPy VectorStore
    local_store = create_vector_store({"retrieval": {}}, storage_dir=tmp_path)
    assert isinstance(local_store, VectorStore)

    # pgvector configured without DATABASE_URL -> graceful fallback to local VectorStore
    fallback_store = create_vector_store(
        {"retrieval": {"vector_backend": "pgvector"}},
        storage_dir=tmp_path,
    )
    assert isinstance(fallback_store, VectorStore)

    # pgvector + DATABASE_URL -> PgVectorStore
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/rag")
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "pgvector")
    pg_store = create_vector_store(
        {"models": {"embedding": {"dimension": 384}}},
        storage_dir=tmp_path,
    )
    assert isinstance(pg_store, PgVectorStore)
    assert pg_store.is_remote is True
    assert pg_store.dimension == 384


def test_pgvector_build_sql_prefilter_window_and_embedder_check(tmp_path):
    state = {
        "executed": [],
        "commits": 0,
        "rollbacks": 0,
        "closes": 0,
        "search_rows": [
            ("c1", "doc1", "Public pricing FAQ", {"audience": ["prospect"], "chunk_index": 1}, 0.91),
        ],
        "window_rows": [
            (0, "Overview of plans.", {"audience": ["prospect"]}),
            (1, "plans. Starter starts at $49/mo.", {"audience": ["prospect"]}),
        ],
    }
    fake_psycopg2 = types.SimpleNamespace(connect=lambda _url: _FakePgConnection(state))

    with patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
        store = PgVectorStore(
            database_url="postgresql://user:pass@localhost:5432/rag",
            dimension=4,
            storage_dir=tmp_path,
        )
        chunk = SimpleNamespace(
            chunk_id="c1",
            doc_id="doc1",
            chunk_index=1,
            text="Public pricing FAQ",
            metadata={"chunk_index": 1, "audience": ["prospect"], "access_roles": ["all"]},
        )
        store.build([chunk], [[1.0, 0.0, 0.0, 0.0]], parent_docs={"doc1": "Full doc"}, embedder_id="st:minilm")
        assert store.embedder_id == "st:minilm"
        assert any("INSERT INTO rag_chunks" in sql for sql, _ in state["executed"])
        assert any("INSERT INTO rag_documents" in sql for sql, _ in state["executed"])

        # Structured RBAC filter becomes native SQL WHERE predicate
        prospect_filter = lambda meta: "prospect" in (meta or {}).get("audience", [])
        prospect_filter._filter_spec = {"persona": "prospect", "user_role": "guest", "user_groups": []}
        results = store.search([1.0, 0.0, 0.0, 0.0], top_k=3, filter_fn=prospect_filter)
        assert len(results) == 1
        assert results[0].chunk_id == "c1"
        search_sql, search_params = [
            (s, p) for s, p in state["executed"] if "order by embedding <=> %s::vector" in s.lower()
        ][-1]
        assert "%s = ANY(audience)" in search_sql
        assert "prospect" in search_params

        # Employee role filter uses access_roles SQL predicate
        emp_filter = lambda _meta: True
        emp_filter._filter_spec = {"persona": "employee", "user_role": "analyst", "user_groups": ["finance"]}
        emp_sql, emp_params = PgVectorStore._build_sql_filter(emp_filter)
        assert "ANY(access_roles)" in emp_sql
        assert emp_params == ["analyst", ["finance"]]

        # Context window query merges overlap seamlessly
        window_text = store.get_context_window("doc1", chunk_index=1, window=1, filter_fn=prospect_filter)
        assert window_text is not None
        assert "Overview of plans." in window_text
        assert "Starter starts at $49/mo." in window_text

        # Embedder mismatch disables search
        assert store.check_embedder("st:minilm") is True
        assert store.check_embedder("openai:text-embedding-3-small") is False
        assert store.enabled is False
        assert store.search([1.0, 0.0, 0.0, 0.0]) == []


def test_semantic_cache_redis_shared_and_pii_isolation():
    shared_redis = _FakeRedis()
    fake_redis_mod = types.SimpleNamespace(from_url=lambda _url, decode_responses=True: shared_redis)

    with patch.dict(sys.modules, {"redis": fake_redis_mod}):
        cache_a = SemanticCache(similarity_threshold=0.90, ttl_seconds=600, redis_url="redis://localhost:6379/0")
        cache_b = SemanticCache(similarity_threshold=0.90, ttl_seconds=600, redis_url="redis://localhost:6379/0")

        emb = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)

        # PII query must be rejected and never persisted in Redis
        assert cache_a.store("My email is alice@example.com", emb, "Private", []) is False
        assert len(shared_redis.kv) == 0

        # Non-PII query stored by worker A is immediately readable by worker B
        assert cache_a.store("What SLA does NexusTech offer?", emb, "99.9% uptime SLA.", ["What about support?"]) is True
        hit = cache_b.lookup("Tell me about NexusTech SLA", emb)
        assert hit is not None
        answer, suggestions, sim = hit
        assert answer == "99.9% uptime SLA."
        assert suggestions == ["What about support?"]
        assert sim > 0.99

        stats = cache_b.get_stats()
        assert stats["backend"] == "redis"
        assert stats["entries_count"] == 1

        cache_b.clear()
        assert len(shared_redis.kv) == 0
        assert cache_a.lookup("What SLA does NexusTech offer?", emb) is None


def test_semantic_cache_redis_fallback_on_error():
    broken_redis = MagicMock()
    broken_redis.setex.side_effect = ConnectionError("Redis unavailable")
    broken_redis.smembers.side_effect = ConnectionError("Redis unavailable")
    fake_redis_mod = types.SimpleNamespace(from_url=lambda _url, decode_responses=True: broken_redis)

    with patch.dict(sys.modules, {"redis": fake_redis_mod}):
        cache = SemanticCache(similarity_threshold=0.90, redis_url="redis://localhost:6379/0")
        emb = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        assert cache.store("What are support hours?", emb, "24/7 support.", []) is True
        hit = cache.lookup("Support hours?", emb)
        assert hit is not None
        assert hit[0] == "24/7 support."


def test_app_public_rate_limited_redis_and_fallback(monkeypatch):
    import app as app_module

    fake_redis = _FakeRedis()
    fake_redis_mod = types.SimpleNamespace(from_url=lambda _url, decode_responses=True: fake_redis)

    prev_testing = app_module.app.testing
    prev_state = dict(app_module._redis_client_state)
    try:
        app_module.app.testing = False
        app_module._redis_client_state.update({"url": None, "client": None})
        app_module._public_rate_limits.clear()
        monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")

        with patch.dict(sys.modules, {"redis": fake_redis_mod}):
            with app_module.app.test_request_context("/api/public/chat", environ_base={"REMOTE_ADDR": "203.0.113.9"}):
                assert app_module.public_rate_limited(limit=2, window=60) is False
                assert app_module.public_rate_limited(limit=2, window=60) is False
                assert app_module.public_rate_limited(limit=2, window=60) is True
                assert fake_redis.ttls.get("rag:ratelimit:public:203.0.113.9") == 60

            # If Redis raises mid-flight, fallback to in-memory limiter cleanly
            broken = MagicMock()
            broken.incr.side_effect = ConnectionError("redis down")
            app_module._redis_client_state.update({"url": "redis://localhost:6379/0", "client": broken})
            with app_module.app.test_request_context("/api/public/chat", environ_base={"REMOTE_ADDR": "203.0.113.10"}):
                assert app_module.public_rate_limited(limit=1, window=60) is False
                assert app_module.public_rate_limited(limit=1, window=60) is True
    finally:
        app_module.app.testing = prev_testing
        app_module._redis_client_state.update(prev_state)
        app_module._public_rate_limits.clear()

"""Safe Semantic Caching Layer for OrionSoft Conversational AI.

Provides sub-15ms cached responses for common public prospect inquiries
while enforcing strict isolation:
- NEVER caches queries containing PII (names, emails, phone numbers, specific budget/company details).
- NEVER serves cached responses across multi-turn personalized dialogues.
- Never returns one user's private details to another user.
- Configurable TTL (time-to-live) and LRU capacity limits.
- Flushes automatically upon knowledge base updates or re-indexing.
"""

import os
import re
import json
import hashlib
import time
import threading
import logging
from dataclasses import dataclass
from typing import List, Dict, Any, Optional, Tuple
import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class CacheEntry:
    query: str
    embedding: np.ndarray
    answer: str
    suggested_questions: List[str]
    created_at: float
    access_count: int = 1
    last_accessed: float = 0.0


# PII and personal indicators that strictly disqualify a query from being cached or read from cache
_PII_PATTERNS = [
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b", # Email addresses
    r"\b(?:\+?\d{1,4}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b", # Phone numbers
    r"\b(?:my\s+name\s+is|i\s+am|i'm\s+called|call\s+me)\s+[A-Z][a-z]+\b", # Personal names
    r"\b(?:my\s+email|my\s+phone|my\s+number|my\s+budget\s+is|my\s+company\s+is)\b", # Personal attributes
    r"\b(?:call\s+me\s+at|reach\s+me\s+at|contact\s+me\s+at)\b",
    r"\b(?:we\s+are\s+a\s+company\s+called|our\s+company|our\s+firm|our\s+budget|our\s+team)\b", # Corporate / private context
    r"\b(?:budget\s+(?:is|of)\s+[\$£€]?\d+)\b",
]


class SemanticCache:
    """Thread-safe semantic cache with cosine matching, PII isolation, and optional Redis backend."""

    def __init__(
        self,
        similarity_threshold: float = 0.92,
        ttl_seconds: float = 86400.0, # 24 hours
        max_entries: int = 500,
        redis_url: Optional[str] = None,
        key_prefix: str = "rag:semantic_cache",
    ):
        self.similarity_threshold = similarity_threshold
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.key_prefix = key_prefix
        self._entries: List[CacheEntry] = []
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self._redis = self._init_redis(redis_url)

    def _init_redis(self, redis_url: Optional[str]):
        """Initialize optional Redis client when a redis:// or rediss:// URL is configured."""
        url = (
            redis_url
            if redis_url is not None
            else (os.getenv("REDIS_URL") or os.getenv("RATE_LIMIT_STORAGE_URI") or "")
        ).strip()
        if not url.startswith(("redis://", "rediss://")):
            return None
        try:
            import redis
            return redis.from_url(url, decode_responses=True)
        except Exception as exc:
            logger.warning("Failed to connect SemanticCache to Redis (%s); using memory.", exc)
            return None

    def _keys_set(self) -> str:
        return f"{self.key_prefix}:keys"

    def _item_key(self, query: str) -> str:
        digest = hashlib.sha256(query.strip().encode("utf-8")).hexdigest()[:16]
        return f"{self.key_prefix}:item:{digest}"

    @staticmethod
    def _cosine_similarity(emb_unit: np.ndarray, candidate: np.ndarray) -> Optional[float]:
        norm = np.linalg.norm(candidate)
        if norm < 1e-6:
            return None
        return float(np.dot(emb_unit, candidate / norm))

    def is_cacheable(
        self,
        query: str,
        history: Optional[List[Dict[str, str]]] = None,
        visitor_name: Optional[str] = None
    ) -> bool:
        """
        Check if query is safe to look up or store in the shared semantic cache.
        Returns False if personalized, contains PII, or has conversation context.
        """
        # 1. Reject if visitor name is supplied (personalized session)
        if visitor_name and visitor_name.strip():
            return False

        # 2. Reject if conversation has prior history (context-dependent)
        if history and len(history) > 0:
            return False

        # 3. Reject if query is too short or empty
        q_clean = query.strip()
        if len(q_clean) < 4:
            return False

        # 4. Reject if query contains PII or personal indicators
        for pattern in _PII_PATTERNS:
            if re.search(pattern, q_clean, re.IGNORECASE):
                logger.debug(f"Semantic cache excluded query with PII pattern: {pattern}")
                return False

        return True

    def lookup(
        self,
        query: str,
        query_embedding: np.ndarray,
        history: Optional[List[Dict[str, str]]] = None,
        visitor_name: Optional[str] = None
    ) -> Optional[Tuple[str, List[str], float]]:
        """
        Search cache for semantically matching entry.
        Returns (answer, suggested_questions, similarity) or None.
        """
        if not self.is_cacheable(query, history=history, visitor_name=visitor_name):
            return None

        now = time.time()
        q_norm = np.linalg.norm(query_embedding)
        if q_norm < 1e-6:
            return None
        emb_unit = query_embedding / q_norm

        if self._redis is not None:
            try:
                index_key = self._keys_set()
                item_keys = list(self._redis.smembers(index_key) or [])
                best_sim = -1.0
                best_payload: Optional[Dict[str, Any]] = None
                for ik in item_keys:
                    raw = self._redis.get(ik)
                    if not raw:
                        self._redis.srem(index_key, ik)
                        continue
                    data = json.loads(raw)
                    cand_emb = np.asarray(data.get("embedding", []), dtype=np.float32)
                    if cand_emb.shape != emb_unit.shape:
                        continue
                    sim = self._cosine_similarity(emb_unit, cand_emb)
                    if sim is not None and sim > best_sim:
                        best_sim = sim
                        best_payload = data
                if best_payload and best_sim >= self.similarity_threshold:
                    self.hits += 1
                    logger.info(
                        f"Semantic cache HIT [redis] (score={best_sim:.3f}): '{query[:50]}'"
                    )
                    return (
                        best_payload["answer"],
                        list(best_payload.get("suggested_questions", [])),
                        best_sim,
                    )
                self.misses += 1
                return None
            except Exception as exc:
                logger.warning("Redis SemanticCache lookup failed (%s); falling back to memory.", exc)

        with self._lock:
            # Clean expired entries
            self._purge_expired(now)

            if not self._entries:
                self.misses += 1
                return None

            best_sim = -1.0
            best_entry: Optional[CacheEntry] = None

            for entry in self._entries:
                sim = self._cosine_similarity(emb_unit, entry.embedding)
                if sim is not None and sim > best_sim:
                    best_sim = sim
                    best_entry = entry

            if best_entry and best_sim >= self.similarity_threshold:
                best_entry.access_count += 1
                best_entry.last_accessed = now
                self.hits += 1
                logger.info(
                    f"Semantic cache HIT (score={best_sim:.3f}): '{query[:50]}' -> matched '{best_entry.query[:50]}'"
                )
                return best_entry.answer, list(best_entry.suggested_questions), best_sim

            self.misses += 1
            return None

    def store(
        self,
        query: str,
        query_embedding: np.ndarray,
        answer: str,
        suggested_questions: List[str],
        history: Optional[List[Dict[str, str]]] = None,
        visitor_name: Optional[str] = None
    ) -> bool:
        """
        Store a verified response in the semantic cache if safe.
        """
        if not self.is_cacheable(query, history=history, visitor_name=visitor_name):
            return False

        # Do not cache answers containing personalized references
        if visitor_name and visitor_name.lower() in answer.lower():
            return False

        now = time.time()
        clean_query = query.strip()

        if self._redis is not None:
            try:
                index_key = self._keys_set()
                item_key = self._item_key(clean_query)
                payload = json.dumps({
                    "query": clean_query,
                    "embedding": np.asarray(query_embedding, dtype=float).tolist(),
                    "answer": answer,
                    "suggested_questions": list(suggested_questions),
                    "created_at": now,
                })
                ttl = max(1, int(self.ttl_seconds))
                self._redis.setex(item_key, ttl, payload)
                self._redis.sadd(index_key, item_key)
                logger.debug(f"Stored entry in Redis semantic cache: '{clean_query[:50]}'")
                return True
            except Exception as exc:
                logger.warning("Redis SemanticCache store failed (%s); falling back to memory.", exc)

        with self._lock:
            self._purge_expired(now)

            # Enforce capacity via LRU eviction
            if len(self._entries) >= self.max_entries:
                self._entries.sort(key=lambda e: e.last_accessed or e.created_at)
                # Evict oldest 10%
                evict_count = max(1, self.max_entries // 10)
                self._entries = self._entries[evict_count:]

            entry = CacheEntry(
                query=clean_query,
                embedding=query_embedding.copy(),
                answer=answer,
                suggested_questions=list(suggested_questions),
                created_at=now,
                last_accessed=now
            )
            self._entries.append(entry)
            logger.debug(f"Stored entry in semantic cache: '{clean_query[:50]}'")
            return True

    def clear(self) -> None:
        """Flush the entire cache (e.g., when documents are updated)."""
        redis_cleared = 0
        if self._redis is not None:
            try:
                index_key = self._keys_set()
                keys = list(self._redis.smembers(index_key) or [])
                if keys:
                    self._redis.delete(*keys)
                    redis_cleared = len(keys)
                self._redis.delete(index_key)
            except Exception as exc:
                logger.warning("Redis SemanticCache clear failed (%s).", exc)
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            logger.info(
                f"Semantic cache cleared ({count} memory, {redis_cleared} redis entries purged)."
            )

    def get_stats(self) -> Dict[str, Any]:
        """Return cache health metrics."""
        backend = "redis" if self._redis is not None else "memory"
        entries_count = None
        if self._redis is not None:
            try:
                entries_count = len(self._redis.smembers(self._keys_set()) or [])
            except Exception:
                entries_count = None
        with self._lock:
            total_reqs = self.hits + self.misses
            hit_rate = (self.hits / total_reqs * 100.0) if total_reqs > 0 else 0.0
            return {
                "backend": backend,
                "entries_count": entries_count if entries_count is not None else len(self._entries),
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate_pct": round(hit_rate, 2),
                "threshold": self.similarity_threshold,
                "ttl_seconds": self.ttl_seconds,
            }

    def _purge_expired(self, now: float) -> None:
        """Remove entries older than ttl_seconds."""
        self._entries = [
            e for e in self._entries
            if (now - e.created_at) < self.ttl_seconds
        ]

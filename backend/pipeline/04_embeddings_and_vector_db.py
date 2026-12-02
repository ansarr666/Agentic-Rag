"""04_EMBEDDINGS_AND_VECTOR_DB: Dense Embedding Provider & Persistent Vector Store."""

import os
import zlib
import json
import logging
from pathlib import Path
from dataclasses import dataclass
from typing import List, Dict, Any, Optional, Callable, Tuple
import numpy as np

logger = logging.getLogger(__name__)

def _atomic_dump_json(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _atomic_save_npy(path: Path, array: np.ndarray) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        np.save(f, array)
    os.replace(tmp, path)


class EmbeddingCache:
    """Remembers the vector of every chunk text, so re-indexing only embeds new text.

    Keyed by a hash of the chunk text. The whole cache is dropped if the embedding
    model changes, because vectors from different models cannot be mixed.
    """

    def __init__(self, cache_dir: Path | str, embedder_id: str):
        self.dir = Path(cache_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.keys_path = self.dir / "embedding_cache_keys.json"
        self.vectors_path = self.dir / "embedding_cache.npy"
        self.embedder_id = embedder_id
        self._vectors: Dict[str, np.ndarray] = {}
        self._load()

    @staticmethod
    def key(text: str) -> str:
        import hashlib
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _load(self) -> None:
        try:
            with open(self.keys_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if meta.get("embedder") != self.embedder_id:
                return
            vectors = np.load(str(self.vectors_path))
            keys = meta.get("keys", [])
            if len(keys) == len(vectors):
                self._vectors = {k: vectors[i] for i, k in enumerate(keys)}
        except Exception:
            self._vectors = {}

    def embed(self, embedder: "EmbeddingProvider", texts: List[str]) -> List[List[float]]:
        """Return vectors for texts, embedding only the ones not cached yet."""
        keys = [self.key(t) for t in texts]
        missing = list(dict.fromkeys(k for k in keys if k not in self._vectors))
        if missing:
            by_key = {k: t for k, t in zip(keys, texts)}
            new_vectors = embedder.embed_texts([by_key[k] for k in missing])
            for k, v in zip(missing, new_vectors):
                self._vectors[k] = np.asarray(v, dtype=np.float32)
        logger.info("Embedding cache: %d reused, %d newly embedded.", len(keys) - len(missing), len(missing))
        return [self._vectors[k].tolist() for k in keys]

    def save(self, keep_texts: List[str]) -> None:
        """Persist only the vectors still in use (drops deleted documents)."""
        keep = [k for k in dict.fromkeys(self.key(t) for t in keep_texts) if k in self._vectors]
        if keep:
            matrix = np.stack([self._vectors[k] for k in keep]).astype(np.float32)
        else:
            matrix = np.empty((0, 0), dtype=np.float32)
        _atomic_save_npy(self.vectors_path, matrix)
        _atomic_dump_json(self.keys_path, {"embedder": self.embedder_id, "keys": keep})


class EmbeddingProvider:
    """Provides dense vector embeddings using SentenceTransformers, OpenAI, or deterministic feature hashing."""

    def __init__(
        self,
        provider: str = "sentence-transformers",
        model_name: str = "all-MiniLM-L6-v2",
        dimension: int = 384,
        batch_size: int = 32
    ):
        self.provider = provider.lower()
        self.model_name = model_name
        self.dimension = dimension
        self.batch_size = batch_size
        self._st_model = None

        if self.provider == "sentence-transformers":
            try:
                from sentence_transformers import SentenceTransformer
                try:
                    self._st_model = SentenceTransformer(model_name, local_files_only=True)
                except Exception:
                    # If not cached locally, attempt loading with short timeout
                    self._st_model = SentenceTransformer(model_name)
                logger.info(f"Loaded SentenceTransformer model: {model_name}")
            except Exception as e:
                logger.warning(
                    f"SentenceTransformers unavailable ({e}). "
                    f"Using deterministic lightweight feature hash embeddings (dim={self.dimension})."
                )
                self.provider = "lightweight"

    @property
    def identity(self) -> str:
        """Label for the embedding space actually in use (reflects any fallback)."""
        if self.provider == "lightweight":
            return f"lightweight/{self.dimension}"
        return f"{self.provider}/{self.model_name}"

    def embed_texts(self, texts: List[str]) -> List[List[float]]:
        """Generate dense embedding vectors for a list of texts."""
        if not texts:
            return []

        if self._st_model is not None:
            try:
                vectors = self._st_model.encode(
                    texts,
                    batch_size=self.batch_size,
                    convert_to_numpy=True,
                    normalize_embeddings=True,
                    show_progress_bar=False
                )
                return vectors.tolist()
            except Exception as e:
                logger.error(f"SentenceTransformer encoding failed: {e}. Falling back to hash.")
                return [self._hash_text(t) for t in texts]

        elif self.provider == "openai":
            try:
                import openai
                client = openai.OpenAI()
                resp = client.embeddings.create(input=texts, model=self.model_name)
                return [item.embedding for item in resp.data]
            except Exception as e:
                logger.error(f"OpenAI embedding failed: {e}. Falling back to hash.")
                return [self._hash_text(t) for t in texts]

        else:
            return [self._hash_text(t) for t in texts]

    def embed_query(self, query: str) -> List[float]:
        """Generate embedding vector for a single query."""
        results = self.embed_texts([query])
        return results[0] if results else [0.0] * self.dimension

    def _hash_text(self, text: str) -> List[float]:
        """
        Deterministic, fast feature hashing vectorizer with zero external dependencies.
        Uses C-accelerated zlib.crc32 to guarantee identical hash buckets across all
        Python processes, environments, and operating systems.
        """
        vec = np.zeros(self.dimension, dtype=np.float32)
        words = text.lower().split()
        if not words:
            return vec.tolist()

        for w in words:
            # Deterministic cross-process hashing
            bucket = zlib.crc32(w.encode("utf-8")) % self.dimension
            # Simple sign hash for improved collision handling
            sign = 1.0 if (zlib.crc32((w + "_sign").encode("utf-8")) % 2 == 0) else -1.0
            vec[bucket] += sign

        norm = np.linalg.norm(vec)
        if norm > 1e-9:
            vec = vec / norm
        return vec.tolist()

@dataclass
class VectorResult:
    """Result from vector similarity search."""
    chunk_id: str
    doc_id: str
    text: str
    score: float
    metadata: Dict[str, Any]

class VectorStore:
    """Persistent dense vector database with cosine similarity search and parent-document registry."""

    def __init__(self, storage_dir: Path | str = "data/indices/vector_store"):
        self.storage_dir = Path(storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.embeddings_path = self.storage_dir / "embeddings.npy"
        self.chunks_path = self.storage_dir / "chunks.json"
        self.parent_docs_path = self.storage_dir / "parent_documents.json"
        self.meta_path = self.storage_dir / "index_meta.json"

        self.embeddings: np.ndarray = np.empty((0, 0), dtype=np.float32)
        self.chunks: List[Dict[str, Any]] = []
        self.parent_documents: Dict[str, str] = {}
        self.embedder_id: Optional[str] = None
        self.enabled = True
        self._doc_chunk_map: Dict[Tuple[str, int], int] = {}

    def _rebuild_chunk_map(self) -> None:
        """Index (doc_id, chunk_index) -> list position for O(1) neighbor lookups."""
        mapping: Dict[Tuple[str, int], int] = {}
        for idx, c in enumerate(self.chunks):
            meta = c.get("metadata") or {}
            c_idx = meta.get("chunk_index")
            if isinstance(c_idx, int):
                mapping[(c.get("doc_id", ""), c_idx)] = idx
        self._doc_chunk_map = mapping

    def build(
        self,
        chunks: List[Any],
        embeddings: List[List[float]],
        parent_docs: Optional[Dict[str, str]] = None,
        embedder_id: Optional[str] = None,
    ):
        """Index all chunks, embeddings, and parent document text."""
        self.embedder_id = embedder_id
        self.enabled = True
        if not chunks or not embeddings:
            # Save the empty index too, so deleting every document really empties it.
            self.embeddings = np.empty((0, 0), dtype=np.float32)
            self.chunks = []
            self.parent_documents = parent_docs or {}
            self.save()
            return

        self.embeddings = np.array(embeddings, dtype=np.float32)
        norms = np.linalg.norm(self.embeddings, axis=1, keepdims=True)
        norms[norms < 1e-9] = 1.0
        self.embeddings = self.embeddings / norms

        self.chunks = [
            {
                "chunk_id": c.chunk_id,
                "doc_id": c.doc_id,
                "text": c.text,
                "metadata": getattr(c, "metadata", {})
            }
            for c in chunks
        ]
        if parent_docs:
            self.parent_documents = parent_docs

        self._rebuild_chunk_map()
        self.save()

    def search(
        self,
        query_vec: List[float],
        top_k: int = 5,
        filter_fn: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> List[VectorResult]:
        """Perform cosine similarity search with optional pre-top-k metadata filtering."""
        if not self.enabled or len(self.chunks) == 0 or self.embeddings.size == 0:
            return []

        q = np.array(query_vec, dtype=np.float32)
        norm = np.linalg.norm(q)
        if norm < 1e-9:
            return []

        q = q / norm

        # Dimension alignment protection
        if q.shape[0] != self.embeddings.shape[1]:
            logger.warning(
                f"Embedding dimension mismatch: query dim {q.shape[0]} vs index dim {self.embeddings.shape[1]}. "
                f"Please re-index documents with --mode ingest."
            )
            return []

        scores = np.dot(self.embeddings, q)
        if filter_fn is not None:
            mask = np.array(
                [bool(filter_fn(c.get("metadata") or {})) for c in self.chunks],
                dtype=bool,
            )
            eligible = int(np.count_nonzero(mask))
            if eligible == 0:
                return []
            scores = np.where(mask, scores, -np.inf)
            top_k = min(top_k, eligible)
        else:
            top_k = min(top_k, len(self.chunks))

        top_indices = np.argsort(scores)[::-1][:top_k]

        return [
            VectorResult(
                chunk_id=self.chunks[i]["chunk_id"],
                doc_id=self.chunks[i]["doc_id"],
                text=self.chunks[i]["text"],
                score=float(scores[i]),
                metadata=self.chunks[i]["metadata"]
            )
            for i in top_indices
        ]

    @staticmethod
    def _merge_adjacent_texts(texts: List[str]) -> str:
        """Join adjacent chunk texts while deduplicating boundary overlap."""
        if not texts:
            return ""
        merged = texts[0].strip()
        for nxt in texts[1:]:
            nxt = nxt.strip()
            if not nxt:
                continue
            if nxt in merged:
                continue
            max_ov = min(len(merged), len(nxt), 160)
            overlap = 0
            for k in range(max_ov, 15, -1):
                if merged.endswith(nxt[:k]):
                    overlap = k
                    break
            if overlap:
                merged = merged + nxt[overlap:]
            else:
                merged = merged + "\n" + nxt
        return merged

    def get_context_window(
        self,
        doc_id: str,
        chunk_index: int,
        window: int = 1,
        max_chars: int = 1500,
        filter_fn: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> Optional[str]:
        """Return neighboring chunks around (doc_id, chunk_index) merged into a bounded window."""
        if not self.chunks or window < 0:
            return None
        if not self._doc_chunk_map:
            self._rebuild_chunk_map()

        center_pos = self._doc_chunk_map.get((doc_id, chunk_index))
        if center_pos is None:
            return None
        center_chunk = self.chunks[center_pos]
        if filter_fn is not None and not filter_fn(center_chunk.get("metadata") or {}):
            return None

        collected: List[Tuple[int, str]] = [(chunk_index, center_chunk["text"])]
        total_len = len(center_chunk["text"])

        for offset in range(1, window + 1):
            for idx in (chunk_index - offset, chunk_index + offset):
                pos = self._doc_chunk_map.get((doc_id, idx))
                if pos is None:
                    continue
                neighbor = self.chunks[pos]
                if filter_fn is not None and not filter_fn(neighbor.get("metadata") or {}):
                    continue
                n_text = neighbor["text"]
                if total_len + len(n_text) + 1 <= max_chars:
                    collected.append((idx, n_text))
                    total_len += len(n_text) + 1

        collected.sort(key=lambda item: item[0])
        return self._merge_adjacent_texts([t for _, t in collected])

    def get_parent_document(self, doc_id: str) -> Optional[str]:
        """Retrieve full parent document text for expanded context."""
        return self.parent_documents.get(doc_id)

    def check_embedder(self, embedder_id: str) -> bool:
        """Disable vector search if the index was built with a different embedding model.

        Vectors from different models live in unrelated spaces, so comparing them
        returns meaningless matches. Keyword (BM25) search keeps working.
        """
        if self.embedder_id is None:
            logger.warning(
                "Vector index has no embedder label; cannot verify it matches '%s'. "
                "Re-run 'python main.py --mode ingest' to add one.", embedder_id
            )
            return True
        if self.embedder_id != embedder_id:
            logger.error(
                "Vector index was built with '%s' but the running embedder is '%s'. "
                "Vector search is DISABLED until you re-run 'python main.py --mode ingest'.",
                self.embedder_id, embedder_id
            )
            self.enabled = False
            return False
        return True

    def save(self):
        """Persist vector index and documents to disk (each file replaced atomically)."""
        _atomic_save_npy(self.embeddings_path, self.embeddings)
        _atomic_dump_json(self.chunks_path, self.chunks)
        _atomic_dump_json(self.parent_docs_path, self.parent_documents)
        if self.embedder_id:
            _atomic_dump_json(self.meta_path, {"embedder": self.embedder_id})
        elif self.meta_path.exists():
            self.meta_path.unlink()  # never leave a stale label from an older build

    def load(self) -> bool:
        """Load vector index from disk."""
        if self.embeddings_path.exists() and self.chunks_path.exists():
            try:
                self.embeddings = np.load(str(self.embeddings_path))
                with open(self.chunks_path, "r", encoding="utf-8") as f:
                    self.chunks = json.load(f)
                if self.parent_docs_path.exists():
                    with open(self.parent_docs_path, "r", encoding="utf-8") as f:
                        self.parent_documents = json.load(f)
                self.embedder_id = None
                if self.meta_path.exists():
                    with open(self.meta_path, "r", encoding="utf-8") as f:
                        self.embedder_id = json.load(f).get("embedder")
                self._rebuild_chunk_map()
                return True
            except Exception as e:
                logger.error(f"Failed to load vector store from disk: {e}")
                return False
        return False

"""Tests for BM25 and Hybrid retrieval."""

import pytest
from pipeline import DocumentChunk, BM25Index, VectorStore, EmbeddingProvider, HybridRetriever

def test_bm25_search(tmp_path):
    chunks = [
        DocumentChunk(
            chunk_id="c1",
            doc_id="policy.txt",
            text="The home office equipment stipend is 1200 dollars annually.",
            chunk_index=0,
            token_count=10
        ),
        DocumentChunk(
            chunk_id="c2",
            doc_id="security.txt",
            text="Multi-factor authentication must be strictly enforced on all servers.",
            chunk_index=1,
            token_count=10
        )
    ]

    index = BM25Index()
    index.build(chunks)
    results = index.search("office stipend", top_k=2)

    assert len(results) > 0
    assert results[0].chunk_id == "c1"

def test_hybrid_retriever(tmp_path):
    chunks = [
        DocumentChunk(
            chunk_id="c1",
            doc_id="policy.txt",
            text="The home office equipment stipend is 1200 dollars annually.",
            chunk_index=0,
            token_count=10
        ),
        DocumentChunk(
            chunk_id="c2",
            doc_id="security.txt",
            text="Multi-factor authentication must be strictly enforced on all servers.",
            chunk_index=1,
            token_count=10
        )
    ]

    embedder = EmbeddingProvider(provider="lightweight", dimension=64)
    vectors = embedder.embed_texts([c.text for c in chunks])

    vec_store = VectorStore(storage_dir=tmp_path / "vec")
    vec_store.build(chunks, vectors)

    bm25 = BM25Index()
    bm25.build(chunks)

    # Test RRF
    retriever_rrf = HybridRetriever(
        vector_store=vec_store,
        bm25_index=bm25,
        embedder=embedder,
        fusion_method="rrf"
    )
    results_rrf = retriever_rrf.retrieve("authentication security servers", top_k=1)
    assert len(results_rrf) == 1
    assert results_rrf[0].chunk_id == "c2"

    # Test Weighted
    retriever_weighted = HybridRetriever(
        vector_store=vec_store,
        bm25_index=bm25,
        embedder=embedder,
        fusion_method="weighted",
        vector_weight=0.5,
        bm25_weight=0.5
    )
    results_weighted = retriever_weighted.retrieve("office stipend", top_k=1)
    assert len(results_weighted) == 1
    assert results_weighted[0].chunk_id == "c1"

def test_deterministic_hashing():
    """Verify that feature hashing produces identical vectors across instances."""
    embedder_a = EmbeddingProvider(provider="lightweight", dimension=64)
    embedder_b = EmbeddingProvider(provider="lightweight", dimension=64)

    text = "Probation period is of 3 months for all new joinees"
    vec_a = embedder_a.embed_query(text)
    vec_b = embedder_b.embed_query(text)

    assert vec_a == vec_b, "Hashing must be 100% deterministic across instances"

def test_vector_search_disabled_when_embedder_changes(tmp_path):
    """An index built by one embedding model must not be searched with another."""
    chunks = [DocumentChunk(chunk_id="c1", doc_id="d.txt", text="office stipend policy",
                            chunk_index=0, token_count=3)]
    builder = EmbeddingProvider(provider="lightweight", dimension=64)
    store = VectorStore(storage_dir=tmp_path / "vec")
    store.build(chunks, builder.embed_texts([c.text for c in chunks]), embedder_id=builder.identity)

    # Same embedder: label matches, search works.
    same = VectorStore(storage_dir=tmp_path / "vec")
    assert same.load() and same.check_embedder(builder.identity)
    assert same.search(builder.embed_query("office stipend"), top_k=1)

    # Different embedder (same dimension): search is switched off, not silently wrong.
    other = VectorStore(storage_dir=tmp_path / "vec")
    other.load()
    assert other.check_embedder("sentence-transformers/all-MiniLM-L6-v2") is False
    assert other.search(builder.embed_query("office stipend"), top_k=1) == []

def test_unlabelled_index_still_searchable(tmp_path):
    """Indexes built before labels existed keep working (with a warning)."""
    chunks = [DocumentChunk(chunk_id="c1", doc_id="d.txt", text="office stipend policy",
                            chunk_index=0, token_count=3)]
    embedder = EmbeddingProvider(provider="lightweight", dimension=64)
    VectorStore(storage_dir=tmp_path / "vec").build(chunks, embedder.embed_texts(["office stipend policy"]))

    store = VectorStore(storage_dir=tmp_path / "vec")
    assert store.load() and store.check_embedder(embedder.identity)
    assert store.search(embedder.embed_query("office stipend"), top_k=1)


def test_prefiltered_hybrid_retrieval_prevents_rbac_starvation(tmp_path):
    """Admin-only chunks must never crowd out permitted prospect chunks in top_k."""
    chunks = [
        DocumentChunk(
            chunk_id="adm_1",
            doc_id="internal_pricing.txt",
            text="Enterprise cloud migration pricing tiers and internal margin discounts.",
            chunk_index=0,
            token_count=10,
            metadata={"audience": ["admin"], "access_roles": ["admin"]},
        ),
        DocumentChunk(
            chunk_id="adm_2",
            doc_id="internal_pricing2.txt",
            text="Enterprise cloud migration internal playbook and margin approval.",
            chunk_index=0,
            token_count=10,
            metadata={"audience": ["admin"], "access_roles": ["admin"]},
        ),
        DocumentChunk(
            chunk_id="pub_1",
            doc_id="public_services.txt",
            text="OrionSoft provides enterprise cloud migration services on AWS and GCP.",
            chunk_index=0,
            token_count=11,
            metadata={"audience": ["prospect", "admin"], "access_roles": ["all"]},
        ),
    ]
    embedder = EmbeddingProvider(provider="lightweight", dimension=64)
    vec_store = VectorStore(storage_dir=tmp_path / "vec")
    vec_store.build(chunks, embedder.embed_texts([c.text for c in chunks]), embedder_id=embedder.identity)

    bm25 = BM25Index()
    bm25.build(chunks)
    retriever = HybridRetriever(vector_store=vec_store, bm25_index=bm25, embedder=embedder)

    prospect_only = lambda meta: "prospect" in (meta or {}).get("audience", [])
    results = retriever.retrieve("enterprise cloud migration margin", top_k=1, filter_fn=prospect_only)
    assert len(results) == 1
    assert results[0].chunk_id == "pub_1"


def test_neighbor_window_context_expansion_and_deduplication(tmp_path):
    """Reranked child chunks expand with neighboring context and preserve matched_snippet."""
    from pipeline import RetrievedCandidate

    chunks = [
        DocumentChunk(
            chunk_id="doc_c0",
            doc_id="handbook.md",
            text="Section 1: Overview of OrionSoft cloud engineering.",
            chunk_index=0,
            token_count=8,
            metadata={"chunk_index": 0, "audience": ["prospect"]},
        ),
        DocumentChunk(
            chunk_id="doc_c1",
            doc_id="handbook.md",
            text="Section 2: AWS and GCP Kubernetes migration workflow.",
            chunk_index=1,
            token_count=9,
            metadata={"chunk_index": 1, "audience": ["prospect"]},
        ),
        DocumentChunk(
            chunk_id="doc_c2",
            doc_id="handbook.md",
            text="Section 3: Zero-downtime cutover and 24/7 monitoring SLA.",
            chunk_index=2,
            token_count=9,
            metadata={"chunk_index": 2, "audience": ["prospect"]},
        ),
    ]
    embedder = EmbeddingProvider(provider="lightweight", dimension=64)
    vec_store = VectorStore(storage_dir=tmp_path / "vec")
    vec_store.build(chunks, embedder.embed_texts([c.text for c in chunks]), embedder_id=embedder.identity)
    bm25 = BM25Index()
    bm25.build(chunks)
    retriever = HybridRetriever(vector_store=vec_store, bm25_index=bm25, embedder=embedder)

    cand_mid = RetrievedCandidate(
        chunk_id="doc_c1",
        doc_id="handbook.md",
        text=chunks[1].text,
        fusion_score=0.9,
        rerank_score=5.0,
        metadata=chunks[1].metadata,
    )
    cand_next_covered = RetrievedCandidate(
        chunk_id="doc_c2",
        doc_id="handbook.md",
        text=chunks[2].text,
        fusion_score=0.5,
        rerank_score=1.0,
        metadata=chunks[2].metadata,
    )
    cand_live = RetrievedCandidate(
        chunk_id="live::https://example.com",
        doc_id="site.md",
        text="Live page content.",
        fusion_score=0.8,
        rerank_score=4.0,
        metadata={"source_type": "website_live"},
    )

    expanded = retriever.expand_candidates([cand_mid, cand_next_covered, cand_live], window=1, max_chars=1500)
    assert len(expanded) == 2  # cand_next_covered deduplicated because window 0..2 covers it
    assert expanded[0].chunk_id == "doc_c1"
    assert "Section 1: Overview" in expanded[0].text
    assert "Section 3: Zero-downtime" in expanded[0].text
    assert expanded[0].metadata["matched_snippet"] == chunks[1].text
    assert expanded[1].chunk_id == "live::https://example.com"


def test_contextual_compressor_prunes_noise_and_keeps_qualifiers():
    """CCR drops low-scoring distractor chunks and extracts relevant sentences + qualifiers."""
    from pipeline import ContextualCompressor, CrossEncoderReranker, RetrievedCandidate

    reranker = CrossEncoderReranker.__new__(CrossEncoderReranker)
    reranker._model = None
    compressor = ContextualCompressor(reranker=reranker, enabled=True, mode="local", max_units_per_chunk=2)

    noisy_chunk = RetrievedCandidate(
        chunk_id="c1",
        doc_id="baggage.md",
        text=(
            "Passengers are allowed 15kg baggage for domestic flights. "
            "However, extra baggage fees apply beyond this limit. "
            "Pets are allowed in cargo under certain medical certificate conditions. "
            "Airport lounge vouchers are issued for business class upgrades."
        ),
        fusion_score=0.9,
        rerank_score=0.85,
        metadata={},
    )
    distractor_chunk = RetrievedCandidate(
        chunk_id="c2",
        doc_id="pets.md",
        text="Pets traveling in cargo require a rabies vaccination certificate.",
        fusion_score=0.1,
        rerank_score=0.05,
        metadata={},
    )
    contact_chunk = RetrievedCandidate(
        chunk_id="website::contact-details",
        doc_id="website::contact-details",
        text="Phone: +1 555 0100\nEmail: hello@example.com",
        fusion_score=1.0,
        rerank_score=1.0,
        metadata={},
    )

    out = compressor.compress(
        "What is the baggage allowance for domestic flights?",
        [noisy_chunk, distractor_chunk, contact_chunk],
    )
    ids = [c.chunk_id for c in out]
    assert "c1" in ids
    assert "c2" not in ids  # distractor pruned
    assert "website::contact-details" in ids  # contact info preserved untouched

    compressed_c1 = next(c for c in out if c.chunk_id == "c1")
    assert "15kg baggage for domestic flights" in compressed_c1.text
    assert "However, extra baggage fees apply" in compressed_c1.text  # qualifier preserved
    assert "Airport lounge vouchers" not in compressed_c1.text
    assert compressed_c1.metadata["compressed"] is True


def test_contextual_compressor_batched_llm_mode():
    """Batched LLM compression filters all chunks in 1 call and drops 'NONE' chunks."""
    from unittest.mock import MagicMock
    from pipeline import ContextualCompressor, CrossEncoderReranker, RetrievedCandidate

    reranker = CrossEncoderReranker.__new__(CrossEncoderReranker)
    reranker._model = None
    mock_llm = MagicMock()
    mock_llm.provider = "gemini"
    mock_llm.generate_structured.return_value = {
        "extractions": [
            {"index": 0, "relevant_excerpt": "Passengers are allowed 15kg baggage for domestic flights."},
            {"index": 1, "relevant_excerpt": "NONE"},
        ]
    }

    c1 = RetrievedCandidate("c1", "policy.md", "Domestic 15kg. International 30kg.", 0.9, rerank_score=0.8)
    c2 = RetrievedCandidate("c2", "cargo.md", "Pets in cargo require paperwork.", 0.4, rerank_score=0.4)

    compressor = ContextualCompressor(reranker=reranker, enabled=True, mode="llm")
    out = compressor.compress("baggage allowance for domestic flights", [c1, c2], llm=mock_llm)

    assert mock_llm.generate_structured.call_count == 1
    assert len(out) == 1
    assert out[0].chunk_id == "c1"
    assert out[0].text == "Passengers are allowed 15kg baggage for domestic flights."
    assert out[0].metadata["compression_method"] == "llm_batched"



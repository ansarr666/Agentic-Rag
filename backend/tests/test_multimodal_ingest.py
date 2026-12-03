"""Unit tests for Phase 3 multimodal PDF fallback in DocumentConnector."""

import base64
import json
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from pipeline import DocumentConnector


def _make_fake_reader(pages_text: list[str]):
    """Build a minimal pypdf.PdfReader stand-in with per-page text and embedded image."""
    pages = [
        SimpleNamespace(
            extract_text=lambda t=txt: t,
            images=[SimpleNamespace(name="scan.png", data=b"\x89PNG\r\n\x1a\n" + b"x" * 120)],
        )
        for txt in pages_text
    ]
    return SimpleNamespace(pages=pages)


def test_multimodal_pdf_disabled_by_default(tmp_path, monkeypatch):
    pdf_path = tmp_path / "brochure.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")
    monkeypatch.delenv("MULTIMODAL_INGEST_ENABLED", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    connector = DocumentConnector()
    fake_reader = _make_fake_reader([
        "NexusTech Cloud SLA guarantees 99.99% uptime for enterprise deployments worldwide.",
        "",
    ])
    with patch("pypdf.PdfReader", return_value=fake_reader), patch("urllib.request.urlopen") as mock_open:
        doc = connector.load_file(pdf_path)

    assert doc is not None
    assert "99.99% uptime" in doc.content
    assert "multimodal_pages" not in doc.metadata
    mock_open.assert_not_called()


def test_multimodal_pdf_skips_when_api_key_missing(tmp_path, monkeypatch):
    pdf_path = tmp_path / "brochure.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")
    monkeypatch.setenv("MULTIMODAL_INGEST_ENABLED", "true")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    connector = DocumentConnector()
    fake_reader = _make_fake_reader([
        "NexusTech Cloud SLA guarantees 99.99% uptime for enterprise deployments worldwide.",
        "",
    ])
    with patch("pypdf.PdfReader", return_value=fake_reader), patch("urllib.request.urlopen") as mock_open:
        doc = connector.load_file(pdf_path)

    assert doc is not None
    assert "99.99% uptime" in doc.content
    assert "multimodal_pages" not in doc.metadata
    mock_open.assert_not_called()


def test_multimodal_pdf_enriches_sparse_pages_only(tmp_path, monkeypatch):
    pdf_path = tmp_path / "diagram.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")
    monkeypatch.setenv("MULTIMODAL_INGEST_ENABLED", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")

    captured_requests = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return json.dumps({
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": "| Tier | Uptime |\n| --- | --- |\n| Enterprise | 99.99% |"
                        }]
                    }
                }]
            }).encode("utf-8")

    def _fake_urlopen(req, timeout=25.0):
        captured_requests.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return _FakeResp()

    connector = DocumentConnector()
    fake_reader = _make_fake_reader([
        "NexusTech Cloud SLA guarantees 99.99% uptime for enterprise deployments worldwide.",
        "",  # sparse visual page
    ])
    with (
        patch("pypdf.PdfReader", return_value=fake_reader),
        patch.dict(sys.modules, {"fitz": None}),
        patch("urllib.request.urlopen", side_effect=_fake_urlopen),
    ):
        doc = connector.load_file(pdf_path)

    assert doc is not None
    assert doc.metadata["page_count"] == 2
    assert doc.metadata["multimodal_pages"] == [2]
    assert "| Enterprise | 99.99% |" in doc.content

    # Only sparse page 2 triggers Vision (page 1 has >50 selectable chars)
    assert len(captured_requests) == 1
    url, body = captured_requests[0]
    assert "gemini-2.0-flash:generateContent?key=fake-gemini-key" in url
    inline = body["contents"][0]["parts"][1]["inlineData"]
    assert inline["mimeType"] == "image/png"
    assert len(base64.b64decode(inline["data"])) > 100


def test_multimodal_pdf_vision_error_degrades_gracefully(tmp_path, monkeypatch):
    pdf_path = tmp_path / "broken_vision.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")
    monkeypatch.setenv("MULTIMODAL_INGEST_ENABLED", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")

    connector = DocumentConnector()
    fake_reader = _make_fake_reader([
        "NexusTech Cloud SLA guarantees 99.99% uptime for enterprise deployments worldwide.",
        "",
    ])
    with (
        patch("pypdf.PdfReader", return_value=fake_reader),
        patch.dict(sys.modules, {"fitz": None}),
        patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")),
    ):
        doc = connector.load_file(pdf_path)

    assert doc is not None
    assert "99.99% uptime" in doc.content
    assert "multimodal_pages" not in doc.metadata


def test_multimodal_pdf_pypdf_embedded_image_fallback(tmp_path):
    connector = DocumentConnector(multimodal_fallback=True)
    fake_page = SimpleNamespace(
        images=[
            SimpleNamespace(name="thumb.png", data=b"tiny"),
            SimpleNamespace(name="scan.jpg", data=b"largest-jpeg-scan-bytes"),
        ]
    )

    with patch.dict(sys.modules, {"fitz": None}):
        rendered = connector._render_pdf_page_image(tmp_path / "missing.pdf", fake_page, 0)

    assert rendered == (b"largest-jpeg-scan-bytes", "image/jpeg")


def test_render_pdf_page_image_with_pymupdf_when_installed(tmp_path):
    fitz = pytest.importorskip("fitz")
    pdf_path = tmp_path / "vector.pdf"
    doc = fitz.open()
    p = doc.new_page()
    p.draw_rect(fitz.Rect(72, 72, 240, 180), color=(0, 0, 1), width=2)
    doc.save(str(pdf_path))
    doc.close()

    connector = DocumentConnector(multimodal_fallback=True)
    rendered = connector._render_pdf_page_image(pdf_path, SimpleNamespace(images=[]), 0)
    assert rendered is not None
    raw, mime = rendered
    assert mime == "image/png"
    assert len(raw) > 100

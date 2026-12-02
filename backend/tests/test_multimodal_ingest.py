"""Unit tests for Phase 3 multimodal PDF fallback in DocumentConnector."""

import base64
import json
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import fitz
import pytest

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from pipeline import DocumentConnector


def _create_mixed_pdf(pdf_path: Path) -> Path:
    """Create a 2-page PDF: page 1 has rich text, page 2 is a visual diagram page."""
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text(
        (72, 72),
        "OrionSoft Cloud SLA guarantees 99.99% uptime for enterprise deployments worldwide with 24/7 support.",
    )
    p2 = doc.new_page()
    # Visual diagram only (zero extractable text -> sparse page fallback target)
    p2.draw_rect(fitz.Rect(72, 72, 320, 220), color=(0, 0, 1), width=2)
    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


def test_multimodal_pdf_disabled_by_default(tmp_path, monkeypatch):
    pdf_path = _create_mixed_pdf(tmp_path / "brochure.pdf")
    monkeypatch.delenv("MULTIMODAL_INGEST_ENABLED", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    connector = DocumentConnector()
    with patch("urllib.request.urlopen") as mock_open:
        doc = connector.load_file(pdf_path)

    assert doc is not None
    assert "99.99% uptime" in doc.content
    assert "multimodal_pages" not in doc.metadata
    mock_open.assert_not_called()


def test_multimodal_pdf_skips_when_api_key_missing(tmp_path, monkeypatch):
    pdf_path = _create_mixed_pdf(tmp_path / "brochure.pdf")
    monkeypatch.setenv("MULTIMODAL_INGEST_ENABLED", "true")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    connector = DocumentConnector()
    with patch("urllib.request.urlopen") as mock_open:
        doc = connector.load_file(pdf_path)

    assert doc is not None
    assert "99.99% uptime" in doc.content
    assert "multimodal_pages" not in doc.metadata
    mock_open.assert_not_called()


def test_multimodal_pdf_enriches_sparse_pages_only(tmp_path, monkeypatch):
    pdf_path = _create_mixed_pdf(tmp_path / "diagram.pdf")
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
    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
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
    pdf_path = _create_mixed_pdf(tmp_path / "broken_vision.pdf")
    monkeypatch.setenv("MULTIMODAL_INGEST_ENABLED", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")

    connector = DocumentConnector()
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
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

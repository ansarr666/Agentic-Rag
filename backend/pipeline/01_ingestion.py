"""01_INGESTION: Connectors for PDF, Word (.docx), HTML, Text (.txt, .md), and PostgreSQL."""

import os
import re
import json
import base64
import logging
import urllib.request
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple

logger = logging.getLogger(__name__)

@dataclass
class LoadedDocument:
    """Represents a raw document loaded from local storage or database."""
    content: str
    source_path: str
    filename: str
    extension: str
    metadata: Dict[str, Any] = field(default_factory=dict)

class DocumentConnector:
    """Universal connector for files (PDF, DOCX, HTML, TXT, MD) and database sources."""

    def __init__(
        self,
        supported_extensions: Optional[List[str]] = None,
        multimodal_fallback: Optional[bool] = None,
        min_page_chars: int = 50,
        vision_model: str = "gemini-2.0-flash",
    ):
        self.supported_extensions = supported_extensions or [
            ".txt", ".pdf", ".md", ".docx", ".html", ".htm"
        ]
        self._multimodal_override = multimodal_fallback
        self.min_page_chars = max(0, int(min_page_chars))
        self.vision_model = vision_model

    def _multimodal_enabled(self) -> bool:
        """Enable Vision fallback only when opted in and GEMINI_API_KEY is available."""
        if self._multimodal_override is not None:
            opted_in = bool(self._multimodal_override)
        else:
            env_flag = os.getenv("MULTIMODAL_INGEST_ENABLED", "").strip().lower()
            opted_in = env_flag in ("1", "true", "yes")
        return bool(opted_in and os.getenv("GEMINI_API_KEY", "").strip())

    def load_file(self, file_path: Path | str) -> Optional[LoadedDocument]:
        """Load a single document based on its extension."""
        path = Path(file_path).resolve()
        if not path.exists():
            logger.warning(f"File not found: {path}")
            return None

        ext = path.suffix.lower()
        if ext not in self.supported_extensions:
            return None

        try:
            if ext == ".pdf":
                return self._load_pdf(path)
            elif ext == ".docx":
                return self._load_docx(path)
            elif ext in [".html", ".htm"]:
                return self._load_html(path)
            else:
                return self._load_text(path)
        except Exception as e:
            logger.error(f"Unexpected error loading {path.name}: {e}")
            return None

    def _load_text(self, path: Path) -> LoadedDocument:
        """Load plain text or markdown file with multi-encoding fallback."""
        content = ""
        for enc in ["utf-8", "utf-8-sig", "latin-1", "cp1252"]:
            try:
                with open(path, "r", encoding=enc) as f:
                    content = f.read()
                break
            except (UnicodeDecodeError, UnicodeError):
                continue

        if not content:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except Exception as e:
                logger.warning(f"Could not read text file {path.name}: {e}")
                content = ""

        return LoadedDocument(
            content=content,
            source_path=str(path),
            filename=path.name,
            extension=path.suffix.lower(),
            metadata={"size_bytes": path.stat().st_size, "modified_at": path.stat().st_mtime}
        )

    def _render_pdf_page_image(
        self,
        path: Path,
        pypdf_page: Any,
        page_index: int,
    ) -> Optional[Tuple[bytes, str]]:
        """Render a PDF page to PNG via PyMuPDF, falling back to pypdf embedded images."""
        try:
            import fitz
            with fitz.open(str(path)) as doc:
                if 0 <= page_index < len(doc):
                    pix = doc[page_index].get_pixmap(dpi=150)
                    return pix.tobytes("png"), "image/png"
        except ImportError:
            pass
        except Exception as exc:
            logger.debug(f"PyMuPDF page render failed on {path.name} page {page_index + 1}: {exc}")

        try:
            images = getattr(pypdf_page, "images", None) or []
            if images:
                largest = max(images, key=lambda img: len(getattr(img, "data", b"")))
                raw = getattr(largest, "data", b"")
                if raw:
                    ext = Path(getattr(largest, "name", "page.png")).suffix.lower()
                    mime = {
                        ".jpg": "image/jpeg",
                        ".jpeg": "image/jpeg",
                        ".webp": "image/webp",
                    }.get(ext, "image/png")
                    return bytes(raw), mime
        except Exception as exc:
            logger.debug(f"pypdf embedded image extraction failed on {path.name}: {exc}")
        return None

    def _call_gemini_vision(
        self,
        image_bytes: bytes,
        mime_type: str,
        page_num: int,
        filename: str,
        timeout: float = 25.0,
    ) -> Optional[str]:
        """Extract faithful Markdown text, tables, and visual descriptions from a page image."""
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key or not image_bytes:
            return None

        prompt = (
            f"Extract all readable text, tables, charts, and diagram information from page {page_num} "
            f"of document '{filename}'. Output clean Markdown: preserve tables using Markdown pipe tables, "
            "transcribe headings and labels verbatim, and briefly describe diagrams/charts using only visible "
            "details. Do not invent or extrapolate missing values."
        )
        payload = {
            "contents": [{
                "parts": [
                    {"text": prompt},
                    {
                        "inlineData": {
                            "mimeType": mime_type,
                            "data": base64.b64encode(image_bytes).decode("ascii"),
                        }
                    },
                ]
            }],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 2048},
        }
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.vision_model}:generateContent?key={api_key}"
        )
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                candidates = data.get("candidates", [])
                if candidates and "content" in candidates[0]:
                    parts = candidates[0]["content"].get("parts", [])
                    texts = [part.get("text", "").strip() for part in parts if part.get("text")]
                    combined = "\n".join(texts).strip()
                    return combined or None
        except Exception as exc:
            logger.warning(f"Gemini Vision fallback failed on {filename} page {page_num}: {exc}")
        return None

    def _extract_page_with_vlm(
        self,
        path: Path,
        pypdf_page: Any,
        page_index: int,
        filename: str,
    ) -> Optional[str]:
        rendered = self._render_pdf_page_image(path, pypdf_page, page_index)
        if not rendered:
            return None
        image_bytes, mime_type = rendered
        return self._call_gemini_vision(
            image_bytes=image_bytes,
            mime_type=mime_type,
            page_num=page_index + 1,
            filename=filename,
        )

    def _load_pdf(self, path: Path) -> LoadedDocument:
        """Extract text from PDF pages with optional Vision OCR fallback for sparse pages."""
        content = ""
        page_count = 0
        multimodal_pages: List[int] = []
        try:
            import pypdf
            reader = pypdf.PdfReader(str(path))
            page_count = len(reader.pages)
            pages = []
            use_vision = self._multimodal_enabled()
            for i, p in enumerate(reader.pages):
                page_text = p.extract_text() or ""
                if use_vision and len(page_text.strip()) < self.min_page_chars:
                    vision_text = self._extract_page_with_vlm(path, p, i, path.name)
                    if vision_text:
                        multimodal_pages.append(i + 1)
                        page_text = (
                            f"{page_text.strip()}\n\n{vision_text}"
                            if page_text.strip()
                            else vision_text
                        )
                pages.append(f"--- Page {i+1} ---\n{page_text}")
            content = "\n\n".join(pages)
            if not content.strip():
                logger.warning(f"PDF {path.name} contains no extractable text (may be scanned image/OCR required).")
        except ImportError:
            logger.warning("pypdf not installed. Install with: pip install pypdf")
            content = ""  # empty -> skipped by load_directory, never indexed
        except Exception as e:
            logger.warning(f"pypdf extraction failed for {path.name}: {e}")
            content = ""

        metadata: Dict[str, Any] = {"size_bytes": path.stat().st_size, "page_count": page_count}
        if multimodal_pages:
            metadata["multimodal_pages"] = multimodal_pages
        return LoadedDocument(
            content=content,
            source_path=str(path),
            filename=path.name,
            extension=".pdf",
            metadata=metadata,
        )

    def _load_docx(self, path: Path) -> LoadedDocument:
        """Extract text from Microsoft Word (.docx) document including tables."""
        content = ""
        try:
            import docx
            doc = docx.Document(str(path))
            paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
            table_texts = []
            for table in doc.tables:
                for row in table.rows:
                    row_text = " | ".join(cell.text.strip() for cell in row.cells)
                    if row_text.strip():
                        table_texts.append(row_text)
            content = "\n\n".join(paragraphs + table_texts)
        except ImportError:
            logger.warning("python-docx not installed. Install with: pip install python-docx")
            content = ""  # empty -> skipped by load_directory, never indexed
        except Exception as e:
            logger.warning(f"DOCX extraction failed for {path.name}: {e}")
            content = ""

        return LoadedDocument(
            content=content,
            source_path=str(path),
            filename=path.name,
            extension=".docx",
            metadata={"size_bytes": path.stat().st_size}
        )

    def _load_html(self, path: Path) -> LoadedDocument:
        """Extract clean text from HTML file, stripping script and style tags."""
        content = ""
        try:
            from bs4 import BeautifulSoup
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                soup = BeautifulSoup(f.read(), "html.parser")
                for script in soup(["script", "style", "nav", "footer"]):
                    script.decompose()
                content = soup.get_text(separator="\n\n")
        except ImportError:
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    raw = f.read()
                    # Strip basic script and style blocks
                    raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", raw, flags=re.DOTALL | re.IGNORECASE)
                    content = re.sub(r"<[^>]+>", " ", raw)
            except Exception as e:
                logger.warning(f"HTML fallback extraction failed for {path.name}: {e}")
                content = ""
        except Exception as e:
            logger.warning(f"HTML extraction failed for {path.name}: {e}")
            content = ""

        return LoadedDocument(
            content=content,
            source_path=str(path),
            filename=path.name,
            extension=path.suffix.lower(),
            metadata={"size_bytes": path.stat().st_size}
        )

    def load_directory(self, dir_path: Path | str, recursive: bool = True) -> List[LoadedDocument]:
        """Scan directory and load all supported documents."""
        folder = Path(dir_path).resolve()
        if not folder.exists() or not folder.is_dir():
            return []

        pattern = "**/*" if recursive else "*"
        documents = []
        for p in folder.glob(pattern):
            if p.is_file() and p.suffix.lower() in self.supported_extensions:
                doc = self.load_file(p)
                if doc and doc.content.strip():
                    documents.append(doc)

        return documents

class PostgreSQLConnector:
    """Ingests document records or rows directly from a company PostgreSQL table."""

    def __init__(self, connection_url: Optional[str] = None):
        self.connection_url = connection_url or os.getenv("DATABASE_URL")

    @staticmethod
    def _validate_identifier(name: str) -> str:
        """Sanitize SQL identifiers to strictly prevent SQL injection attacks."""
        if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", name):
            raise ValueError(f"Invalid SQL identifier name: {name}")
        return name

    def fetch_documents(
        self,
        table_name: str = "documents",
        text_column: str = "content",
        id_column: str = "id",
        title_column: str = "title"
    ) -> List[LoadedDocument]:
        """Fetch rows from PostgreSQL table and convert to LoadedDocument objects."""
        if not self.connection_url:
            logger.info("DATABASE_URL not configured. Skipping PostgreSQL ingestion.")
            return []

        # Validate all column and table identifiers
        safe_table = self._validate_identifier(table_name)
        safe_id = self._validate_identifier(id_column)
        safe_title = self._validate_identifier(title_column)
        safe_text = self._validate_identifier(text_column)

        docs = []
        try:
            import psycopg2
            import psycopg2.extras
            with psycopg2.connect(self.connection_url) as conn:
                with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                    query = f"SELECT {safe_id}, {safe_title}, {safe_text} FROM {safe_table} LIMIT 1000;"
                    cur.execute(query)
                    rows = cur.fetchall()
                    for r in rows:
                        doc_id = str(r[safe_id])
                        title = str(r.get(safe_title, doc_id))
                        body = str(r[safe_text])
                        if body.strip():
                            docs.append(LoadedDocument(
                                content=body,
                                source_path=f"postgres://{safe_table}/{doc_id}",
                                filename=f"pg_{safe_table}_{title}.txt",
                                extension=".pg",
                                metadata={"table": safe_table, "id": doc_id, "title": title}
                            ))
            logger.info(f"Successfully fetched {len(docs)} documents from PostgreSQL table {safe_table}.")
        except ImportError:
            logger.warning("psycopg2 not installed. Install with: pip install psycopg2-binary")
        except Exception as e:
            logger.error(f"Failed to fetch from PostgreSQL: {e}")

        return docs

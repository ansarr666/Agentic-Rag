"""Website sync: crawl one domain, keep clean Markdown copies, re-index only what changed.

Pipeline
--------
1. Discover pages from ``sitemap.xml`` (including sitemap indexes). If the sitemap is
   missing or empty, follow internal links from the start page instead.
   ``robots.txt`` is respected and requests are spaced by ``WEBSITE_CRAWL_DELAY``.
2. Each page is reduced to its main content (navigation, footers, cookie banners,
   ads and scripts removed) and converted to Markdown.
3. A SHA-256 hash of that Markdown is compared with the SQLite manifest
   (``data/website/manifest.db``):
   - unchanged hash  -> nothing is written, nothing is re-embedded
   - changed hash    -> the Markdown file is replaced; at re-index only its new
                        chunks are embedded and its old chunks disappear
   - 404/410 or gone from the site -> the page and its chunks are purged
4. The knowledge index is rebuilt from cached vectors and published with a new
   ``index_version.txt``; running workers swap it in without a restart.

``fetch_live_page(url)`` fetches a single page on demand, used by the chatbot for
time-sensitive questions or when the indexed copy is older than
``WEBSITE_LIVE_MAX_AGE_MINUTES``. Only URLs on the configured domain are allowed.

Environment variables
---------------------
WEBSITE_URL                    Start URL, e.g. https://www.example.com (unset = feature off)
WEBSITE_SYNC_INTERVAL_HOURS    Scheduled full crawl interval (default 6)
WEBSITE_MAX_PAGES              Upper bound on pages per crawl (default 300)
WEBSITE_CRAWL_DELAY            Seconds between requests (default 1.0; robots.txt Crawl-delay wins if larger)
WEBSITE_WEBHOOK_SECRET         Shared secret for POST /api/sync-url (unset = endpoint disabled)
WEBSITE_LIVE_FETCH             "true"/"false" (default true)
WEBSITE_LIVE_MAX_AGE_MINUTES   Live-fetch when the indexed copy is older than this (default 60)
"""

import gzip
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

USER_AGENT = "AgenticRAGKnowledgeBot/1.0 (+site content sync)"
MAX_PAGE_BYTES = 3 * 1024 * 1024
SKIP_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".json", ".xml",
    ".pdf", ".zip", ".rar", ".mp4", ".mp3", ".webm", ".woff", ".woff2", ".ttf", ".eot", ".txt",
)
_BOILERPLATE_TAGS = ("script", "style", "noscript", "template", "iframe", "svg", "canvas", "form",
                     "nav", "footer", "header", "aside", "button", "input", "select", "textarea")
_BOILERPLATE_ROLES = ("navigation", "banner", "contentinfo", "complementary", "search", "dialog")
_BOILERPLATE_HINT = re.compile(
    r"(^|[\s_-])(nav|navbar|menu|footer|header|cookie|consent|gdpr|banner|advert|ads?|sponsor|"
    r"sidebar|breadcrumbs?|share|social|newsletter|popup|modal|subscribe|skip-link)([\s_-]|$)", re.I)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def website_dir(root: Path) -> Path:
    return root / "data" / "website"


def website_pages_dir(root: Path) -> Path:
    return website_dir(root) / "pages"


# ── URL rules ─────────────────────────────────────────────

def normalize_url(url: str) -> str:
    """Canonical form used as the manifest key: no fragment, no query, no trailing slash."""
    parts = urllib.parse.urlsplit(url.strip())
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, "", ""))


def _host_key(netloc: str) -> str:
    host = netloc.lower().split("@")[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def is_same_site(url: str, base_url: str) -> bool:
    """True only for http(s) URLs on the configured domain (www. and bare host are the same site)."""
    try:
        u, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(base_url)
        u_port, b_port = u.port, b.port
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.netloc or _host_key(u.netloc) != _host_key(b.netloc):
        return False
    # Same port too (http/https default ports count as the same site), so other services
    # on the same host can never be reached.
    def effective(port, scheme):
        return port if port is not None else (443 if scheme == "https" else 80)
    up, bp = effective(u_port, u.scheme), effective(b_port, b.scheme)
    return up == bp or {up, bp} <= {80, 443}


def _is_page_url(url: str) -> bool:
    return not urllib.parse.urlsplit(url).path.lower().endswith(SKIP_EXTENSIONS)


# Links that are never content pages (WordPress and common CMS plumbing, archives, feeds).
_SKIP_LINK_PATH = re.compile(
    r"/(wp-admin|wp-login\.php|wp-json|xmlrpc\.php|feed|comments|tag|category|author|cart|checkout|my-account|login|"
    r"page/\d+)(/|$)", re.I)


def _worth_following(url: str) -> bool:
    return not _SKIP_LINK_PATH.search(urllib.parse.urlsplit(url).path)


# ── HTTP ──────────────────────────────────────────────────

class FetchError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class _SameSiteRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects only while they stay on the configured site."""

    def __init__(self, base_url: str):
        self.base_url = base_url

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_same_site(newurl, self.base_url):
            raise FetchError(f"redirect to another site blocked: {newurl}", status=code)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get(url: str, base_url: str, timeout: float = 15.0, max_bytes: int = MAX_PAGE_BYTES) -> Tuple[bytes, str, str]:
    """GET a same-site URL. Returns (body, content_type, final_url). Raises FetchError."""
    if not is_same_site(url, base_url):
        raise FetchError(f"URL is outside the configured site: {url}")
    opener = urllib.request.build_opener(_SameSiteRedirects(base_url))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xml;q=0.9,*/*;q=0.5"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise FetchError("page is too large")
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                body = gzip.decompress(body)
            return body, resp.headers.get("Content-Type", ""), resp.geturl()
    except FetchError:
        raise
    except urllib.error.HTTPError as e:
        raise FetchError(f"HTTP {e.code}", status=e.code)
    except Exception as e:
        raise FetchError(str(e))


def _decode(body: bytes, content_type: str) -> str:
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    for enc in ([m.group(1)] if m else []) + ["utf-8", "latin-1"]:
        try:
            return body.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


# ── HTML -> clean Markdown ────────────────────────────────

_COUNTRY_CODES = {"91": "India", "1": "USA / Canada", "971": "UAE", "44": "UK", "61": "Australia",
                  "46": "Sweden", "65": "Singapore", "49": "Germany", "966": "Saudi Arabia", "974": "Qatar"}
_PHONE_TEXT = re.compile(r"\+\d[\d\s\-().]{7,}\d")
_EMAIL_TEXT = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def _phone_label(number: str) -> str:
    digits = re.sub(r"\D", "", number)
    for size in (3, 2, 1):
        if number.strip().startswith("+") and digits[:size] in _COUNTRY_CODES:
            return f" ({_COUNTRY_CODES[digits[:size]]})"
    return ""


def contact_details_markdown(html: str) -> str:
    """Every phone number, WhatsApp link and email on the page, including the header and
    footer that html_to_markdown strips, as one clear section (taken from the page itself)."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    phones: Dict[str, str] = {}
    whatsapp: Dict[str, str] = {}
    emails: Dict[str, str] = {}

    def add_phone(store: Dict[str, str], raw: str) -> None:
        raw = urllib.parse.unquote(raw).strip()
        digits = re.sub(r"\D", "", raw)
        if 8 <= len(digits) <= 15:
            key = digits[-10:]
            # Keep the nicest spelling (with spaces/dashes) of each number.
            if key not in store or (" " in raw or "-" in raw) and " " not in store[key]:
                store[key] = raw if raw.startswith("+") or len(digits) <= 10 else "+" + digits

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        low = href.lower()
        if low.startswith("tel:"):
            add_phone(phones, href[4:])
        elif low.startswith("mailto:"):
            addr = urllib.parse.unquote(href[7:].split("?")[0]).strip()
            if _EMAIL_TEXT.fullmatch(addr):
                emails.setdefault(addr.lower(), addr)
        elif "wa.me/" in low or "whatsapp.com/send" in low:
            m = re.search(r"wa\.me/\+?(\d{8,15})", href) or re.search(r"phone=\+?(\d{8,15})", href)
            if m:
                add_phone(whatsapp, "+" + m.group(1))
    text = soup.get_text(" ")
    for m in _PHONE_TEXT.finditer(text):
        add_phone(phones, m.group(0))
    for m in _EMAIL_TEXT.finditer(text):
        emails.setdefault(m.group(0).lower(), m.group(0))

    if not (phones or whatsapp or emails):
        return ""
    lines = ["## Contact details (phone numbers, WhatsApp and email)"]
    lines += [f"- Phone{_phone_label(p)}: {p}" for p in phones.values()]
    lines += [f"- WhatsApp{_phone_label(p)}: {p}" for p in whatsapp.values()]
    lines += [f"- Email: {e}" for e in emails.values()]
    return "\n".join(lines)


def _is_contact_page(url: str, base_url: str) -> bool:
    path = urllib.parse.urlsplit(url).path.lower()
    return normalize_url(url) == normalize_url(base_url) or "contact" in path


def _contact_file(root: Path) -> Path:
    return website_dir(root) / "contact_details.json"


def save_contact_details(root: Path, url: str, details: str) -> None:
    """Remember the contact list found on one page (home or contact page) of the website."""
    path = _contact_file(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        data = {}
    if details:
        data[url] = {"details": details, "crawled_at": _now_iso()}
    else:
        data.pop(url, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_contact_details(root: Path) -> Optional[Dict[str, str]]:
    """{"text", "source_url", "crawled_at"}: the website's phone numbers, WhatsApp and email,
    merged from every page that listed them. The contact page is named as the source."""
    path = _contact_file(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return None
    if not data:
        return None
    urls = sorted(data, key=lambda u: ("contact" not in u.lower(), len(u)))
    lines, seen = ["## Contact details (phone numbers, WhatsApp and email)"], set()
    for u in urls:
        for ln in data[u]["details"].splitlines()[1:]:
            key = re.sub(r"\D", "", ln)[-10:] if ("Phone" in ln or "WhatsApp" in ln) else ln.lower()
            key = ln.split(":")[0].split(" (")[0] + key
            if key not in seen:
                seen.add(key)
                lines.append(ln)
    return {"text": "\n".join(lines), "source_url": urls[0],
            "crawled_at": max(v.get("crawled_at", "") for v in data.values())}


_CONTACT_QUESTION = re.compile(
    r"\b(phone|mobile|telephone|tel|call|contact|number|numbers|whats ?app|e-?mail|mail id|reach (you|out)|"
    r"get in touch|talk to (someone|a person|sales|your team))\b", re.I)


def is_contact_question(question: str) -> bool:
    return bool(_CONTACT_QUESTION.search(question or ""))


def html_to_markdown(html: str) -> Tuple[str, str]:
    """Return (title, markdown) containing only the page's main content."""
    from bs4 import BeautifulSoup, Comment, NavigableString, Tag

    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.get_text(" ", strip=True) if soup.title else "").strip()

    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for tag in soup.find_all(_BOILERPLATE_TAGS):
        if getattr(tag, "decomposed", False):
            continue
        # A <header>/<footer> inside the article is part of the content (title, byline).
        if tag.name in ("header", "footer") and tag.find_parent(["article", "main"]):
            continue
        tag.decompose()
    for tag in soup.find_all(attrs={"role": True}):
        if not getattr(tag, "decomposed", False) and (tag.get("role") or "").lower() in _BOILERPLATE_ROLES:
            tag.decompose()
    for tag in soup.find_all(True):
        if getattr(tag, "decomposed", False) or tag.attrs is None:  # already removed with a parent
            continue
        hint = " ".join([tag.get("id") or ""] + list(tag.get("class") or []))
        if tag.name not in ("main", "article", "body") and hint and _BOILERPLATE_HINT.search(hint):
            tag.decompose()
        elif tag.get("aria-hidden") == "true" or "display:none" in (tag.get("style") or "").replace(" ", ""):
            tag.decompose()

    main = soup.find("main") or soup.find(attrs={"role": "main"}) or soup.find("article") or soup.body or soup
    lines: List[str] = []

    def inline(node) -> str:
        if isinstance(node, NavigableString):
            return str(node)
        if not isinstance(node, Tag):
            return ""
        text = "".join(inline(c) for c in node.children)
        if node.name in ("strong", "b") and text.strip():
            return f"**{text.strip()}**"
        if node.name in ("em", "i") and text.strip():
            return f"*{text.strip()}*"
        if node.name == "code":
            return f"`{text.strip()}`"
        if node.name == "br":
            return "\n"
        return text

    def clean(text: str) -> str:
        return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\s*\n\s*", "\n", text)).strip()

    def block(node, depth: int = 0) -> None:
        if not isinstance(node, Tag):
            if isinstance(node, NavigableString) and node.strip():
                lines.append(clean(str(node)))
            return
        name = node.name
        if re.fullmatch(r"h[1-6]", name or ""):
            text = clean(inline(node))
            if text:
                lines.append(f"{'#' * int(name[1])} {text}")
        elif name == "p":
            text = clean(inline(node))
            if text:
                lines.append(text)
        elif name in ("ul", "ol"):
            for i, li in enumerate(node.find_all("li", recursive=False), start=1):
                text = clean(inline(li))
                if text:
                    lines.append(f"{'  ' * depth}{f'{i}.' if name == 'ol' else '-'} {text}")
        elif name == "pre":
            lines.append("```\n" + node.get_text().strip("\n") + "\n```")
        elif name == "blockquote":
            text = clean(inline(node))
            if text:
                lines.append("> " + text.replace("\n", "\n> "))
        elif name == "table":
            for r_i, row in enumerate(node.find_all("tr")):
                cells = [clean(c.get_text(" ")) for c in row.find_all(["th", "td"])]
                if any(cells):
                    lines.append("| " + " | ".join(cells) + " |")
                    if r_i == 0:
                        lines.append("|" + " --- |" * len(cells))
        else:
            has_block_child = any(isinstance(c, Tag) and c.name in (
                "p", "div", "section", "ul", "ol", "table", "pre", "blockquote", "article",
                "h1", "h2", "h3", "h4", "h5", "h6", "main", "li", "dl") for c in node.children)
            if has_block_child:
                for c in node.children:
                    block(c, depth + (1 if name == "li" else 0))
            else:
                text = clean(inline(node))
                if text:
                    lines.append(text)

    block(main)
    out, seen = [], set()
    for ln in lines:
        key = ln.strip().lower()
        if key and not (len(key) < 120 and key in seen):  # drop repeated short lines (menus, CTAs)
            out.append(ln)
            seen.add(key)
    return title, "\n\n".join(out).strip()


def extract_links(html: str, page_url: str, base_url: str) -> List[str]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        absolute = urllib.parse.urljoin(page_url, href)
        if is_same_site(absolute, base_url) and _is_page_url(absolute):
            links.append(normalize_url(absolute))
    return links


def canonical_url(html: str, page_url: str, base_url: str) -> Optional[str]:
    """The page's <link rel="canonical"> target, normalized, if it is on the same site."""
    m = re.search(r"<link\b[^>]*\brel=[\"']?canonical\b[^>]*>", html, re.I)
    if not m:
        return None
    href = re.search(r"\bhref=[\"']([^\"']+)[\"']", m.group(0), re.I)
    if not href:
        return None
    absolute = urllib.parse.urljoin(page_url, href.group(1).strip())
    return normalize_url(absolute) if is_same_site(absolute, base_url) else None


def content_hash(markdown: str) -> str:
    return hashlib.sha256(markdown.encode("utf-8")).hexdigest()


# ── Manifest (SQLite) ─────────────────────────────────────

class WebsiteManifest:
    """url -> content_hash, last_updated, last_crawled_at, local file, title, chunk_ids."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self._conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS pages (
                url TEXT PRIMARY KEY,
                content_hash TEXT NOT NULL,
                title TEXT,
                local_file TEXT NOT NULL,
                last_updated TEXT NOT NULL,
                last_crawled_at TEXT NOT NULL,
                chunk_ids TEXT NOT NULL DEFAULT '[]'
            )""")

    def _conn(self):
        conn = sqlite3.connect(str(self.path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def get(self, url: str) -> Optional[Dict[str, Any]]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM pages WHERE url = ?", (url,)).fetchone()
        return dict(row) if row else None

    def all(self) -> Dict[str, Dict[str, Any]]:
        with self._conn() as c:
            return {r["url"]: dict(r) for r in c.execute("SELECT * FROM pages")}

    def upsert(self, url: str, hash_: str, title: str, local_file: str, updated: bool) -> None:
        now = _now_iso()
        with self._conn() as c:
            if updated:
                c.execute("""INSERT INTO pages (url, content_hash, title, local_file, last_updated, last_crawled_at)
                             VALUES (?, ?, ?, ?, ?, ?)
                             ON CONFLICT(url) DO UPDATE SET content_hash=excluded.content_hash, title=excluded.title,
                               local_file=excluded.local_file, last_updated=excluded.last_updated,
                               last_crawled_at=excluded.last_crawled_at""",
                          (url, hash_, title, local_file, now, now))
            else:
                c.execute("UPDATE pages SET last_crawled_at = ? WHERE url = ?", (now, url))

    def delete(self, url: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM pages WHERE url = ?", (url,))

    def set_chunk_ids(self, by_local_file: Dict[str, List[str]]) -> None:
        import json
        with self._conn() as c:
            for row in c.execute("SELECT url, local_file FROM pages").fetchall():
                c.execute("UPDATE pages SET chunk_ids = ? WHERE url = ?",
                          (json.dumps(by_local_file.get(row["local_file"], [])), row["url"]))

    def by_local_file(self) -> Dict[str, Dict[str, Any]]:
        return {r["local_file"]: r for r in self.all().values()}


def website_page_metadata(root: Path) -> Dict[str, Dict[str, Any]]:
    """local filename -> {source_url, title, last_crawled_at}; used while indexing."""
    path = website_dir(root) / "manifest.db"
    if not path.exists():
        return {}
    try:
        return {f: {"source_url": r["url"], "title": r.get("title") or r["url"],
                    "last_crawled_at": r["last_crawled_at"], "last_updated": r["last_updated"]}
                for f, r in WebsiteManifest(path).by_local_file().items()}
    except sqlite3.Error as e:
        logger.warning("Could not read website manifest: %s", e)
        return {}


# ── Crawler + sync ────────────────────────────────────────

@dataclass
class WebsiteSyncResult:
    configured: bool
    discovered: int = 0
    added: List[str] = field(default_factory=list)
    updated: List[str] = field(default_factory=list)
    unchanged: int = 0
    removed: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added or self.updated or self.removed)


class WebsiteSync:
    def __init__(self, root: Path, base_url: str, max_pages: int = 300, delay: float = 1.0,
                 follow_links: bool = True):
        if not is_same_site(base_url, base_url):
            raise ValueError("WEBSITE_URL must be an absolute http(s) URL.")
        self.root = root
        self.base_url = base_url.rstrip("/") + "/"
        self.max_pages = max_pages
        self.follow_links = follow_links
        self.pages_dir = website_pages_dir(root)
        self.pages_dir.mkdir(parents=True, exist_ok=True)
        self.manifest = WebsiteManifest(website_dir(root) / "manifest.db")
        self.robots = urllib.robotparser.RobotFileParser()
        self._robots_loaded = False
        self.delay = delay
        self._last_request = 0.0

    @classmethod
    def from_env(cls, root: Path) -> Optional["WebsiteSync"]:
        url = os.getenv("WEBSITE_URL", "").strip()
        if not url:
            return None
        return cls(root, url,
                   max_pages=int(os.getenv("WEBSITE_MAX_PAGES") or "300"),
                   delay=float(os.getenv("WEBSITE_CRAWL_DELAY") or "1.0"),
                   follow_links=os.getenv("WEBSITE_FOLLOW_LINKS", "true").lower() not in ("false", "0", "no"))

    # politeness
    def _load_robots(self) -> None:
        if self._robots_loaded:
            return
        self._robots_loaded = True
        try:
            body, ctype, _ = http_get(urllib.parse.urljoin(self.base_url, "/robots.txt"), self.base_url, timeout=10)
            self.robots.parse(_decode(body, ctype).splitlines())
            crawl_delay = self.robots.crawl_delay(USER_AGENT)
            if crawl_delay:
                self.delay = max(self.delay, float(crawl_delay))
        except FetchError:
            self.robots.parse([])  # no robots.txt -> everything allowed

    def allowed(self, url: str) -> bool:
        self._load_robots()
        return self.robots.can_fetch(USER_AGENT, url)

    def _polite_get(self, url: str, timeout: float = 15.0) -> Tuple[bytes, str, str]:
        wait = self.delay - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        try:
            return http_get(url, self.base_url, timeout=timeout)
        finally:
            self._last_request = time.monotonic()

    # discovery
    def _sitemap_urls(self) -> List[str]:
        self._load_robots()
        candidates = list(self.robots.site_maps() or []) + [urllib.parse.urljoin(self.base_url, "/sitemap.xml")]
        pending, seen, urls = [c for c in candidates if is_same_site(c, self.base_url)], set(), []
        while pending and len(seen) < 50:
            sm = pending.pop(0)
            if sm in seen:
                continue
            seen.add(sm)
            try:
                body, _, _ = self._polite_get(sm)
                if sm.endswith(".gz") or body[:2] == b"\x1f\x8b":
                    body = gzip.decompress(body)
                tree = ET.fromstring(body)
            except (FetchError, ET.ParseError, OSError) as e:
                logger.info("Sitemap %s not usable: %s", sm, e)
                continue
            for loc in tree.iter():
                if not loc.tag.endswith("loc") or not (loc.text or "").strip():
                    continue
                link = loc.text.strip()
                if not is_same_site(link, self.base_url):
                    continue
                if tree.tag.endswith("sitemapindex"):
                    pending.append(link)
                elif _is_page_url(link):
                    urls.append(normalize_url(link))
        return list(dict.fromkeys(urls))

    def discover(self) -> Tuple[List[str], Dict[str, Tuple[str, str]]]:
        """Return (page urls, already-fetched pages {url: (title, markdown)})."""
        urls = [u for u in self._sitemap_urls() if self.allowed(u)][: self.max_pages]
        if urls:
            return urls, {}

        # Fallback: breadth-first link discovery from the start page.
        start = normalize_url(self.base_url)
        queue, seen, found, fetched = [start], {start}, [], {}
        while queue and len(found) < self.max_pages:
            url = queue.pop(0)
            if not self.allowed(url):
                continue
            try:
                body, ctype, final = self._polite_get(url)
            except FetchError:
                continue
            if "html" not in ctype.lower():
                continue
            html = _decode(body, ctype)
            found.append(url)
            fetched[url] = html_to_markdown(html)
            for link in extract_links(html, final, self.base_url):
                if link not in seen:
                    seen.add(link)
                    queue.append(link)
        return found, fetched

    # per page
    def _local_file(self, url: str) -> str:
        return hashlib.sha1(url.encode("utf-8")).hexdigest()[:20] + ".md"

    def _store(self, url: str, title: str, markdown: str, result: WebsiteSyncResult) -> None:
        if len(markdown) < 50:  # empty shells (redirect pages, JS-only pages) are not worth indexing
            self._remove(url, result, reason=None)
            return
        h = content_hash(markdown)
        old = self.manifest.get(url)
        local = self._local_file(url)
        path = self.pages_dir / local
        if old and old["content_hash"] == h and path.exists():
            self.manifest.upsert(url, h, title, local, updated=False)
            result.unchanged += 1
            return
        header = f"# {title}\n\nSource: {url}\n\n" if title else f"Source: {url}\n\n"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(header + markdown + "\n", encoding="utf-8")
        os.replace(tmp, path)
        self.manifest.upsert(url, h, title, local, updated=True)
        (result.updated if old else result.added).append(url)

    def _remove(self, url: str, result: WebsiteSyncResult, reason: Optional[str] = "gone") -> None:
        old = self.manifest.get(url)
        if not old:
            return
        stale = self.pages_dir / old["local_file"]
        if stale.is_file():
            stale.unlink()
        self.manifest.delete(url)
        result.removed.append(url)

    def _fetch_and_store(self, url: str, result: WebsiteSyncResult, quiet: bool = False,
                         purge_gone: bool = True,
                         seen_hashes: Optional[Dict[str, str]] = None) -> Tuple[str, Optional[Tuple[str, str]]]:
        """Fetch one page and update its stored copy.

        Returns (status, (html, final_url) or None); status is "ok", "gone" (404/410; purged now
        unless purge_gone is False, then the caller decides),
        "skip" (not HTML / blocked / off-site) or "error" (temporary failure, kept as is).
        """
        if not is_same_site(url, self.base_url):
            result.errors.append(f"{url}: outside the configured site")
            return "skip", None
        if not self.allowed(url):
            if not quiet:
                result.errors.append(f"{url}: blocked by robots.txt")
            return "skip", None
        try:
            body, ctype, final = self._polite_get(url)
        except FetchError as e:
            if e.status in (404, 410):
                if purge_gone:
                    self._remove(url, result)
                return "gone", None
            result.errors.append(f"{url}: {e}")
            return "error", None
        if "html" not in ctype.lower():
            if not quiet:
                result.errors.append(f"{url}: not an HTML page")
            return "skip", None
        html = _decode(body, ctype)
        title, markdown = html_to_markdown(html)
        if _is_contact_page(url, self.base_url):
            save_contact_details(self.root, url, contact_details_markdown(html))
        if seen_hashes is not None:
            # The page names another address as the real one (old /travel.html -> /travel):
            # read its links, but store only the real page.
            canonical = canonical_url(html, final, self.base_url)
            if canonical and canonical != url and _worth_following(canonical):
                return "duplicate", (html, final)
            # Same text under another address: read its links, store it once.
            h = content_hash(markdown)
            if h in seen_hashes:
                return "duplicate", (html, final)
            seen_hashes[h] = url
        self._store(url, title, markdown, result)
        return "ok", (html, final)

    def sync_page(self, url: str, result: Optional[WebsiteSyncResult] = None) -> WebsiteSyncResult:
        """Fetch one page and update its stored copy (used by the webhook)."""
        result = result or WebsiteSyncResult(configured=True, discovered=1)
        self._fetch_and_store(normalize_url(url), result)
        return result

    def sync_all(self) -> WebsiteSyncResult:
        """Crawl the sitemap pages and the start page, following internal links on every page
        read, so pages missing from (or misspelled in) the sitemap are still found."""
        result = WebsiteSyncResult(configured=True)
        start = normalize_url(self.base_url)
        sitemap = [u for u in self._sitemap_urls() if self.allowed(u)]
        queue = list(dict.fromkeys([start] + sitemap))
        seen = set(queue)
        ok: List[str] = []
        keep = set()  # temporary failures: keep their old copy
        seen_hashes: Dict[str, str] = {}
        fetched = 0
        while queue and len(ok) < self.max_pages and fetched < self.max_pages * 2:
            url = queue.pop(0)
            fetched += 1
            # 404s are purged below, and only if the crawl found working pages at all.
            status, page = self._fetch_and_store(url, result, quiet=url not in sitemap,
                                                 purge_gone=False, seen_hashes=seen_hashes)
            if status == "error":
                keep.add(url)
            if status not in ("ok", "duplicate"):
                continue
            if status == "ok":
                ok.append(url)
            html, final = page
            if status == "duplicate":
                canonical = canonical_url(html, final, self.base_url)
                if canonical and canonical not in seen and self.allowed(canonical):
                    seen.add(canonical)
                    queue.append(canonical)
            if self.follow_links:
                for link in extract_links(html, final, self.base_url):
                    if link not in seen and _worth_following(link):
                        seen.add(link)
                        queue.append(link)
        keep.update(queue)  # hit WEBSITE_MAX_PAGES: pages not visited this run stay as they are

        result.discovered = len(ok)
        if not ok:
            # Never purge everything because the site was unreachable for one run.
            result.errors.append("No pages discovered (site down, blocked, or empty); nothing was removed.")
            return result

        current = set(ok) | keep
        for url in list(self.manifest.all()):
            if url not in current:
                self._remove(url, result)

        known = {r["local_file"] for r in self.manifest.all().values()}
        for p in self.pages_dir.iterdir():
            if p.is_file() and p.name not in known and not p.name.endswith(".tmp"):
                p.unlink()
        return result


# ── Live fetch (chat fallback) ────────────────────────────

_live_cache: Dict[str, Tuple[float, str]] = {}
_live_lock = threading.Lock()
_LIVE_TTL = 300.0

TIME_SENSITIVE = re.compile(
    r"\b(price|prices|pricing|cost|costs|rate|rates|fee|fees|quote|offer|offers|discount|deal|"
    r"today|tonight|now|currently|current|latest|new|newest|recent|this (week|month|year)|"
    r"announcement|announced|news|status|available|availability|opening|hours|deadline|event|events)\b", re.I)


def live_fetch_enabled() -> bool:
    return bool(os.getenv("WEBSITE_URL", "").strip()) and \
        os.getenv("WEBSITE_LIVE_FETCH", "true").lower() not in ("false", "0", "no")


def is_time_sensitive(question: str) -> bool:
    return bool(TIME_SENSITIVE.search(question or ""))


def is_stale(last_crawled_at: Optional[str]) -> bool:
    max_age = float(os.getenv("WEBSITE_LIVE_MAX_AGE_MINUTES") or "60") * 60.0
    if not last_crawled_at:
        return True
    try:
        crawled = datetime.fromisoformat(last_crawled_at)
    except ValueError:
        return True
    if crawled.tzinfo is None:
        crawled = crawled.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - crawled).total_seconds() > max_age


def fetch_live_page(url: str, timeout: float = 4.0) -> Optional[str]:
    """Current Markdown of one page on the configured site, or None. Cached for 5 minutes."""
    base = os.getenv("WEBSITE_URL", "").strip()
    if not base or not is_same_site(url, base):
        return None
    key = normalize_url(url)
    now = time.monotonic()
    with _live_lock:
        hit = _live_cache.get(key)
        if hit and now - hit[0] < _LIVE_TTL:
            return hit[1]
    try:
        body, ctype, _ = http_get(key, base, timeout=timeout)
        if "html" not in ctype.lower():
            return None
        title, markdown = html_to_markdown(_decode(body, ctype))
    except (FetchError, Exception) as e:
        logger.info("Live fetch failed for %s: %s", key, e)
        return None
    text = (f"# {title}\n\n" if title else "") + markdown
    with _live_lock:
        if len(_live_cache) > 200:
            _live_cache.clear()
        _live_cache[key] = (now, text)
    return text

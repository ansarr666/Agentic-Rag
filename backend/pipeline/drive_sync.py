"""Google Drive folder sync and incremental re-indexing.

How it works
------------
1. A Google service account reads ONE Drive folder (and its subfolders).
   Share that folder with the service account's email address ("Viewer" is enough).
2. Each sync compares the folder with ``data/drive/manifest.json`` and downloads
   only new or changed files into ``data/drive/files/``. Files removed from Drive
   are removed locally too.
3. If anything changed (in Drive or in ``data/public``), the knowledge index is
   rebuilt. Embeddings are cached per chunk, so only new text is embedded.
4. A new ``data/indices/index_version.txt`` is written last. The running app
   watches that file and swaps in the new index without restarting.

Everything in the Drive folder is visible to website visitors. Put only
public-safe documents there.

Environment variables
---------------------
GOOGLE_SERVICE_ACCOUNT_FILE   Path to the service account JSON key file.
DRIVE_FOLDER_ID               ID of the Drive folder (the last part of its URL).
DRIVE_SYNC_INTERVAL_MINUTES   How often the app syncs (default 15).
DRIVE_MAX_FILE_MB             Skip Drive files larger than this (default 25).
"""

import json
import logging
import os
import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)

DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
FOLDER_MIME = "application/vnd.google-apps.folder"

# Google-native files are exported; other files are downloaded as they are.
EXPORT_TYPES = {
    "application/vnd.google-apps.document": ("text/plain", ".txt"),
    "application/vnd.google-apps.presentation": ("text/plain", ".txt"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".txt"),
}
DOWNLOAD_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".html", ".htm"}

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{5,200}$")


def drive_dir(root: Path) -> Path:
    return root / "data" / "drive"


def drive_files_dir(root: Path) -> Path:
    return drive_dir(root) / "files"


def index_version_file(root: Path, config: Dict[str, Any]) -> Path:
    indices = config.get("paths", {}).get("indices_dir", "data/indices")
    return root / indices / "index_version.txt"


def read_index_version(root: Path, config: Dict[str, Any]) -> str:
    try:
        return index_version_file(root, config).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def write_index_version(root: Path, config: Dict[str, Any]) -> str:
    version = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    _atomic_write_text(index_version_file(root, config), version)
    return version


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _try_lock(handle) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


@contextmanager
def sync_lock(root: Path, name: str = "index", wait_seconds: float = 0.0) -> Iterator[bool]:
    """Cross-process lock (one per name). Yields True if this process holds it.

    Names in use: "drive" (Drive download), "website" (crawl), "index" (rebuild).
    """
    lock_path = root / "data" / "locks" / f"{name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+")
    acquired = False
    try:
        deadline = time.monotonic() + wait_seconds
        while True:
            acquired = _try_lock(handle)
            if acquired or time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        yield acquired
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


@dataclass
class DriveSyncResult:
    configured: bool
    added: List[str] = field(default_factory=list)
    updated: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    total_files: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.added or self.updated or self.removed)


class DriveFolderSync:
    """Mirror one Google Drive folder into data/drive/files using a service account."""

    def __init__(self, root: Path, credentials_file: str, folder_id: str, max_file_mb: float = 25.0):
        if not _ID_RE.match(folder_id or ""):
            raise ValueError("DRIVE_FOLDER_ID is not a valid Google Drive folder ID.")
        cred_path = Path(credentials_file)
        if not cred_path.is_absolute():
            cred_path = root / cred_path
        if not cred_path.exists():
            raise FileNotFoundError(f"Service account key file not found: {cred_path}")

        from google.oauth2 import service_account
        self._credentials = service_account.Credentials.from_service_account_file(
            str(cred_path), scopes=DRIVE_SCOPES
        )
        self.root = root
        self.folder_id = folder_id
        self.max_bytes = int(max_file_mb * 1024 * 1024)
        self.files_dir = drive_files_dir(root)
        self.manifest_path = drive_dir(root) / "manifest.json"

    @classmethod
    def from_env(cls, root: Path) -> Optional["DriveFolderSync"]:
        creds = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
        folder = os.getenv("DRIVE_FOLDER_ID", "").strip()
        if not creds or not folder:
            return None
        max_mb = float(os.getenv("DRIVE_MAX_FILE_MB") or "25")
        return cls(root, creds, folder, max_file_mb=max_mb)

    # ── HTTP helpers ──────────────────────────────────────

    def _token(self) -> str:
        if not self._credentials.valid:
            from google.auth.transport.urllib3 import Request
            import urllib3
            self._credentials.refresh(Request(urllib3.PoolManager()))
        return self._credentials.token

    def _get(self, url: str, timeout: float = 30.0) -> bytes:
        import urllib.request
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._token()}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(self.max_bytes + 1)
        if len(data) > self.max_bytes:
            raise ValueError("file is larger than DRIVE_MAX_FILE_MB")
        return data

    def _list_children(self, folder_id: str) -> List[Dict[str, Any]]:
        import urllib.parse
        items: List[Dict[str, Any]] = []
        page_token = None
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": "nextPageToken, files(id, name, mimeType, modifiedTime, md5Checksum, size)",
                "pageSize": "1000",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            data = json.loads(self._get(f"{DRIVE_API}/files?{urllib.parse.urlencode(params)}"))
            items.extend(data.get("files", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                return items

    def list_files(self) -> List[Dict[str, Any]]:
        """All files under the folder, including subfolders. Raises on any API error."""
        files, pending, seen = [], [self.folder_id], set()
        while pending:
            fid = pending.pop()
            if fid in seen:
                continue
            seen.add(fid)
            for item in self._list_children(fid):
                if item.get("mimeType") == FOLDER_MIME:
                    if _ID_RE.match(item.get("id", "")):
                        pending.append(item["id"])
                else:
                    files.append(item)
        return files

    # ── Sync ──────────────────────────────────────────────

    @staticmethod
    def _local_extension(item: Dict[str, Any]) -> Optional[str]:
        mime = item.get("mimeType", "")
        if mime in EXPORT_TYPES:
            return EXPORT_TYPES[mime][1]
        ext = Path(item.get("name", "")).suffix.lower()
        return ext if ext in DOWNLOAD_EXTENSIONS else None

    def _download(self, item: Dict[str, Any]) -> bytes:
        mime = item.get("mimeType", "")
        if mime in EXPORT_TYPES:
            import urllib.parse
            export_mime = urllib.parse.quote(EXPORT_TYPES[mime][0], safe="")
            return self._get(f"{DRIVE_API}/files/{item['id']}/export?mimeType={export_mime}", timeout=60)
        return self._get(f"{DRIVE_API}/files/{item['id']}?alt=media&supportsAllDrives=true", timeout=60)

    def _load_manifest(self) -> Dict[str, Dict[str, Any]]:
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def sync(self) -> DriveSyncResult:
        result = DriveSyncResult(configured=True)
        manifest = self._load_manifest()
        self.files_dir.mkdir(parents=True, exist_ok=True)

        # If listing fails, stop here: never delete local files because of a network error.
        remote = self.list_files()
        new_manifest: Dict[str, Dict[str, Any]] = {}

        for item in remote:
            fid, name = item.get("id", ""), item.get("name", "")
            ext = self._local_extension(item)
            if not _ID_RE.match(fid) or not ext:
                result.skipped.append(f"{name} (unsupported type)")
                continue
            size = int(item.get("size") or 0)
            if size > self.max_bytes:
                result.skipped.append(f"{name} (too large)")
                continue

            version = f"{item.get('modifiedTime', '')}|{item.get('md5Checksum', '')}"
            local_path = self.files_dir / f"{fid}{ext}"
            old = manifest.get(fid)
            if old and old.get("version") == version and local_path.exists():
                new_manifest[fid] = old
                continue

            try:
                data = self._download(item)
            except Exception as e:  # keep the previous copy if a download fails
                result.errors.append(f"{name}: {e}")
                if old and local_path.exists():
                    new_manifest[fid] = old
                continue

            _atomic_write_bytes(local_path, data)
            new_manifest[fid] = {"name": name, "mimeType": item.get("mimeType", ""),
                                 "version": version, "local": local_path.name}
            (result.updated if old else result.added).append(name)

        for fid, old in manifest.items():
            if fid not in new_manifest:
                stale = self.files_dir / old.get("local", "")
                if old.get("local") and stale.is_file():
                    stale.unlink()
                result.removed.append(old.get("name", fid))

        # Drop any stray file that the manifest does not know about.
        known = {m["local"] for m in new_manifest.values()}
        for p in self.files_dir.iterdir():
            if p.is_file() and p.name not in known and not p.name.endswith(".tmp"):
                p.unlink()

        _atomic_write_text(self.manifest_path, json.dumps(new_manifest, indent=2, ensure_ascii=False))
        result.total_files = len(new_manifest)
        return result


def drive_display_names(root: Path) -> Dict[str, str]:
    """Map local mirror filenames to their original Drive names (for citations)."""
    try:
        manifest = json.loads((drive_dir(root) / "manifest.json").read_text(encoding="utf-8"))
        return {m["local"]: m["name"] for m in manifest.values() if "local" in m and "name" in m}
    except (OSError, json.JSONDecodeError, TypeError):
        return {}


def _local_sources_fingerprint(root: Path, config: Dict[str, Any]) -> str:
    """Cheap fingerprint of every file the index is built from (path, size, mtime)."""
    paths_cfg = config.get("paths", {})
    knowledge = config.get("knowledge", {})
    dirs = [
        root / knowledge.get("public_dir", "data/public"),
        root / paths_cfg.get("raw_data_dir", "data/raw"),
        root / paths_cfg.get("documents_dir", "documents"),
        drive_files_dir(root),
        root / "data" / "website" / "pages",
    ]
    parts = []
    for d in dirs:
        if d.is_dir():
            for p in sorted(d.rglob("*")):
                if p.is_file() and not p.name.endswith(".tmp"):
                    st = p.stat()
                    parts.append(f"{p.relative_to(root).as_posix()}|{st.st_size}|{int(st.st_mtime)}")
    return "\n".join(parts)


def reindex_if_changed(config: Dict[str, Any], root: Path, embedder=None, force: bool = False) -> Dict[str, Any]:
    """Rebuild the knowledge index only if any source file changed (or force/missing index).

    Waits up to two minutes for another rebuild to finish instead of skipping, so a
    webhook-triggered page update is never lost.
    """
    with sync_lock(root, "index", wait_seconds=120) as acquired:
        if not acquired:
            return {"status": "busy"}

        fingerprint = _local_sources_fingerprint(root, config)
        fp_path = drive_dir(root) / "sources_fingerprint.txt"
        try:
            previous = fp_path.read_text(encoding="utf-8")
        except OSError:
            previous = None
        if not (force or not read_index_version(root, config) or fingerprint != previous):
            return {"status": "unchanged"}

        from pipeline import IngestionPipeline
        summary = IngestionPipeline(config, project_root=root, embedder=embedder).run()
        _atomic_write_text(fp_path, fingerprint)
        version = write_index_version(root, config)

        try:  # record which chunks belong to each website page
            from .website_sync import WebsiteManifest, website_dir
            manifest_path = website_dir(root) / "manifest.db"
            if manifest_path.exists():
                WebsiteManifest(manifest_path).set_chunk_ids(summary.doc_chunk_ids)
        except Exception as e:
            logger.warning("Could not record website chunk ids: %s", e)

        logger.info("Knowledge index rebuilt: %s documents, %s chunks (version %s).",
                    summary.total_documents, summary.total_chunks, version)
        return {"status": "reindexed", "version": version,
                "documents": summary.total_documents, "chunks": summary.total_chunks}


def sync_and_reindex(config: Dict[str, Any], root: Path, embedder=None, force: bool = False,
                     website: bool = False) -> Dict[str, Any]:
    """Sync Drive (if configured), optionally crawl the website, then rebuild if anything changed.

    Safe to call from several processes: each step has its own lock and a step that is
    already running elsewhere is skipped.
    """
    drive_result = DriveSyncResult(configured=False)
    with sync_lock(root, "drive") as acquired:
        if acquired:
            try:
                syncer = DriveFolderSync.from_env(root)
                if syncer:
                    drive_result = syncer.sync()
            except Exception as e:
                logger.error("Google Drive sync failed: %s", e)
                drive_result.errors.append(str(e))

    site: Dict[str, Any] = {"configured": False}
    if website:
        from .website_sync import WebsiteSync
        with sync_lock(root, "website") as acquired:
            if not acquired:
                site = {"configured": True, "status": "busy"}
            else:
                try:
                    crawler = WebsiteSync.from_env(root)
                    if crawler:
                        site = asdict(crawler.sync_all())
                except Exception as e:
                    logger.error("Website sync failed: %s", e)
                    site = {"configured": True, "errors": [str(e)]}

    result = reindex_if_changed(config, root, embedder=embedder, force=force)
    result["drive"] = asdict(drive_result)
    result["website"] = site
    return result


def sync_single_url(config: Dict[str, Any], root: Path, url: str, embedder=None) -> Dict[str, Any]:
    """Re-fetch one website page and re-index it (webhook path). Takes seconds, not minutes."""
    from .website_sync import WebsiteSync
    crawler = WebsiteSync.from_env(root)
    if not crawler:
        return {"status": "error", "error": "WEBSITE_URL is not configured."}
    crawler.delay = 0.0  # a single on-demand request does not need crawl spacing
    with sync_lock(root, "website", wait_seconds=30) as acquired:
        if not acquired:
            return {"status": "busy", "error": "A full website crawl is running; try again shortly."}
        page = crawler.sync_page(url)
    result = reindex_if_changed(config, root, embedder=embedder) if page.changed else {"status": "unchanged"}
    result["page"] = asdict(page)
    return result

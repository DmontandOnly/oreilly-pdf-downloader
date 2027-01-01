#!/usr/bin/env python3
"""Optimized O'Reilly book-to-PDF exporter for personal, offline study.

Improvements over basic sequential exporting:
- Parallel headless Chrome rendering with reusable browser workers
- Resumable chapter cache (survives crashes, network blips, and Ctrl+C)
- Multi-format cookie auto-detection (JSON dict, Cookie-Editor array, Netscape, raw header)
- Up-front cookie validation and helpful error diagnostics
- Clean print CSS layout fixes (centering, margins, code wrapping, page breaks)
- PDF bookmarks (outline/TOC), document metadata, and cross-chapter link resolution
- Book ID extraction from full O'Reilly URLs and batch-file support
- Retry with exponential backoff for transient API and rendering errors

Inspired by cruzlorite/oreilly2pdf (MIT). See README.md and DISCLAIMER.md.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urlparse

import requests
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject, TextStringObject
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE_URL = "https://learning.oreilly.com"
API_V2 = f"{BASE_URL}/api/v2"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_COOKIE_CANDIDATES = (
    "cookies.json",
    "Cookies.JSON",
    "Cookies.json",
    "cookies.txt",
    "Cookies.txt",
)
PAGE_SIZES = {
    "letter": "8.5in 11in",
    "a4": "210mm 297mm",
    "legal": "8.5in 14in",
}
WINDOWS_INVALID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
PLACEHOLDER_MARKERS = ("PASTE_YOUR_", "YOUR_COOKIE", "REPLACE_WITH_")


class DownloaderError(RuntimeError):
    """User-facing error with an actionable message."""


@dataclass(frozen=True)
class Chapter:
    """Single content file in a book spine."""

    ourn: str
    title: str
    reference_id: str
    filename: str
    url: str

    @classmethod
    def from_spine_entry(cls, entry: dict, book_id: str) -> Chapter:
        reference_id: str = entry["reference_id"]
        if "-/" in reference_id:
            filename = reference_id.split("-/", maxsplit=1)[1]
        else:
            filename = reference_id.lstrip("/")
        content_url = f"{BASE_URL}/library/view/-/{book_id}/{filename}"
        title = (entry.get("title") or filename).strip()
        return cls(
            ourn=entry.get("ourn", ""),
            title=title,
            reference_id=reference_id,
            filename=filename,
            url=content_url,
        )


@dataclass(frozen=True)
class BookMeta:
    """Metadata and ordered spine for a book."""

    book_id: str
    title: str
    authors: tuple[str, ...]
    chapters: tuple[Chapter, ...]


@dataclass(frozen=True)
class MergeStats:
    """Summary statistics from merging chapter PDFs."""

    page_count: int
    bookmark_count: int
    links_resolved: int
    file_size_bytes: int


@dataclass
class RenderStats:
    """Thread-safe progress and outcome counters for chapter rendering."""

    total: int
    completed: int = 0
    cached: int = 0
    rendered: int = 0
    retries: int = 0
    failures: list[tuple[int, str, str]] = field(default_factory=list)
    cancelled: bool = False
    start_time: float = field(default_factory=time.monotonic)


# ---------------------------------------------------------------------------
# Input & path helpers
# ---------------------------------------------------------------------------


def extract_book_id(raw: str) -> str:
    """Extract an O'Reilly book ID / ISBN from a raw ID or full URL."""
    value = raw.strip()
    if not value:
        raise DownloaderError("Book ID or URL cannot be empty.")

    # Direct URN: urn:orm:book:9781787785144
    urn_match = re.search(r"urn:orm:book:([A-Za-z0-9-]+)", value, re.IGNORECASE)
    if urn_match:
        return urn_match.group(1).replace("-", "")

    # URL formats:
    # - https://learning.oreilly.com/library/view/some-title/9781787785144/ch01.html
    # - https://learning.oreilly.com/api/v2/epubs/urn:orm:book:9781787785144/
    if value.startswith(("http://", "https://")):
        parsed = urlparse(value)
        path_parts = [p for p in parsed.path.split("/") if p]
        for idx, part in enumerate(path_parts):
            if part == "view" and idx + 2 < len(path_parts):
                candidate = path_parts[idx + 2].replace("-", "")
                if re.fullmatch(r"\d{10,13}X?", candidate, re.IGNORECASE):
                    return candidate
        # Fallback: first 10- or 13-digit segment in path
        for part in path_parts:
            candidate = part.replace("-", "")
            if re.fullmatch(r"\d{10,13}X?", candidate, re.IGNORECASE):
                return candidate
        raise DownloaderError(
            f"Could not extract a book ID from URL: {value}\n"
            "Expected a URL like https://learning.oreilly.com/library/view/<slug>/<ISBN>/"
        )

    cleaned = value.replace("-", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9]{6,20}", cleaned):
        raise DownloaderError(
            f"Invalid book ID: {raw!r}. Enter an ISBN (e.g. 9781787785144) or O'Reilly URL."
        )
    return cleaned


def sanitize_filename(name: str, *, fallback: str = "book", max_length: int = 120) -> str:
    """Convert an arbitrary book title into a safe cross-platform filename."""
    cleaned = WINDOWS_INVALID_CHARS.sub(" - ", name)
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"(?:\s*-\s*){2,}", " - ", cleaned)
    cleaned = cleaned.strip(" .-")
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip(" .-")
    if not cleaned or cleaned.upper() in WINDOWS_RESERVED_NAMES:
        cleaned = fallback
    return cleaned


def format_bytes(num_bytes: int) -> str:
    """Format a byte count into a human-readable string."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


def format_duration(seconds: float) -> str:
    """Format elapsed seconds into mm:ss or hh:mm:ss."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours:
        return f"{hours:d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def is_valid_pdf(path: Path) -> bool:
    """Quick structural validity check for a cached chapter PDF."""
    try:
        if not path.is_file() or path.stat().st_size < 100:
            return False
        with path.open("rb") as fh:
            header = fh.read(8)
            if not header.startswith(b"%PDF-"):
                return False
            fh.seek(max(0, path.stat().st_size - 1024))
            tail = fh.read()
            return b"%%EOF" in tail
    except OSError:
        return False


def safe_chapter_filename(index: int, chapter: Chapter) -> str:
    """Build a deterministic, filesystem-safe filename for a chapter PDF."""
    base = chapter.filename.replace("\\", "_").replace("/", "_")
    base = WINDOWS_INVALID_CHARS.sub("_", base)
    if len(base) > 80:
        stem, dot, ext = base.rpartition(".")
        if dot:
            base = f"{stem[:70]}.{ext[:8]}"
        else:
            base = base[:80]
    return f"{index:04d}_{base}.pdf"


def load_batch_ids(batch_path: Path) -> list[str]:
    """Read book IDs or URLs from a batch text file (ignoring comments and blanks)."""
    if not batch_path.is_file():
        raise DownloaderError(f"Batch file not found: {batch_path}")
    ids: list[str] = []
    for line in batch_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        ids.append(stripped)
    return ids


# ---------------------------------------------------------------------------
# Cookie discovery & parsing
# ---------------------------------------------------------------------------


def get_app_dir() -> Path:
    """Return the directory containing the running script or frozen executable."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def find_default_cookie_file(search_dirs: Iterable[Path] | None = None) -> Path | None:
    """Find a cookies file in common locations (case-insensitive)."""
    dirs = list(search_dirs) if search_dirs is not None else [Path.cwd(), get_app_dir()]
    lower_candidates = {name.lower() for name in DEFAULT_COOKIE_CANDIDATES}
    seen: set[Path] = set()
    for directory in dirs:
        try:
            resolved = directory.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        # Prefer exact candidate order first
        for candidate in DEFAULT_COOKIE_CANDIDATES:
            path = resolved / candidate
            if path.is_file():
                return path
        # Fallback: case-insensitive scan
        for entry in resolved.iterdir():
            if entry.is_file() and entry.name.lower() in lower_candidates:
                return entry
    return None


def parse_cookie_content(raw: str) -> dict[str, str]:
    """Parse cookies from JSON dict, browser-extension JSON array, Netscape format, or raw header.

    Returns a ``{name: value}`` dictionary.
    """
    text = raw.strip().lstrip("\ufeff")
    if not text:
        raise DownloaderError(
            "Cookie file is empty. Export your O'Reilly browser cookies first "
            "(see README.md for step-by-step instructions)."
        )

    # 1. JSON formats (object dict OR list of cookie objects)
    if text[0] in "{[":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise DownloaderError(
                f"Cookie file looks like JSON but could not be parsed: {exc}\n"
                "Re-paste a valid JSON object or cookie export array."
            ) from exc

        cookies: dict[str, str] = {}
        if isinstance(data, dict):
            for key, value in data.items():
                if key is not None and value is not None:
                    cookies[str(key).strip()] = str(value).strip()
        elif isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                domain = str(item.get("domain", "")).lower()
                if domain and "oreilly" not in domain:
                    continue
                name = item.get("name")
                value = item.get("value")
                if name is not None and value is not None:
                    cookies[str(name).strip()] = str(value).strip()
        else:
            raise DownloaderError("Unsupported JSON cookie format. Expected an object or array.")
        return _validate_cookie_dict(cookies)

    # 2. Netscape HTTP cookie file format (tab-separated, 7 columns)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    netscape_cookies: dict[str, str] = {}
    is_netscape = any(line.startswith("# Netscape") or line.count("\t") >= 6 for line in lines)
    if is_netscape:
        for line in lines:
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            elif line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            domain, _, _, _, _, name, value = parts[:7]
            if domain and "oreilly" not in domain.lower():
                continue
            if name.strip():
                netscape_cookies[name.strip()] = value.strip()
        return _validate_cookie_dict(netscape_cookies)

    # 3. Raw HTTP Cookie header string: "k=v; k2=v2"
    header_cookies: dict[str, str] = {}
    for pair in text.replace("\r", " ").replace("\n", ";").split(";"):
        pair = pair.strip()
        if "=" not in pair:
            continue
        key, value = pair.split("=", maxsplit=1)
        if key.strip():
            header_cookies[key.strip()] = value.strip()
    return _validate_cookie_dict(header_cookies)


def _validate_cookie_dict(cookies: dict[str, str]) -> dict[str, str]:
    if not cookies:
        raise DownloaderError(
            "No O'Reilly cookies were found in the provided input.\n"
            "Make sure you copied cookies while logged into learning.oreilly.com."
        )
    for key, value in cookies.items():
        if any(marker in value for marker in PLACEHOLDER_MARKERS):
            raise DownloaderError(
                f"Cookie {key!r} still contains a placeholder value. "
                "Replace it with your real browser session cookies."
            )
    return cookies


def load_cookies(*, inline: str | None = None, cookie_file: Path | None = None) -> tuple[dict[str, str], str]:
    """Load cookies from inline string, explicit file path, or auto-detected file."""
    if inline:
        cookies = parse_cookie_content(inline)
        return cookies, "command-line --cookies"

    path = cookie_file
    if path is None:
        path = find_default_cookie_file()
        if path is None:
            raise DownloaderError(
                "Could not find a cookies file (tried cookies.json, Cookies.JSON, cookies.txt).\n"
                "Create one using cookies.example.json or pass --cookie-file <path>."
            )
    if not path.is_file():
        raise DownloaderError(f"Cookie file not found: {path}")

    raw = path.read_text(encoding="utf-8", errors="replace")
    cookies = parse_cookie_content(raw)
    return cookies, str(path)


def clear_saved_cookies(
    explicit_paths: Iterable[Path] = (),
    search_dirs: Iterable[Path] | None = None,
) -> list[Path]:
    """Overwrite and delete saved session cookie files.

    Never deletes ``cookies.example.json`` or unrelated files.
    Returns the list of removed file paths.
    """
    candidates: set[Path] = set()
    for raw_path in explicit_paths:
        try:
            resolved = Path(raw_path).resolve()
        except OSError:
            continue
        if resolved.is_file():
            candidates.add(resolved)

    dirs = list(search_dirs) if search_dirs is not None else [Path.cwd(), get_app_dir()]
    lower_names = {name.lower() for name in DEFAULT_COOKIE_CANDIDATES}
    for directory in dirs:
        try:
            resolved_dir = directory.resolve()
        except OSError:
            continue
        if not resolved_dir.is_dir():
            continue
        try:
            entries = list(resolved_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_file() and entry.name.lower() in lower_names:
                try:
                    candidates.add(entry.resolve())
                except OSError:
                    continue

    removed: list[Path] = []
    for path in sorted(candidates):
        if path.name.lower() == "cookies.example.json":
            continue
        try:
            size = path.stat().st_size
            if size > 0:
                with path.open("r+b") as fh:
                    fh.write(b"\x00" * size)
                    fh.flush()
                    os.fsync(fh.fileno())
        except OSError:
            pass
        try:
            path.unlink(missing_ok=True)
            removed.append(path)
        except OSError:
            continue
    return removed


# ---------------------------------------------------------------------------
# O'Reilly API client with retries
# ---------------------------------------------------------------------------


def build_session(cookies: dict[str, str]) -> requests.Session:
    """Create a requests.Session configured with retries and browser headers."""
    session = requests.Session()
    retry = Retry(
        total=4,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "HEAD"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.cookies.update(cookies)
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Referer": f"{BASE_URL}/",
        }
    )
    return session


def _check_api_response(resp: requests.Response, context: str) -> None:
    if resp.status_code in (401, 403):
        raise DownloaderError(
            f"Authentication failed ({resp.status_code}) while {context}.\n"
            "Your O'Reilly cookies may be expired or your account may not have access to this book.\n"
            "Refresh cookies.json from your browser and try again."
        )
    if resp.status_code == 404:
        raise DownloaderError(
            f"Resource not found (404) while {context}.\n"
            "Double-check the Book ID / ISBN and verify it is a book (not a video or live event)."
        )
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        raise DownloaderError(f"HTTP error while {context}: {exc}") from exc


def verify_cookies_online(session: requests.Session, book_id: str | None = None) -> tuple[bool, str]:
    """Check whether cookies appear valid against O'Reilly's API."""
    if book_id:
        url = f"{API_V2}/epubs/urn:orm:book:{book_id}/"
        resp = session.get(url, timeout=(10, 20))
        if resp.status_code == 200:
            title = resp.json().get("title", book_id)
            return True, f"Authenticated and book accessible: {title}"
        if resp.status_code in (401, 403):
            return False, f"Authentication rejected (HTTP {resp.status_code}). Refresh your cookies."
        return False, f"Unexpected response (HTTP {resp.status_code}) checking book {book_id}."

    # Lightweight check against authenticated user endpoints without requiring a book ID
    last_status = None
    for url in (f"{BASE_URL}/api/v1/user/", f"{API_V2}/me/"):
        try:
            resp = session.get(url, timeout=(10, 20), allow_redirects=False)
            last_status = resp.status_code
        except requests.RequestException as exc:
            return False, f"Network error while checking cookies: {exc}"
        if resp.status_code == 200:
            try:
                data = resp.json()
                ident = data.get("email") or data.get("username") or data.get("name")
                if ident:
                    return True, f"Authenticated via {urlparse(url).path} as {ident}."
            except ValueError:
                pass
            return True, f"Session accepted by {urlparse(url).path}."
        if resp.status_code in (401, 403):
            return False, (
                f"Authentication rejected (HTTP {resp.status_code}) by {urlparse(url).path}. "
                "Refresh your cookies."
            )
    return False, (
        f"Could not conclusively verify cookies (last HTTP status: {last_status}). "
        "Try running: python oreilly_downloader.py --check-cookies <BOOK_ID>"
    )


def fetch_book(book_id: str, session: requests.Session) -> BookMeta:
    """Fetch book metadata and all paginated spine entries."""
    meta_url = f"{API_V2}/epubs/urn:orm:book:{book_id}/"
    try:
        meta_resp = session.get(meta_url, timeout=(10, 30))
    except requests.RequestException as exc:
        raise DownloaderError(f"Network error fetching metadata for {book_id}: {exc}") from exc
    _check_api_response(meta_resp, f"fetching metadata for {book_id}")
    meta = meta_resp.json()

    title = str(meta.get("title") or book_id).strip()
    raw_authors = meta.get("authors") or []
    authors: list[str] = []
    for author in raw_authors:
        if isinstance(author, dict) and author.get("name"):
            authors.append(str(author["name"]).strip())
        elif isinstance(author, str) and author.strip():
            authors.append(author.strip())

    spine_url: str | None = f"{API_V2}/epubs/urn:orm:book:{book_id}/spine/"
    entries: list[dict] = []
    while spine_url is not None:
        try:
            resp = session.get(spine_url, timeout=(10, 30))
        except requests.RequestException as exc:
            raise DownloaderError(f"Network error fetching chapter list for {book_id}: {exc}") from exc
        _check_api_response(resp, f"fetching chapter list for {book_id}")
        data = resp.json()
        entries.extend(data.get("results", []))
        spine_url = data.get("next")

    if not entries:
        raise DownloaderError(f"No readable chapters found in spine for book {book_id}.")

    chapters = tuple(Chapter.from_spine_entry(entry, book_id) for entry in entries)
    return BookMeta(
        book_id=book_id,
        title=title,
        authors=tuple(authors),
        chapters=chapters,
    )


# ---------------------------------------------------------------------------
# Headless Chrome JS & rendering
# ---------------------------------------------------------------------------

FIND_ARTICLE_JS = """
function findArticle() {
    const selectors = [
        '#content-panel > section > article',
        '#content-panel article',
        '#sbo-rt-content',
        'main article',
        '[role="main"] article',
        'article',
    ];
    for (const sel of selectors) {
        const el = document.querySelector(sel);
        if (!el) continue;
        const text = (el.textContent || '').trim();
        if (sel !== 'article' || text.length > 0 || el.querySelector('img, pre, h1, h2, table, section')) {
            return el;
        }
    }
    return null;
}
"""

SCROLL_AND_WAIT_IMAGES_JS = FIND_ARTICLE_JS + """
return await new Promise((resolve) => {
    const article = findArticle();
    const scope = article || document;
    const imgs = scope.querySelectorAll('img');
    imgs.forEach(img => {
        img.loading = 'eager';
        if (!img.getAttribute('src') && img.getAttribute('data-src')) {
            img.src = img.getAttribute('data-src');
        }
    });

    if (imgs.length === 0) {
        resolve(0);
        return;
    }

    const scrollStep = Math.max(window.innerHeight, 800);
    const maxScroll = Math.max(document.body.scrollHeight, document.documentElement.scrollHeight);
    let pos = 0;

    function waitForImages() {
        const deadline = Date.now() + 45000;
        function poll() {
            let pending = 0;
            imgs.forEach(img => { if (!img.complete) pending++; });
            if (pending === 0 || Date.now() > deadline) {
                let loaded = 0;
                imgs.forEach(img => { if (img.complete && img.naturalWidth > 0) loaded++; });
                resolve(loaded);
            } else {
                setTimeout(poll, 150);
            }
        }
        poll();
    }

    function doScroll() {
        if (pos < maxScroll) {
            pos += scrollStep;
            window.scrollTo(0, pos);
            setTimeout(doScroll, 50);
        } else {
            window.scrollTo(0, 0);
            waitForImages();
        }
    }

    doScroll();
});
"""

RESOLVE_AND_RELOAD_IMAGES_JS = """
return await new Promise((resolve) => {
    const imgs = document.querySelectorAll('img');
    if (imgs.length === 0) { resolve(0); return; }

    const broken = [];
    imgs.forEach(img => {
        if (img.src) img.setAttribute('src', img.src);
        if (!img.complete || img.naturalWidth === 0) {
            broken.push(img);
        }
    });

    if (broken.length === 0) { resolve(0); return; }

    let remaining = broken.length;
    const done = () => {
        remaining--;
        if (remaining <= 0) resolve(broken.length);
    };

    broken.forEach(img => {
        const src = img.getAttribute('src');
        if (!src) { done(); return; }
        img.addEventListener('load', done, { once: true });
        img.addEventListener('error', done, { once: true });
        img.removeAttribute('src');
        img.setAttribute('src', src);
    });

    setTimeout(() => resolve(broken.length - remaining), 25000);
});
"""

REMOVE_RESIDUAL_OVERLAYS_JS = """
(function() {
    const article = document.body.firstElementChild;
    document.querySelectorAll('*').forEach(el => {
        if (el === document.documentElement || el === document.head ||
            el === document.body || el === article ||
            (article && article.contains(el)) ||
            el.tagName === 'STYLE' || el.tagName === 'LINK') return;
        try {
            const s = window.getComputedStyle(el);
            if (s.position === 'fixed' || s.position === 'sticky') {
                el.remove();
            }
        } catch (e) {}
    });
})();
"""


def build_cleanup_js(
    book_id: str,
    chapter_filenames: Iterable[str],
    *,
    page_size: str = "letter",
    margin: str = "0.6in",
) -> str:
    """Build the DOM cleanup and print-layout CSS script with safe JSON escaping."""
    css_page_size = PAGE_SIZES.get(page_size.lower(), page_size)
    css_text = (
        f"@page {{ size: {css_page_size}; margin: {margin}; }}\n"
        "html, body {\n"
        "    margin: 0 !important;\n"
        "    padding: 0 !important;\n"
        "    background: #fff !important;\n"
        "    width: 100% !important;\n"
        "    box-sizing: border-box !important;\n"
        "}\n"
        "body > article {\n"
        "    max-width: 100% !important;\n"
        "    margin: 0 auto !important;\n"
        "    padding: 0 !important;\n"
        "    box-sizing: border-box !important;\n"
        "}\n"
        "img, svg, canvas, video {\n"
        "    max-width: 100% !important;\n"
        "    height: auto !important;\n"
        "    break-inside: avoid;\n"
        "    page-break-inside: avoid;\n"
        "}\n"
        "figure {\n"
        "    break-inside: avoid;\n"
        "    page-break-inside: avoid;\n"
        "    margin-left: auto;\n"
        "    margin-right: auto;\n"
        "}\n"
        "h1, h2, h3, h4, h5, h6 {\n"
        "    break-after: avoid;\n"
        "    page-break-after: avoid;\n"
        "}\n"
        "pre {\n"
        "    white-space: pre-wrap !important;\n"
        "    word-break: break-word !important;\n"
        "    overflow-wrap: anywhere !important;\n"
        "    max-width: 100% !important;\n"
        "    box-sizing: border-box !important;\n"
        "}\n"
        "table {\n"
        "    max-width: 100% !important;\n"
        "    border-collapse: collapse;\n"
        "    word-wrap: break-word;\n"
        "}\n"
        "td, th {\n"
        "    overflow-wrap: break-word;\n"
        "}\n"
    )

    book_id_js = json.dumps(book_id)
    filenames_js = json.dumps(list(chapter_filenames))
    css_js = json.dumps(css_text)

    return f"""
return (function() {{
    const bookId = {book_id_js};
    const knownFiles = {filenames_js};
    const printCss = {css_js};
    {FIND_ARTICLE_JS}

    const content = findArticle();
    if (!content) return false;

    // Resolve relative media URLs to absolute before detaching from the DOM
    content.querySelectorAll('img[src]').forEach(img => {{
        img.setAttribute('src', img.src);
    }});
    content.querySelectorAll('[srcset]').forEach(el => {{
        el.setAttribute('srcset', el.srcset);
    }});

    // Remove O'Reilly floating/sticky UI widgets inside the article
    content.querySelectorAll('*').forEach(el => {{
        try {{
            const s = window.getComputedStyle(el);
            if (s.position === 'fixed' || s.position === 'sticky') {{
                el.remove();
            }}
        }} catch (e) {{}}
    }});

    // Keep only the article element in document.body
    document.body.innerHTML = '';
    document.body.appendChild(content);

    // Strip known overlays and any fixed/sticky nodes outside the article
    document.querySelectorAll('*').forEach(el => {{
        if (el === document.documentElement || el === document.head ||
            el === document.body || el === content || content.contains(el) ||
            el.tagName === 'STYLE' || el.tagName === 'LINK' ||
            el.tagName === 'META' || el.tagName === 'TITLE') return;
        try {{
            const s = window.getComputedStyle(el);
            if (s.position === 'fixed' || s.position === 'sticky') {{
                el.remove();
            }}
        }} catch (e) {{}}
    }});
    ['onetrust-banner-sdk', 'onetrust-pc-sdk', 'sec-overlay',
     'orm-global-site-header', 'content-navigation'
    ].forEach(id => {{
        const el = document.getElementById(id);
        if (el) el.remove();
    }});

    // Stop scripts from re-injecting UI
    document.querySelectorAll('script').forEach(s => s.remove());

    const currentFile = location.pathname.split('/').pop();

    // Ensure every id becomes a PDF named destination for cross-chapter linking
    content.querySelectorAll('[id]').forEach(el => {{
        const a = document.createElement('a');
        a.href = '#' + el.id;
        a.style.display = 'none';
        a.textContent = '.';
        el.appendChild(a);
    }});

    // Named destination for the top of the chapter itself
    const chapterAnchor = document.createElement('a');
    chapterAnchor.id = '_chapter_' + currentFile;
    chapterAnchor.href = '#_chapter_' + currentFile;
    chapterAnchor.style.display = 'none';
    chapterAnchor.textContent = '.';
    content.prepend(chapterAnchor);

    // Rewrite same-chapter links to local fragments; leave cross-chapter links
    // as full URIs so merge_and_enhance_pdfs converts them to internal GoTo links
    document.querySelectorAll('a[href]').forEach(a => {{
        const href = a.getAttribute('href') || '';
        for (const fname of knownFiles) {{
            if (href.includes(bookId + '/' + fname) || href.endsWith('/' + fname)) {{
                if (fname === currentFile) {{
                    const hash = href.includes('#') ? href.split('#')[1] : '_chapter_' + fname;
                    a.setAttribute('href', '#' + hash);
                }}
                break;
            }}
        }}
    }});

    // Apply clean print layout CSS (centering, wrapping, margins, pagination)
    const style = document.createElement('style');
    style.textContent = printCss;
    document.head.appendChild(style);
    return true;
}})();
"""


def _make_driver():
    """Create a tuned headless Chrome WebDriver."""
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-extensions")
    options.add_argument("--run-all-compositor-stages-before-draw")
    options.add_argument("--window-size=1280,4096")

    service = None
    if sys.platform.startswith("win"):
        import subprocess
        from selenium.webdriver.chrome.service import Service

        service = Service()
        service.creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        driver = webdriver.Chrome(service=service, options=options) if service is not None else webdriver.Chrome(options=options)
    except Exception as exc:
        raise DownloaderError(
            f"Failed to start headless Chrome: {exc}\n"
            "Make sure Google Chrome is installed and up to date."
        ) from exc
    driver.set_script_timeout(120)
    driver.set_page_load_timeout(60)
    return driver


def _inject_cookies(
    driver,
    cookies: dict[str, str],
    *,
    verbose: bool = False,
    on_log: Callable[[str], None] | None = None,
) -> tuple[int, list[str]]:
    """Navigate to O'Reilly origin and inject session cookies.

    Returns ``(injected_count, skipped_cookie_names)``.
    """
    driver.get(BASE_URL)
    time.sleep(1.0)
    injected = 0
    skipped: list[str] = []
    for name, value in cookies.items():
        if not name:
            continue
        cookie_payload = {"name": name, "value": value, "domain": ".oreilly.com", "path": "/"}
        try:
            driver.add_cookie(cookie_payload)
            injected += 1
        except Exception as exc:
            # Retry without explicit domain for host-only cookies (e.g. __Host-*)
            try:
                driver.add_cookie({"name": name, "value": value, "path": "/"})
                injected += 1
            except Exception:
                skipped.append(name)
                if verbose:
                    print(f"  [warn] Skipped cookie {name!r}: {exc}", file=sys.stderr)
    if on_log is not None:
        if skipped:
            on_log(
                f"Chrome worker injected {injected}/{len(cookies)} cookie(s); "
                f"skipped: {', '.join(skipped[:8])}"
            )
        else:
            on_log(f"Chrome worker ready (injected {injected}/{len(cookies)} cookie(s)).")
    if injected == 0:
        raise DownloaderError("Failed to inject any cookies into Chrome.")
    return injected, skipped


def _wait_for_chapter_content(driver, timeout: float) -> bool:
    """Wait until the O'Reilly SPA renders real chapter content inside the article."""
    from selenium.webdriver.support.ui import WebDriverWait

    wait_js = FIND_ARTICLE_JS + """
        const a = findArticle();
        if (!a) return false;
        const text = (a.textContent || '').trim();
        if (!text || text.includes('Hang tight')) return false;
        return a.querySelectorAll('p').length > 2
            || a.querySelectorAll('section, img, pre, h1, h2, table').length > 0
            || text.length > 80;
    """
    try:
        WebDriverWait(driver, timeout).until(lambda d: d.execute_script(wait_js))
        return True
    except Exception:
        return False


def _diagnose_missing_article(driver) -> tuple[str, bool]:
    """Inspect the active page when no article element is found.

    Returns ``(message, is_fatal)`` so login/access/challenge pages fail fast
    with actionable context instead of retrying every chapter blindly.
    """
    url = ""
    title = ""
    snippet = ""
    try:
        info = driver.execute_script(
            """
            return {
                url: String(location.href || ''),
                title: String(document.title || ''),
                text: String((document.body && document.body.innerText) || '').replace(/\\s+/g, ' ').trim().slice(0, 180)
            };
            """
        ) or {}
        url = str(info.get("url", ""))
        title = str(info.get("title", ""))
        snippet = str(info.get("text", ""))
    except Exception:
        url = str(getattr(driver, "current_url", "") or "")

    url_l = url.lower()
    title_l = title.lower()
    snippet_l = snippet.lower()
    if (
        "/login" in url_l
        or "/signin" in url_l
        or "member/login" in url_l
        or title_l.startswith(("sign in", "log in"))
        or "sign in - o'reilly" in title_l
        or "log in - o'reilly" in title_l
        or ("/library/view/" not in url_l and "sign in to o'reilly" in snippet_l)
    ):
        return (
            "Redirected to O'Reilly login page. Your session cookies expired or are missing HttpOnly auth cookies "
            f"(title={title!r}, url={url}). Refresh cookies and retry.",
            True,
        )
    if (
        any(tok in title_l for tok in ("just a moment", "attention required", "access denied"))
        or "verify you are human" in snippet_l
    ):
        return (
            "O'Reilly returned a verification/access-denied page to headless Chrome "
            f"(title={title!r}, url={url}). Wait a bit, try Workers=1, or check access in your browser.",
            True,
        )
    if any(tok in snippet_l for tok in ("start your free trial", "subscribe to continue")):
        return (
            f"O'Reilly showed a subscription/paywall page (title={title!r}, url={url}). "
            "Verify your cookies belong to an active subscription with access to this book.",
            True,
        )

    details = f"url={url!r}, title={title!r}"
    if snippet:
        details += f", text={snippet[:120]!r}"
    return (
        f"Chapter content element not found ({details}).",
        False,
    )


def _print_to_pdf(driver) -> bytes:
    """Print the active page to PDF via Chrome DevTools Protocol."""
    result = driver.execute_cdp_cmd(
        "Page.printToPDF",
        {
            "printBackground": True,
            "preferCSSPageSize": True,
            "marginTop": 0,
            "marginBottom": 0,
            "marginLeft": 0,
            "marginRight": 0,
        },
    )
    return base64.b64decode(result["data"])


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    tmp_path = target.with_name(f".{target.name}.{threading.get_ident()}.tmp")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, target)


def _render_single_chapter(
    driver,
    chapter: Chapter,
    cleanup_js: str,
    timeout: float,
    output_path: Path,
) -> None:
    driver.get(chapter.url)
    current_url = (driver.current_url or "").lower()
    if "/login" in current_url or "signin" in current_url:
        raise DownloaderError(
            "Redirected to O'Reilly login page. Your session cookies have expired — "
            "refresh cookies.json and re-run to resume."
        )
    loaded = _wait_for_chapter_content(driver, timeout)
    if not loaded:
        # Grace period for sparse or slow-hydrating SPA chapters (matches oreilly2pdf)
        time.sleep(5.0)

    current_url = (driver.current_url or "").lower()
    if "/login" in current_url or "signin" in current_url:
        raise DownloaderError(
            "Redirected to O'Reilly login page. Your session cookies have expired — "
            "refresh cookies.json and re-run to resume."
        )

    driver.execute_script(SCROLL_AND_WAIT_IMAGES_JS)
    found_article = driver.execute_script(cleanup_js)
    if not found_article:
        msg, is_fatal = _diagnose_missing_article(driver)
        if is_fatal:
            raise DownloaderError(msg)
        raise RuntimeError(msg)

    driver.execute_script(RESOLVE_AND_RELOAD_IMAGES_JS)
    time.sleep(0.3)
    driver.execute_script(REMOVE_RESIDUAL_OVERLAYS_JS)

    pdf_bytes = _print_to_pdf(driver)
    if len(pdf_bytes) < 100 or not pdf_bytes.startswith(b"%PDF-"):
        raise RuntimeError("Chrome returned an empty or invalid PDF buffer.")
    _atomic_write_bytes(output_path, pdf_bytes)


def render_chapters(
    book: BookMeta,
    cookies: dict[str, str],
    chapters_dir: Path,
    *,
    workers: int = 2,
    timeout: float = 20.0,
    retries: int = 2,
    resume: bool = True,
    page_size: str = "letter",
    margin: str = "0.6in",
    verbose: bool = False,
    on_progress: Callable[[RenderStats, Chapter, str], None] | None = None,
    on_chapter_event: Callable[[RenderStats, int, Chapter, str, str], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[list[Path], RenderStats]:
    """Render all chapters in parallel with reusable Chrome workers and resume caching."""
    chapters_dir.mkdir(parents=True, exist_ok=True)
    all_filenames = [ch.filename for ch in book.chapters]
    cleanup_js = build_cleanup_js(
        book.book_id,
        all_filenames,
        page_size=page_size,
        margin=margin,
    )

    stats = RenderStats(total=len(book.chapters))
    pdf_paths: list[Path] = []
    pending: list[tuple[int, Chapter, Path]] = []

    for idx, chapter in enumerate(book.chapters):
        target = chapters_dir / safe_chapter_filename(idx, chapter)
        pdf_paths.append(target)
        if resume and is_valid_pdf(target):
            stats.cached += 1
            stats.completed += 1
            if on_progress:
                on_progress(stats, chapter, "cached")
            if on_chapter_event:
                on_chapter_event(stats, idx, chapter, "cached", "Resumed from cache")
        else:
            pending.append((idx, chapter, target))

    if not pending:
        return pdf_paths, stats

    if stop_event is not None and stop_event.is_set():
        stats.cancelled = True
        return pdf_paths, stats

    actual_workers = max(1, min(workers, len(pending)))
    work_queue: queue.Queue[tuple[int, Chapter, Path]] = queue.Queue()
    for item in pending:
        work_queue.put(item)

    fatal_event = threading.Event()
    stats_lock = threading.Lock()
    driver_lock = threading.Lock()
    active_drivers: list = []

    def _is_cancelled() -> bool:
        return stop_event is not None and stop_event.is_set()

    def _should_stop() -> bool:
        return fatal_event.is_set() or _is_cancelled()

    def _emit_event(idx: int, chapter: Chapter, status: str, detail: str = "") -> None:
        if on_chapter_event:
            on_chapter_event(stats, idx, chapter, status, detail)

    def worker_loop() -> None:
        driver = None
        try:
            while not _should_stop():
                try:
                    idx, chapter, target = work_queue.get_nowait()
                except queue.Empty:
                    return

                with stats_lock:
                    _emit_event(idx, chapter, "rendering", "")

                last_error = ""
                success = False
                is_fatal = False
                for attempt in range(retries + 1):
                    if _should_stop():
                        break
                    try:
                        if driver is None:
                            driver = _make_driver()
                            with driver_lock:
                                active_drivers.append(driver)
                            _inject_cookies(driver, cookies, verbose=verbose, on_log=on_log)
                        _render_single_chapter(driver, chapter, cleanup_js, timeout, target)
                        success = True
                        break
                    except DownloaderError as exc:
                        # Fatal auth/config error: fail fast instead of retrying or hanging
                        last_error = str(exc)
                        is_fatal = True
                        fatal_event.set()
                        break
                    except Exception as exc:
                        last_error = str(exc)
                        if attempt < retries and not _should_stop():
                            with stats_lock:
                                stats.retries += 1
                                _emit_event(
                                    idx,
                                    chapter,
                                    "retrying",
                                    f"Retry {attempt + 1}/{retries}: {last_error}",
                                )
                            if verbose:
                                print(
                                    f"  [retry {attempt + 1}/{retries}] {chapter.title}: {last_error}",
                                    file=sys.stderr,
                                )
                            # Recycle driver on WebDriver / session errors
                            if driver is not None:
                                _quit_driver(driver)
                                with driver_lock:
                                    if driver in active_drivers:
                                        active_drivers.remove(driver)
                                driver = None
                            backoff = min(2.0 ** (attempt + 1), 8.0)
                            deadline = time.monotonic() + backoff
                            while not _should_stop() and time.monotonic() < deadline:
                                time.sleep(0.2)

                with stats_lock:
                    if success:
                        stats.completed += 1
                        stats.rendered += 1
                        status = "done"
                        detail = ""
                    elif _is_cancelled() and not is_fatal:
                        stats.cancelled = True
                        status = "cancelled"
                        detail = "Stopped"
                    else:
                        stats.completed += 1
                        stats.failures.append((idx, chapter.title, last_error))
                        status = "failed"
                        detail = last_error

                    if status in ("done", "failed") and on_progress:
                        on_progress(stats, chapter, status)
                    _emit_event(idx, chapter, status, detail)
                work_queue.task_done()
        finally:
            if driver is not None:
                _quit_driver(driver)
                with driver_lock:
                    if driver in active_drivers:
                        active_drivers.remove(driver)

    def _quit_driver(driver) -> None:
        try:
            driver.delete_all_cookies()
        except Exception:
            pass
        try:
            driver.execute_cdp_cmd("Network.clearBrowserCookies", {})
        except Exception:
            pass
        try:
            driver.execute_cdp_cmd(
                "Storage.clearDataForOrigin",
                {"origin": BASE_URL, "storageTypes": "all"},
            )
        except Exception:
            pass
        try:
            driver.quit()
        except Exception:
            pass

    try:
        with ThreadPoolExecutor(max_workers=actual_workers) as executor:
            futures = [executor.submit(worker_loop) for _ in range(actual_workers)]
            for future in as_completed(futures):
                future.result()
    except KeyboardInterrupt:
        fatal_event.set()
        with driver_lock:
            for drv in list(active_drivers):
                _quit_driver(drv)
            active_drivers.clear()
        raise

    if _is_cancelled():
        stats.cancelled = True

    return pdf_paths, stats


# ---------------------------------------------------------------------------
# PDF merging, bookmarks, metadata, and link resolution
# ---------------------------------------------------------------------------


def _extract_named_destinations(writer: PdfWriter) -> set[str]:
    """Read named destination keys from the merged PdfWriter state."""
    import io

    buf = io.BytesIO()
    writer.write(buf)
    buf.seek(0)
    reader = PdfReader(buf)
    return {key.lstrip("/") for key in reader.named_destinations}


def _resolve_cross_chapter_links(writer: PdfWriter, book_id: str) -> int:
    """Convert internal O'Reilly /URI links to in-PDF /GoTo named-destination links."""
    dest_map = _extract_named_destinations(writer)
    if not dest_map:
        return 0

    rewritten = 0
    for page in writer.pages:
        annots = page.get("/Annots")
        if not annots:
            continue
        for ann_ref in annots:
            ann = ann_ref.get_object()
            if str(ann.get("/Subtype")) != "/Link":
                continue
            action = ann.get("/A")
            if not action:
                continue
            action_obj = action.get_object() if hasattr(action, "get_object") else action
            if str(action_obj.get("/S")) != "/URI":
                continue
            uri = str(action_obj.get("/URI", ""))
            if book_id not in uri:
                continue

            if "#" in uri:
                fragment = uri.split("#", 1)[1]
            else:
                filename = uri.rstrip("/").rsplit("/", 1)[-1]
                fragment = f"_chapter_{filename}"

            dest_key = fragment if fragment in dest_map else None
            if dest_key is None and f"R_{fragment}" in dest_map:
                dest_key = f"R_{fragment}"
            if dest_key is None:
                continue

            ann[NameObject("/A")] = DictionaryObject(
                {
                    NameObject("/S"): NameObject("/GoTo"),
                    NameObject("/D"): TextStringObject(dest_key),
                }
            )
            rewritten += 1
    return rewritten


def merge_and_enhance_pdfs(
    pdf_paths: list[Path],
    output_path: Path,
    *,
    chapter_titles: list[str] | None = None,
    book_id: str = "",
    title: str = "",
    authors: tuple[str, ...] = (),
    resolve_links: bool = True,
) -> MergeStats:
    """Merge chapter PDFs with bookmarks (outline), metadata, and internal links."""
    if not pdf_paths:
        raise DownloaderError("No chapter PDFs to merge.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    page_offset = 0
    bookmarks = 0

    try:
        for idx, pdf_path in enumerate(pdf_paths):
            reader = PdfReader(str(pdf_path))
            num_pages = len(reader.pages)
            writer.append(str(pdf_path))
            if chapter_titles and idx < len(chapter_titles) and num_pages > 0:
                bm_title = chapter_titles[idx].strip() or f"Chapter {idx + 1}"
                writer.add_outline_item(bm_title, page_offset)
                bookmarks += 1
            page_offset += num_pages

        metadata: dict[str, str] = {"/Producer": "oreilly-downloader (Python + Chrome CDP + pypdf)"}
        if title:
            metadata["/Title"] = title
        if authors:
            metadata["/Author"] = ", ".join(authors)
        if book_id:
            metadata["/Subject"] = f"ISBN / O'Reilly ID: {book_id}"
        writer.add_metadata(metadata)

        links_resolved = 0
        if resolve_links and book_id:
            links_resolved = _resolve_cross_chapter_links(writer, book_id)

        tmp_output = output_path.with_name(f".{output_path.name}.tmp")
        with tmp_output.open("wb") as fh:
            writer.write(fh)
        os.replace(tmp_output, output_path)
    finally:
        writer.close()

    return MergeStats(
        page_count=page_offset,
        bookmark_count=bookmarks,
        links_resolved=links_resolved,
        file_size_bytes=output_path.stat().st_size,
    )


# ---------------------------------------------------------------------------
# CLI orchestration
# ---------------------------------------------------------------------------


def _configure_console_encoding() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def resolve_book_output_paths(
    book: BookMeta,
    *,
    output_dir: str | Path = ".",
    output: str | Path | None = None,
    use_id_name: bool = False,
    no_subfolder: bool = False,
    keep_chapters: bool = False,
) -> tuple[Path, Path]:
    """Return ``(final_pdf_path, chapters_dir)`` for a book."""
    base_name = book.book_id if use_id_name else sanitize_filename(book.title, fallback=book.book_id)
    resolved_output_dir = Path(output_dir).resolve()

    if output:
        pdf_path = Path(output).resolve()
        if pdf_path.suffix.lower() != ".pdf":
            pdf_path = pdf_path.with_suffix(".pdf")
        book_dir = pdf_path.with_suffix("")
    elif no_subfolder:
        pdf_path = resolved_output_dir / f"{base_name}.pdf"
        book_dir = resolved_output_dir / base_name
    else:
        book_dir = resolved_output_dir / base_name
        pdf_path = book_dir / f"{base_name}.pdf"

    if keep_chapters:
        if no_subfolder and not output:
            chapters_dir = resolved_output_dir / f"{base_name} (chapters)"
        else:
            chapters_dir = book_dir / "chapters"
    else:
        chapters_dir = resolved_output_dir / ".oreilly_cache" / base_name

    return pdf_path, chapters_dir


def _resolve_output_paths(
    book: BookMeta,
    args: argparse.Namespace,
    single_book: bool,
) -> tuple[Path, Path]:
    """Return ``(final_pdf_path, chapters_dir)`` for a book from CLI args."""
    return resolve_book_output_paths(
        book,
        output_dir=args.output_dir,
        output=args.output if single_book else None,
        use_id_name=args.use_id_name,
        no_subfolder=args.no_subfolder,
        keep_chapters=args.keep_chapters,
    )


def _print_progress(stats: RenderStats, chapter: Chapter, status: str) -> None:
    elapsed = time.monotonic() - stats.start_time
    pct = (stats.completed / stats.total * 100) if stats.total else 100.0
    label = {"cached": "CACHED", "done": "OK    ", "failed": "FAILED"}.get(status, status.upper())

    eta_str = ""
    rendered_or_failed = stats.completed - stats.cached
    remaining = stats.total - stats.completed
    if rendered_or_failed > 0 and remaining > 0:
        avg_per_item = elapsed / rendered_or_failed
        eta_str = f" ETA {format_duration(avg_per_item * remaining)}"

    print(
        f"  [{stats.completed:>{len(str(stats.total))}}/{stats.total}] "
        f"({pct:5.1f}%) [{label}] {chapter.title}{eta_str}",
        file=sys.stderr,
    )


def _process_book(raw_target: str, session: requests.Session, cookies: dict[str, str], args: argparse.Namespace, single_book: bool) -> bool:
    book_id = extract_book_id(raw_target)
    print(f"\nFetching metadata for {book_id} ...", file=sys.stderr)
    book = fetch_book(book_id, session)

    pdf_path, chapters_dir = _resolve_output_paths(book, args, single_book)
    print(f"Book     : {book.title}", file=sys.stderr)
    if book.authors:
        print(f"Author(s): {', '.join(book.authors)}", file=sys.stderr)
    print(f"Book ID  : {book.book_id}", file=sys.stderr)
    print(f"Chapters : {len(book.chapters)}", file=sys.stderr)
    print(f"Output   : {pdf_path}", file=sys.stderr)

    if args.dry_run:
        print("\nChapters preview (dry run - nothing downloaded):", file=sys.stderr)
        for idx, ch in enumerate(book.chapters, start=1):
            print(f"  {idx:3d}. {ch.title} ({ch.filename})", file=sys.stderr)
        return True

    t0 = time.monotonic()
    print(
        f"\nRendering with {args.workers} worker(s) "
        f"[page={args.page_size}, margin={args.margin}, resume={'on' if args.resume else 'off'}] ...",
        file=sys.stderr,
    )
    pdf_paths, render_stats = render_chapters(
        book,
        cookies,
        chapters_dir,
        workers=args.workers,
        timeout=args.timeout,
        retries=args.retries,
        resume=args.resume,
        page_size=args.page_size,
        margin=args.margin,
        verbose=args.verbose,
        on_progress=_print_progress,
    )

    if render_stats.failures:
        print(
            f"\n{len(render_stats.failures)} chapter(s) failed to render:",
            file=sys.stderr,
        )
        for idx, title, err in render_stats.failures:
            print(f"  - [{idx + 1}] {title}: {err}", file=sys.stderr)
        print(
            f"\nCompleted chapters were kept in: {chapters_dir}\n"
            "Re-run the same command to resume only the failed/missing chapters.",
            file=sys.stderr,
        )
        return False

    print(f"\nMerging {len(pdf_paths)} chapters into {pdf_path.name} ...", file=sys.stderr)
    merge_stats = merge_and_enhance_pdfs(
        pdf_paths,
        pdf_path,
        chapter_titles=[ch.title for ch in book.chapters],
        book_id=book.book_id,
        title=book.title,
        authors=book.authors,
        resolve_links=not args.no_resolve_links,
    )

    if not args.keep_chapters and chapters_dir.exists():
        shutil.rmtree(chapters_dir, ignore_errors=True)
        # Clean up empty parent cache directory if nothing else is inside
        parent = chapters_dir.parent
        if parent.name == ".oreilly_cache":
            try:
                if not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass

    total_elapsed = time.monotonic() - t0
    print("\nDone!", file=sys.stderr)
    print(f"  Saved to  : {pdf_path}", file=sys.stderr)
    print(f"  Size      : {format_bytes(merge_stats.file_size_bytes)}", file=sys.stderr)
    print(f"  Pages     : {merge_stats.page_count}", file=sys.stderr)
    print(f"  Bookmarks : {merge_stats.bookmark_count}", file=sys.stderr)
    if merge_stats.links_resolved:
        print(f"  Links fix : {merge_stats.links_resolved} cross-chapter links converted", file=sys.stderr)
    if render_stats.cached:
        print(f"  Cache hits: {render_stats.cached}/{render_stats.total} reused", file=sys.stderr)
    if render_stats.retries:
        print(f"  Retries   : {render_stats.retries}", file=sys.stderr)
    print(f"  Elapsed   : {format_duration(total_elapsed)}", file=sys.stderr)
    if args.keep_chapters:
        print(f"  Chapters  : {chapters_dir}", file=sys.stderr)
    return True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="oreilly_downloader.py",
        description=(
            "Optimized O'Reilly book-to-PDF exporter for personal offline reading. "
            "Requires an active O'Reilly subscription and your own session cookies."
        ),
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="One or more O'Reilly Book IDs / ISBNs or full learning.oreilly.com URLs.",
    )
    parser.add_argument(
        "--batch",
        type=Path,
        default=None,
        help="Path to a text file containing Book IDs or URLs (one per line; # for comments).",
    )

    cookie_group = parser.add_mutually_exclusive_group()
    cookie_group.add_argument(
        "--cookie-file",
        type=Path,
        default=None,
        help="Path to cookies file (JSON dict, Cookie-Editor array, Netscape cookies.txt, or raw header).",
    )
    cookie_group.add_argument(
        "--cookies",
        default=None,
        help="Inline session cookie string ('key=value; key2=value2').",
    )

    parser.add_argument(
        "--check-cookies",
        action="store_true",
        help="Verify that your cookies are valid and exit without downloading.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch metadata and list chapters without rendering PDFs.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Exact output PDF path (single-book mode only).",
    )
    parser.add_argument(
        "--output-dir",
        default=".",
        help="Base directory for output folders and PDFs (default: current directory).",
    )
    parser.add_argument(
        "--use-id-name",
        action="store_true",
        help="Name output folder/PDF using the book ID instead of the book title.",
    )
    parser.add_argument(
        "--no-subfolder",
        action="store_true",
        help="Save PDF directly in --output-dir instead of creating a book subfolder.",
    )
    parser.add_argument(
        "--keep-chapters",
        action="store_true",
        help="Keep individual chapter PDFs in a 'chapters' subfolder.",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=2,
        help="Number of parallel headless Chrome workers (default: 2; recommended: 1-4).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="Seconds to wait for each chapter SPA to render (default: 20).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=2,
        help="Retry attempts per failed chapter (default: 2).",
    )
    parser.add_argument(
        "--no-resume",
        dest="resume",
        action="store_false",
        default=True,
        help="Re-render all chapters from scratch, ignoring cached chapter PDFs.",
    )
    parser.add_argument(
        "--page-size",
        default="letter",
        help="PDF page size: letter, a4, legal, or CSS size like '210mm 297mm' (default: letter).",
    )
    parser.add_argument(
        "--margin",
        default="0.6in",
        help="CSS @page margin, e.g. '0.6in' or '15mm' (default: 0.6in).",
    )
    parser.add_argument(
        "--no-resolve-links",
        action="store_true",
        help="Skip rewriting cross-chapter hyperlinks (faster and uses less RAM on huge books).",
    )
    parser.add_argument(
        "--keep-cookies",
        dest="clear_cookies",
        action="store_false",
        default=True,
        help="Keep saved cookies file after download completes (default: clear all cookies).",
    )
    parser.add_argument(
        "--convert",
        action="store_true",
        help=(
            "Convert local files (.txt, .md, .docx, images) into one PDF instead of "
            "downloading from O'Reilly (does not require cookies)."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing output PDF when using --convert.",
    )
    parser.add_argument(
        "--font",
        type=Path,
        default=None,
        help="Path to a Unicode TTF font file for text inputs when using --convert.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show extra diagnostic warnings (retries, skipped cookies).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _configure_console_encoding()
    args = parse_args(argv)

    if args.convert:
        from file_converter import ConverterError, convert_files_to_pdf

        if not args.targets:
            print("Error: --convert requires at least one input file.", file=sys.stderr)
            return 1
        if not args.output:
            print("Error: --convert requires -o/--output <file.pdf>.", file=sys.stderr)
            return 1
        try:
            stats = convert_files_to_pdf(
                [Path(t) for t in args.targets],
                Path(args.output),
                force=args.force,
                page_size=args.page_size,
                margin=args.margin,
                font_path=args.font,
            )
        except ConverterError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(
            f"Saved {stats.page_count} page(s) from {stats.file_count} file(s) "
            f"({format_bytes(stats.file_size_bytes)}) to {stats.output_path}",
            file=sys.stderr,
        )
        return 0

    if args.workers < 1 or args.workers > 8:
        print("Error: --workers must be between 1 and 8.", file=sys.stderr)
        return 2
    if args.retries < 0:
        print("Error: --retries cannot be negative.", file=sys.stderr)
        return 2

    targets: list[str] = list(args.targets)
    if args.batch is not None:
        try:
            targets.extend(load_batch_ids(args.batch))
        except DownloaderError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    try:
        cookies, cookie_source = load_cookies(inline=args.cookies, cookie_file=args.cookie_file)
        if args.verbose or args.check_cookies:
            print(f"Loaded {len(cookies)} cookies from {cookie_source}", file=sys.stderr)
    except DownloaderError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    session = build_session(cookies)

    if args.check_cookies:
        try:
            book_id = None
            if targets:
                try:
                    book_id = extract_book_id(targets[0])
                except DownloaderError as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    return 1
            ok, msg = verify_cookies_online(session, book_id)
            print(msg, file=sys.stderr)
            return 0 if ok else 1
        finally:
            session.cookies.clear()
            session.close()
            cookies.clear()

    if not targets:
        session.cookies.clear()
        session.close()
        cookies.clear()
        print(
            "Error: Provide at least one Book ID/URL, --batch file, or --check-cookies.",
            file=sys.stderr,
        )
        return 2

    if args.output and len(targets) > 1:
        session.cookies.clear()
        session.close()
        cookies.clear()
        print("Error: -o/--output can only be used with a single book.", file=sys.stderr)
        return 2

    single_book = len(targets) == 1
    failed_books: list[str] = []
    interrupted = False

    try:
        for target in targets:
            try:
                ok = _process_book(target, session, cookies, args, single_book)
                if not ok:
                    failed_books.append(target)
            except DownloaderError as exc:
                print(f"\nError processing {target}: {exc}", file=sys.stderr)
                failed_books.append(target)
    except KeyboardInterrupt:
        interrupted = True
        print("\nInterrupted by user. Completed chapters remain cached for resume.", file=sys.stderr)
        return 130
    finally:
        session.cookies.clear()
        session.close()
        cookies.clear()
        if args.clear_cookies and not args.dry_run and not failed_books and not interrupted:
            explicit = [Path(cookie_source)] if Path(cookie_source).is_file() else []
            removed = clear_saved_cookies(explicit_paths=explicit)
            if removed:
                names = ", ".join(p.name for p in removed)
                print(f"\nCleared all saved cookie data: {names}", file=sys.stderr)
            else:
                print("\nCleared in-memory session cookies.", file=sys.stderr)

    if failed_books:
        print(
            f"\nFinished with errors on {len(failed_books)}/{len(targets)} book(s): "
            + ", ".join(failed_books),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

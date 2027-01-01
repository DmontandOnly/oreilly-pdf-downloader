#!/usr/bin/env python3
"""Native Tkinter desktop interface for O'Reilly PDF Downloader.

Zero extra dependencies beyond the Python standard library and the existing
``oreilly_downloader`` module (``requests``, ``selenium``, ``pypdf``).

Features:
- Multi-book queue with paste/multi-URL input and batch ``.txt`` import
- Live per-chapter progress view with All / Failed / Active filter
- Automatic book-title renaming of output PDFs
- Folder picker for choosing where PDFs are saved (remembered across runs)
- Automatic resume caching and one-click Retry Failed for incomplete books
- Built-in cookie status check, file picker, and paste-to-save dialog
- Clean, uncluttered layout with advanced options collapsed by default
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import oreilly_downloader as od

PREFS_FILENAME = ".oreilly_gui_prefs.json"
APP_DIR = od.get_app_dir()
OREILLY_LOGIN_URL = "https://learning.oreilly.com"
COOKIE_EXPORT_JS = (
    "copy(JSON.stringify(document.cookie.split(';').reduce((o, c) => { "
    "const i = c.indexOf('='); "
    "if (i > 0) o[c.slice(0, i).trim()] = c.slice(i + 1).trim(); "
    "return o; }, {}), null, 2));"
)

# Color palette (clean light editorial theme with restrained O'Reilly crimson accent)
BG_APP = "#F4F5F7"
BG_CARD = "#FFFFFF"
BG_SUBTLE = "#F9FAFB"
BORDER = "#E2E5EA"
BORDER_INPUT = "#CBD2DC"
TEXT_PRIMARY = "#181C23"
TEXT_MUTED = "#5C6470"
ACCENT = "#C2272D"
ACCENT_HOVER = "#A51F24"
ACCENT_PRESSED = "#8C191E"
ACCENT_SOFT = "#FDF2F2"

STATUS_STYLES: dict[str, tuple[str, str, str]] = {
    # status: (label, fg, row_bg)
    "queued": ("Queued", "#4B5563", "#FFFFFF"),
    "fetching": ("Fetching…", "#1D4ED8", "#EFF6FF"),
    "rendering": ("Rendering", "#1D4ED8", "#EFF6FF"),
    "retrying": ("Retrying", "#B45309", "#FFFBEB"),
    "merging": ("Merging…", "#6D28D9", "#F5F3FF"),
    "done": ("Done", "#166534", "#ECFDF3"),
    "partial": ("Partial", "#991B1B", "#FEF2F2"),
    "error": ("Error", "#991B1B", "#FEF2F2"),
    "stopped": ("Stopped", "#92400E", "#FFFBEB"),
    "pending": ("Pending", "#6B7280", "#FFFFFF"),
    "cached": ("Cached", "#0F766E", "#F0FDFA"),
    "failed": ("Failed", "#991B1B", "#FEF2F2"),
    "cancelled": ("Stopped", "#92400E", "#FFFBEB"),
}


# ---------------------------------------------------------------------------
# Preferences, target parsing, and queue models (pure Python, unit-testable)
# ---------------------------------------------------------------------------


@dataclass
class GuiPrefs:
    """Persisted user preferences for the desktop app."""

    output_dir: str = ""
    cookie_file: str = ""
    workers: int = 2
    page_size: str = "letter"
    margin: str = "0.6in"
    keep_chapters: bool = False
    create_subfolder: bool = False
    resolve_links: bool = True
    resume: bool = True
    clear_cookies_on_exit: bool = True
    show_cookie_setup_on_launch: bool = True
    timeout: float = 20.0
    retries: int = 2

    def resolved_output_dir(self) -> Path:
        if self.output_dir:
            return Path(self.output_dir)
        downloads = Path.home() / "Downloads"
        if downloads.is_dir():
            return downloads
        return APP_DIR


def load_prefs(path: Path | None = None) -> GuiPrefs:
    """Load persisted GUI preferences, falling back to safe defaults."""
    target = path or (APP_DIR / PREFS_FILENAME)
    defaults = GuiPrefs()
    if not target.is_file():
        defaults.output_dir = str(defaults.resolved_output_dir())
        return defaults
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Preferences must be a JSON object.")
    except (OSError, ValueError, json.JSONDecodeError):
        defaults.output_dir = str(defaults.resolved_output_dir())
        return defaults

    workers = int(data.get("workers", defaults.workers))
    workers = max(1, min(8, workers))
    timeout = float(data.get("timeout", defaults.timeout))
    timeout = max(5.0, min(120.0, timeout))
    retries = int(data.get("retries", defaults.retries))
    retries = max(0, min(10, retries))

    prefs = GuiPrefs(
        output_dir=str(data.get("output_dir") or defaults.resolved_output_dir()),
        cookie_file=str(data.get("cookie_file") or ""),
        workers=workers,
        page_size=str(data.get("page_size") or defaults.page_size),
        margin=str(data.get("margin") or defaults.margin),
        keep_chapters=bool(data.get("keep_chapters", defaults.keep_chapters)),
        create_subfolder=bool(data.get("create_subfolder", defaults.create_subfolder)),
        resolve_links=bool(data.get("resolve_links", defaults.resolve_links)),
        resume=bool(data.get("resume", defaults.resume)),
        clear_cookies_on_exit=bool(data.get("clear_cookies_on_exit", defaults.clear_cookies_on_exit)),
        show_cookie_setup_on_launch=bool(
            data.get("show_cookie_setup_on_launch", defaults.show_cookie_setup_on_launch)
        ),
        timeout=timeout,
        retries=retries,
    )
    return prefs


def save_prefs(prefs: GuiPrefs, path: Path | None = None) -> None:
    """Save GUI preferences atomically."""
    target = path or (APP_DIR / PREFS_FILENAME)
    tmp = target.with_name(f".{target.name}.tmp")
    try:
        tmp.write_text(json.dumps(asdict(prefs), indent=2), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass


def should_prompt_cookie_setup(*, has_cookies: bool, show_on_launch: bool) -> bool:
    """Return True when the guided cookie setup dialog should appear at startup."""
    return (not has_cookies) and show_on_launch


def save_pasted_cookies(raw: str, dest: Path | None = None) -> tuple[Path, int]:
    """Validate pasted cookies and save them as JSON. Returns ``(path, count)``."""
    cookies = od.parse_cookie_content(raw)
    target = dest or (APP_DIR / "cookies.json")
    target.write_text(json.dumps(cookies, indent=2), encoding="utf-8")
    return target, len(cookies)


def parse_targets_text(raw: str) -> list[str]:
    """Split user input containing one or more Book IDs or URLs."""
    items: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for token in re.split(r"[\s,;]+", stripped):
            token = token.strip()
            if token:
                items.append(token)
    return items


@dataclass
class ChapterState:
    """Live status of one chapter in a queued book."""

    index: int
    title: str
    filename: str
    status: str = "pending"
    detail: str = ""


@dataclass
class QueueItem:
    """Single book entry inside the download queue."""

    raw_target: str
    book_id: str
    item_id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    title: str = ""
    authors: tuple[str, ...] = ()
    status: str = "queued"
    output_path: Path | None = None
    chapters_dir: Path | None = None
    total_chapters: int = 0
    completed_chapters: int = 0
    cached_chapters: int = 0
    failed_chapters: int = 0
    file_size_bytes: int = 0
    page_count: int = 0
    bookmark_count: int = 0
    elapsed_seconds: float = 0.0
    error_message: str = ""
    chapters: list[ChapterState] = field(default_factory=list)
    force_resume: bool = False

    @property
    def display_title(self) -> str:
        return self.title if self.title else self.book_id

    @property
    def pdf_filename(self) -> str:
        if self.output_path is not None:
            return self.output_path.name
        if self.title:
            return f"{od.sanitize_filename(self.title, fallback=self.book_id)}.pdf"
        return "(auto-named from title)"

    @property
    def progress_label(self) -> str:
        if self.total_chapters == 0:
            return "—"
        if self.failed_chapters:
            return f"{self.completed_chapters}/{self.total_chapters} ({self.failed_chapters} failed)"
        return f"{self.completed_chapters}/{self.total_chapters}"

    @property
    def is_retryable(self) -> bool:
        return self.status in ("partial", "stopped", "error")

    def note_label(self) -> str:
        if self.status == "done" and self.output_path is not None:
            size = od.format_bytes(self.file_size_bytes) if self.file_size_bytes else ""
            pages = f"{self.page_count}p" if self.page_count else ""
            meta = ", ".join(p for p in (size, pages) if p)
            return f"{self.output_path.name} ({meta})" if meta else self.output_path.name
        if self.status in ("partial", "error") and self.error_message:
            return self.error_message.splitlines()[0][:120]
        if self.status == "stopped":
            if self.completed_chapters and self.total_chapters:
                return f"Paused at {self.completed_chapters}/{self.total_chapters} (cached for resume)"
            return "Stopped — ready to resume"
        if self.output_path is not None:
            return self.output_path.name
        return "Auto-renamed from book title"

    def prepare_for_retry(self) -> None:
        """Reset book state so failed/incomplete chapters are retried using cache."""
        self.status = "queued"
        self.error_message = ""
        self.failed_chapters = 0
        self.force_resume = True
        for ch in self.chapters:
            if ch.status in ("failed", "cancelled", "rendering", "retrying"):
                ch.status = "pending"
                ch.detail = ""
            elif ch.status == "done":
                ch.status = "cached"
                ch.detail = "Ready in cache"
        self.completed_chapters = sum(1 for ch in self.chapters if ch.status in ("cached", "done"))
        self.cached_chapters = self.completed_chapters


def add_targets_to_queue(
    existing: list[QueueItem],
    raw_targets: list[str],
) -> tuple[list[QueueItem], list[str], list[str]]:
    """Validate and create ``QueueItem`` entries, skipping duplicate book IDs."""
    seen_ids = {item.book_id for item in existing}
    added: list[QueueItem] = []
    duplicates: list[str] = []
    errors: list[str] = []

    for raw in raw_targets:
        try:
            book_id = od.extract_book_id(raw)
        except od.DownloaderError as exc:
            errors.append(f"{raw}: {str(exc).splitlines()[0]}")
            continue
        if book_id in seen_ids:
            duplicates.append(book_id)
            continue
        seen_ids.add(book_id)
        added.append(QueueItem(raw_target=raw, book_id=book_id))

    return added, duplicates, errors


def open_path_in_os(path: Path) -> None:
    """Open a file or folder with the operating system's default handler."""
    target = str(path)
    if sys.platform.startswith("win"):
        os.startfile(target)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", target])
    else:
        subprocess.Popen(["xdg-open", target])


def _choose_ui_font() -> str:
    if sys.platform.startswith("win"):
        return "Segoe UI"
    if sys.platform == "darwin":
        return "Helvetica Neue"
    return "DejaVu Sans"


def converter_supported_extensions() -> tuple[str, ...]:
    """Return sorted supported input extensions for local file-to-PDF conversion."""
    return (
        ".bmp",
        ".csv",
        ".docx",
        ".gif",
        ".htm",
        ".html",
        ".jpeg",
        ".jpg",
        ".md",
        ".ods",
        ".pdf",
        ".png",
        ".tiff",
        ".tsv",
        ".txt",
        ".xls",
        ".xlsx",
    )


def add_unique_paths(existing: list[Path], new_paths: list[Path]) -> tuple[list[Path], int]:
    """Append paths not already in ``existing`` (case-insensitive on Windows). Returns ``(merged, skipped)``."""
    def _key(path: Path) -> str:
        resolved = str(path.expanduser())
        return resolved.lower() if sys.platform.startswith("win") else resolved

    seen = {_key(p) for p in existing}
    merged = list(existing)
    skipped = 0
    for path in new_paths:
        k = _key(path)
        if k in seen:
            skipped += 1
            continue
        seen.add(k)
        merged.append(path)
    return merged, skipped


def reorder_paths(paths: list[Path], index: int, delta: int) -> tuple[list[Path], int]:
    """Move ``paths[index]`` by ``delta`` (-1 up, +1 down). Returns ``(new_list, new_index)``."""
    if not paths or index < 0 or index >= len(paths):
        return list(paths), index
    target = max(0, min(len(paths) - 1, index + delta))
    if target == index:
        return list(paths), index
    updated = list(paths)
    item = updated.pop(index)
    updated.insert(target, item)
    return updated, target


def default_converted_pdf_path(output_dir: Path) -> Path:
    """Return the default output PDF path inside ``output_dir``."""
    return output_dir / "converted.pdf"


def build_output_pdf_path(folder: Path, filename: str, *, fallback: str = "converted") -> Path:
    """Build a safe ``.pdf`` output path inside ``folder`` from a user-entered filename."""
    cleaned = filename.strip()
    if cleaned.lower().endswith(".pdf"):
        cleaned = cleaned[:-4]
    safe_stem = od.sanitize_filename(cleaned, fallback=fallback)
    return folder / f"{safe_stem}.pdf"


# ---------------------------------------------------------------------------
# Cookie manager dialog
# ---------------------------------------------------------------------------


def _build_cookies_dialog(
    app: OreillyDownloaderApp,
    *,
    intro_message: str = "",
    first_run: bool = False,
    on_saved: Callable[[], None] | None = None,
) -> Any:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    existing = getattr(app, "_cookie_dialog", None)
    if existing is not None and existing.winfo_exists():
        existing.lift()
        existing.focus_force()
        return existing

    dialog = tk.Toplevel(app.root)
    app._cookie_dialog = dialog
    dialog.title("Set Up O'Reilly Cookies" if (first_run or not app._cookie_source) else "O'Reilly Cookies")
    dialog.configure(bg=BG_APP)
    dialog.transient(app.root)
    dialog.grab_set()

    def _on_dialog_close() -> None:
        if getattr(app, "_cookie_dialog", None) is dialog:
            app._cookie_dialog = None
        dialog.destroy()

    dialog.protocol("WM_DELETE_WINDOW", _on_dialog_close)

    container = ttk.Frame(dialog, style="App.TFrame", padding=(16, 12, 16, 12))
    container.pack(fill="both", expand=True)

    # Header
    title_text = "Set Up Your O'Reilly Cookies" if (first_run or not app._cookie_source) else "O'Reilly Session Cookies"
    ttk.Label(container, text=title_text, style="Title.TLabel").pack(anchor="w")
    ttk.Label(
        container,
        text=(
            "Follow these 3 quick steps so the app can export books from your active O'Reilly "
            "subscription. Cookies stay local and are automatically cleared when finished or on close."
        ),
        style="Muted.TLabel",
        wraplength=650,
        justify="left",
    ).pack(anchor="w", pady=(2, 8))

    # Contextual notice banner (first run / missing cookies on Start Queue)
    if intro_message:
        banner = tk.Frame(
            container,
            bg="#FFFBEB",
            highlightbackground="#FDE68A",
            highlightthickness=1,
            padx=10,
            pady=6,
        )
        banner.pack(fill="x", pady=(0, 8))
        tk.Label(
            banner,
            text=intro_message,
            bg="#FFFBEB",
            fg="#92400E",
            font=(app.font_family, 9),
            justify="left",
            wraplength=640,
            anchor="w",
        ).pack(fill="x")

    # ---- Bottom controls (packed side="bottom" FIRST so buttons are never clipped!) ----
    footer_wrap = ttk.Frame(container, style="App.TFrame")
    footer_wrap.pack(side="bottom", fill="x", pady=(8, 0))

    show_startup_var = tk.BooleanVar(value=app.prefs.show_cookie_setup_on_launch)

    def on_toggle_startup_pref() -> None:
        app.prefs.show_cookie_setup_on_launch = bool(show_startup_var.get())
        save_prefs(app.prefs, app.prefs_path)

    ttk.Checkbutton(
        footer_wrap,
        text="Show this setup guide on startup when no cookies are found",
        variable=show_startup_var,
        command=on_toggle_startup_pref,
        style="App.TCheckbutton",
    ).pack(anchor="w", pady=(0, 8))

    actions = ttk.Frame(footer_wrap, style="App.TFrame")
    actions.pack(fill="x")

    # ---- Step 1: Sign in ----
    step1_outer = tk.Frame(container, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
    step1_outer.pack(fill="x", pady=(0, 6))
    step1 = ttk.Frame(step1_outer, style="Card.TFrame", padding=(12, 8))
    step1.pack(fill="x")

    step1_row = ttk.Frame(step1, style="Card.TFrame")
    step1_row.pack(fill="x")
    step1_text = ttk.Frame(step1_row, style="Card.TFrame")
    step1_text.pack(side="left", fill="x", expand=True, padx=(0, 10))
    ttk.Label(step1_text, text="1. Sign in to O'Reilly Learning", style="CardLabelBold.TLabel").pack(anchor="w")
    ttk.Label(
        step1_text,
        text="Open learning.oreilly.com in Google Chrome and sign in to your account.",
        style="CardMuted.TLabel",
        wraplength=480,
        justify="left",
    ).pack(anchor="w", pady=(2, 0))

    def on_open_oreilly() -> None:
        try:
            webbrowser.open(OREILLY_LOGIN_URL)
        except Exception as exc:
            messagebox.showerror("Could not open browser", str(exc), parent=dialog)

    ttk.Button(
        step1_row,
        text="Open O'Reilly ↗",
        command=on_open_oreilly,
        style="Secondary.TButton",
    ).pack(side="right", anchor="center")

    # ---- Step 2: Copy console snippet ----
    step2_outer = tk.Frame(container, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
    step2_outer.pack(fill="x", pady=(0, 6))
    step2 = ttk.Frame(step2_outer, style="Card.TFrame", padding=(12, 8))
    step2.pack(fill="x")

    step2_head = ttk.Frame(step2, style="Card.TFrame")
    step2_head.pack(fill="x")
    ttk.Label(step2_head, text="2. Copy your cookies from DevTools", style="CardLabelBold.TLabel").pack(side="left")

    copy_btn_var = tk.StringVar(value="Copy Snippet")

    def on_copy_snippet() -> None:
        dialog.clipboard_clear()
        dialog.clipboard_append(COOKIE_EXPORT_JS)
        dialog.update_idletasks()
        copy_btn_var.set("Copied ✓")
        feedback_var.set("Snippet copied! Paste it into Chrome's DevTools Console and press Enter.")
        feedback_label.configure(fg="#166534")
        dialog.after(2200, lambda: copy_btn_var.set("Copy Snippet") if dialog.winfo_exists() else None)

    ttk.Button(
        step2_head,
        textvariable=copy_btn_var,
        command=on_copy_snippet,
        style="Secondary.TButton",
    ).pack(side="right")

    ttk.Label(
        step2,
        text=(
            "On learning.oreilly.com, press F12 (or Ctrl+Shift+I), click the Console tab, "
            "paste this snippet, and press Enter — it copies your cookies to the clipboard:"
        ),
        style="CardMuted.TLabel",
        wraplength=640,
        justify="left",
    ).pack(anchor="w", pady=(2, 4))

    snippet_box = tk.Text(
        step2,
        height=2,
        wrap="char",
        font=("Consolas" if sys.platform.startswith("win") else "DejaVu Sans Mono", 8),
        relief="flat",
        borderwidth=0,
        highlightthickness=1,
        highlightbackground=BORDER,
        bg=BG_SUBTLE,
        fg=TEXT_PRIMARY,
        padx=8,
        pady=5,
    )
    snippet_box.insert("1.0", COOKIE_EXPORT_JS)
    snippet_box.configure(state="disabled")
    snippet_box.pack(fill="x")

    ttk.Label(
        step2,
        text=(
            "Tip: JavaScript can't read HttpOnly cookies. If O'Reilly later rejects them (401/403), "
            "export cookies as JSON or Netscape cookies.txt using a browser extension like Cookie-Editor."
        ),
        style="CardMuted.TLabel",
        wraplength=640,
        justify="left",
    ).pack(anchor="w", pady=(4, 0))

    # ---- Step 3: Paste or load cookies (fills remaining space between step 2 and footer) ----
    step3_outer = tk.Frame(container, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
    step3_outer.pack(fill="both", expand=True)
    step3 = ttk.Frame(step3_outer, style="Card.TFrame", padding=(12, 8))
    step3.pack(fill="both", expand=True)

    step3_head = ttk.Frame(step3, style="Card.TFrame")
    step3_head.pack(fill="x")
    ttk.Label(step3_head, text="3. Paste cookies here or load a file", style="CardLabelBold.TLabel").pack(side="left")

    path_var = tk.StringVar(value=app.prefs.cookie_file or str(app.detected_cookie_path or ""))

    def on_browse_file() -> None:
        chosen = filedialog.askopenfilename(
            parent=dialog,
            title="Select O'Reilly cookies file",
            filetypes=[
                ("Cookie files", "*.json *.txt"),
                ("JSON files", "*.json"),
                ("Text files", "*.txt"),
                ("All files", "*.*"),
            ],
        )
        if not chosen:
            return
        try:
            cookies, src = od.load_cookies(cookie_file=Path(chosen))
        except od.DownloaderError as exc:
            feedback_var.set(f"Invalid file: {str(exc).splitlines()[0]}")
            feedback_label.configure(fg="#991B1B")
            return
        path_var.set(chosen)
        app.set_cookie_file(chosen, len(cookies), src)
        feedback_var.set(f"Loaded {len(cookies)} cookies from {Path(chosen).name}.")
        feedback_label.configure(fg="#166534")
        if on_saved is not None:
            _on_dialog_close()
            on_saved()

    def on_auto_detect() -> None:
        app.set_cookie_file("", 0, "")
        app.refresh_cookie_status()
        path_var.set(str(app.detected_cookie_path or ""))
        if app._cookie_source:
            feedback_var.set(f"Detected {app._cookie_count} cookies in {Path(app._cookie_source).name}.")
            feedback_label.configure(fg="#166534")
        else:
            feedback_var.set("No cookies file found next to the app yet.")
            feedback_label.configure(fg=TEXT_MUTED)

    def on_paste_clipboard() -> None:
        try:
            clip = dialog.clipboard_get().strip()
        except tk.TclError:
            feedback_var.set("Your clipboard is empty. Copy cookies from Chrome first.")
            feedback_label.configure(fg="#92400E")
            return
        if not clip:
            feedback_var.set("Your clipboard is empty. Copy cookies from Chrome first.")
            feedback_label.configure(fg="#92400E")
            return
        paste_box.delete("1.0", "end")
        paste_box.insert("1.0", clip)
        try:
            parsed = od.parse_cookie_content(clip)
        except od.DownloaderError as exc:
            feedback_var.set(f"Pasted text doesn't look like valid cookies: {str(exc).splitlines()[0]}")
            feedback_label.configure(fg="#991B1B")
            return
        feedback_var.set(f"Valid! Found {len(parsed)} cookies — click Save to finish.")
        feedback_label.configure(fg="#166534")

    ttk.Button(step3_head, text="Auto-detect", command=on_auto_detect, style="Secondary.TButton").pack(side="right")
    ttk.Button(step3_head, text="Browse File…", command=on_browse_file, style="Secondary.TButton").pack(
        side="right", padx=(0, 6)
    )
    ttk.Button(
        step3_head,
        text="Paste from Clipboard",
        command=on_paste_clipboard,
        style="Secondary.TButton",
    ).pack(side="right", padx=(0, 6))

    ttk.Label(
        step3,
        text="Accepts JSON dict, Cookie-Editor array, Netscape cookies.txt, or raw header string.",
        style="CardMuted.TLabel",
    ).pack(anchor="w", pady=(2, 4))

    text_wrap = ttk.Frame(step3, style="Card.TFrame")
    text_wrap.pack(fill="both", expand=True)
    paste_box = tk.Text(
        text_wrap,
        height=4,
        wrap="word",
        font=(app.font_family, 9),
        relief="flat",
        borderwidth=0,
        highlightthickness=1,
        highlightbackground=BORDER_INPUT,
        highlightcolor=ACCENT,
        bg="#FFFFFF",
        fg=TEXT_PRIMARY,
        padx=6,
        pady=6,
    )
    scroll = ttk.Scrollbar(text_wrap, orient="vertical", command=paste_box.yview)
    paste_box.configure(yscrollcommand=scroll.set)
    paste_box.pack(side="left", fill="both", expand=True)
    scroll.pack(side="right", fill="y")

    feedback_var = tk.StringVar(value=app.cookie_summary_text())
    feedback_label = tk.Label(
        step3,
        textvariable=feedback_var,
        bg=BG_CARD,
        fg="#166534" if app._cookie_source else TEXT_MUTED,
        font=(app.font_family, 8),
        justify="left",
        anchor="w",
        wraplength=640,
    )
    feedback_label.pack(fill="x", pady=(5, 0))

    def on_save_pasted() -> None:
        raw = paste_box.get("1.0", "end").strip()
        if not raw:
            feedback_var.set("Paste your O'Reilly cookies above (or click Browse File…).")
            feedback_label.configure(fg="#92400E")
            return
        try:
            dest, count = save_pasted_cookies(raw)
        except od.DownloaderError as exc:
            feedback_var.set(f"Could not parse cookies: {str(exc).splitlines()[0]}")
            feedback_label.configure(fg="#991B1B")
            return
        path_var.set(str(dest))
        app.set_cookie_file(str(dest), count, str(dest))
        paste_box.delete("1.0", "end")
        feedback_var.set(f"Saved {count} cookies to {dest.name}.")
        feedback_label.configure(fg="#166534")
        if on_saved is not None or first_run:
            _on_dialog_close()
            if on_saved is not None:
                on_saved()

    # Populate bottom action bar buttons
    verify_btn = ttk.Button(actions, text="Verify Online", style="Secondary.TButton")

    def on_verify() -> None:
        try:
            cookie_file = Path(app.prefs.cookie_file) if app.prefs.cookie_file else None
            cookies, _ = od.load_cookies(cookie_file=cookie_file)
        except od.DownloaderError as exc:
            feedback_var.set(f"Error: {str(exc).splitlines()[0]}")
            feedback_label.configure(fg="#991B1B")
            return
        verify_btn.configure(state="disabled")
        feedback_var.set("Checking cookies with learning.oreilly.com…")
        feedback_label.configure(fg=TEXT_MUTED)

        def worker() -> None:
            session = od.build_session(cookies)
            try:
                ok, msg = od.verify_cookies_online(session)
            finally:
                session.cookies.clear()
                session.close()
                cookies.clear()

            def done() -> None:
                app.set_cookie_verified(ok, msg)
                if dialog.winfo_exists():
                    verify_btn.configure(state="normal")
                    feedback_var.set(msg)
                    feedback_label.configure(fg="#166534" if ok else "#991B1B")

            app.root.after(0, done)

        threading.Thread(target=worker, daemon=True).start()

    def on_clear_now() -> None:
        paste_box.delete("1.0", "end")
        removed = app.clear_all_cookies(reason="manual clear")
        path_var.set("")
        if removed:
            feedback_var.set(f"Cleared saved cookies: {', '.join(p.name for p in removed)}.")
        else:
            feedback_var.set("No saved cookie files remained; session state cleared.")
        feedback_label.configure(fg=TEXT_MUTED)

    verify_btn.configure(command=on_verify)
    verify_btn.pack(side="left")

    ttk.Button(actions, text="Clear Cookies Now", command=on_clear_now, style="Retry.TButton").pack(
        side="left", padx=(8, 0)
    )

    save_label = "Save & Continue" if (on_saved is not None or first_run) else "Save Cookies"
    save_btn = ttk.Button(actions, text=save_label, command=on_save_pasted, style="Primary.TButton")
    save_btn.pack(side="right")
    cancel_label = "Skip for Now" if first_run else "Close"
    ttk.Button(actions, text=cancel_label, command=_on_dialog_close, style="Secondary.TButton").pack(
        side="right", padx=(0, 8)
    )

    # Auto-fit dialog to its natural content height (clamped to screen) and center over parent
    dialog.update_idletasks()
    screen_w = dialog.winfo_screenwidth()
    screen_h = dialog.winfo_screenheight()
    width = min(max(700, dialog.winfo_reqwidth()), max(600, screen_w - 60))
    height = min(max(620, dialog.winfo_reqheight() + 12), max(520, screen_h - 80))
    parent_x = app.root.winfo_rootx()
    parent_y = app.root.winfo_rooty()
    parent_w = max(app.root.winfo_width(), width)
    parent_h = max(app.root.winfo_height(), height)
    pos_x = max(20, min(parent_x + (parent_w - width) // 2, screen_w - width - 20))
    pos_y = max(20, min(parent_y + (parent_h - height) // 2, screen_h - height - 40))
    dialog.geometry(f"{width}x{height}+{pos_x}+{pos_y}")
    dialog.minsize(min(600, width), min(520, height))

    return dialog


# ---------------------------------------------------------------------------
# Local File-to-PDF Converter dialog
# ---------------------------------------------------------------------------


def _build_converter_dialog(app: OreillyDownloaderApp) -> Any:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    existing = getattr(app, "_converter_dialog", None)
    if existing is not None and existing.winfo_exists():
        existing.lift()
        existing.focus_force()
        return existing

    dialog = tk.Toplevel(app.root)
    app._converter_dialog = dialog
    dialog.title("Convert Local Files to PDF")
    dialog.configure(bg=BG_APP)
    dialog.transient(app.root)
    dialog.grab_set()

    converting = {"active": False}
    installing = {"active": False}
    file_paths: list[Path] = []
    last_output: dict[str, Path | None] = {"path": None}

    def _on_dialog_close() -> None:
        if converting["active"] or installing["active"]:
            messagebox.showinfo(
                "Task Running",
                "Please wait for the current operation to finish.",
                parent=dialog,
            )
            return
        if getattr(app, "_converter_dialog", None) is dialog:
            app._converter_dialog = None
        dialog.destroy()

    dialog.protocol("WM_DELETE_WINDOW", _on_dialog_close)

    import file_converter as fc

    initial_folder = Path(app.output_dir_var.get())
    output_name_var = tk.StringVar(value=default_converted_pdf_path(initial_folder).name)
    output_folder_var = tk.StringVar(value=str(initial_folder))
    output_preview_var = tk.StringVar(value="")
    page_size_var = tk.StringVar(value=app.page_size_var.get() or "letter")
    margin_var = tk.StringVar(value=app.margin_var.get() or "0.6in")
    force_var = tk.BooleanVar(value=False)
    font_var = tk.StringVar(value="")
    status_var = tk.StringVar(value="Add one or more files to merge into a PDF.")

    def _resolved_output_path() -> Path:
        folder = Path(output_folder_var.get().strip() or str(app.output_dir_var.get()))
        return build_output_pdf_path(folder, output_name_var.get())

    def _update_output_preview(*_args: Any) -> None:
        output_preview_var.set(f"Will save to: {_resolved_output_path()}")

    output_name_var.trace_add("write", _update_output_preview)
    output_folder_var.trace_add("write", _update_output_preview)
    _update_output_preview()

    container = ttk.Frame(dialog, style="App.TFrame", padding=(16, 12, 16, 12))
    container.pack(fill="both", expand=True)

    # Pin action bar to bottom so buttons are always visible even when resized
    bottom_bar = ttk.Frame(container, style="App.TFrame")
    bottom_bar.pack(side="bottom", fill="x", pady=(10, 0))

    status_label = ttk.Label(
        bottom_bar,
        textvariable=status_var,
        style="Muted.TLabel",
        wraplength=640,
        justify="left",
    )
    status_label.pack(anchor="w", pady=(0, 8))

    actions = ttk.Frame(bottom_bar, style="App.TFrame")
    actions.pack(fill="x")

    open_pdf_btn = ttk.Button(actions, text="Open PDF", style="Secondary.TButton", state="disabled")
    open_pdf_btn.pack(side="left")

    convert_btn = ttk.Button(actions, text="Convert to PDF", style="Primary.TButton")
    convert_btn.pack(side="right")
    close_btn = ttk.Button(actions, text="Close", command=_on_dialog_close, style="Secondary.TButton")
    close_btn.pack(side="right", padx=(0, 8))

    # Header
    ttk.Label(container, text="Convert Local Files to PDF", style="Title.TLabel").pack(anchor="w")
    ttk.Label(
        container,
        text=(
            "Merge PDF, HTML, text/Markdown, spreadsheets (.csv/.tsv/.xlsx/.xls/.ods), .docx, "
            "and images into one PDF. No O'Reilly cookies required."
        ),
        style="Muted.TLabel",
        wraplength=650,
        justify="left",
    ).pack(anchor="w", pady=(2, 8))

    # Optional LibreOffice warning banner (hidden automatically once installed)
    lo_banner = tk.Frame(container, bg="#FFFBEB", highlightbackground="#FCD34D", highlightthickness=1)
    lo_banner_inner = tk.Frame(lo_banner, bg="#FFFBEB", padx=10, pady=8)
    lo_banner_inner.pack(fill="x")
    tk.Label(
        lo_banner_inner,
        text=(
            f"LibreOffice is not installed — only needed for Office files ({fc.format_office_extensions()}).\n"
            f"No download needed for: {fc.format_non_office_extensions()}"
        ),
        bg="#FFFBEB",
        fg="#92400E",
        justify="left",
        anchor="w",
        font=(app.font_family, 8),
        wraplength=490,
    ).pack(side="left", fill="x", expand=True, padx=(0, 8))
    install_lo_btn = ttk.Button(
        lo_banner_inner,
        text="Install LibreOffice…",
        style="Secondary.TButton",
    )
    install_lo_btn.pack(side="right")

    if fc.find_libreoffice() is None:
        lo_banner.pack(fill="x", pady=(0, 8))

    # Input files card
    files_card = tk.Frame(container, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
    files_card.pack(fill="both", expand=True, pady=(0, 10))
    files_inner = ttk.Frame(files_card, style="Card.TFrame", padding=(12, 10))
    files_inner.pack(fill="both", expand=True)

    ttk.Label(files_inner, text="Input Files (merged in order)", style="CardLabelBold.TLabel").pack(
        anchor="w", pady=(0, 6)
    )

    list_row = ttk.Frame(files_inner, style="Card.TFrame")
    list_row.pack(fill="both", expand=True)

    list_frame = ttk.Frame(list_row, style="Card.TFrame")
    list_frame.pack(side="left", fill="both", expand=True)

    scrollbar = ttk.Scrollbar(list_frame, orient="vertical")
    listbox = tk.Listbox(
        list_frame,
        height=7,
        selectmode="extended",
        activestyle="none",
        bg="#FFFFFF",
        fg=TEXT_PRIMARY,
        selectbackground="#E0E7FF",
        selectforeground="#111827",
        highlightthickness=1,
        highlightbackground=BORDER_INPUT,
        relief="flat",
        font=(app.font_family, 9),
        yscrollcommand=scrollbar.set,
    )
    scrollbar.configure(command=listbox.yview)
    listbox.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")

    btn_col = ttk.Frame(list_row, style="Card.TFrame")
    btn_col.pack(side="right", fill="y", padx=(10, 0))

    def _refresh_list(select_index: int | None = None) -> None:
        listbox.delete(0, "end")
        for path in file_paths:
            listbox.insert("end", str(path))
        if select_index is not None and 0 <= select_index < len(file_paths):
            listbox.selection_clear(0, "end")
            listbox.selection_set(select_index)
            listbox.see(select_index)
        count = len(file_paths)
        if not converting["active"] and not installing["active"]:
            if count == 0:
                status_var.set("Add one or more files to merge into a PDF.")
            elif fc.has_office_inputs(file_paths) and fc.find_libreoffice() is None:
                status_var.set(
                    f"{count} file(s) added. Note: {fc.format_office_extensions()} require LibreOffice "
                    f"(no download needed for {fc.format_non_office_extensions()})."
                )
            else:
                status_var.set(f"{count} file(s) ready to convert.")

    def on_add_files() -> None:
        exts = " ".join(f"*{ext}" for ext in converter_supported_extensions())
        chosen = filedialog.askopenfilenames(
            parent=dialog,
            title="Select files to convert",
            filetypes=[
                ("Supported files", exts),
                ("PDF files", "*.pdf"),
                ("HTML files", "*.html *.htm"),
                ("Text & Markdown", "*.txt *.md"),
                ("Spreadsheets", "*.csv *.tsv *.xlsx *.xls *.ods"),
                ("Images", "*.png *.jpg *.jpeg *.bmp *.gif *.tiff"),
                ("Word Documents", "*.docx"),
                ("All files", "*.*"),
            ],
        )
        if not chosen:
            return
        updated, skipped = add_unique_paths(file_paths, [Path(p) for p in chosen])
        file_paths[:] = updated
        _refresh_list(len(file_paths) - 1 if file_paths else None)
        if skipped and not (fc.has_office_inputs(file_paths) and fc.find_libreoffice() is None):
            status_var.set(f"{len(file_paths)} file(s) ready ({skipped} duplicate skipped).")

    def on_move(delta: int) -> None:
        sel = listbox.curselection()
        if not sel:
            return
        updated, new_idx = reorder_paths(file_paths, sel[0], delta)
        file_paths[:] = updated
        _refresh_list(new_idx)

    def on_remove() -> None:
        sel = sorted(listbox.curselection(), reverse=True)
        if not sel:
            return
        for idx in sel:
            file_paths.pop(idx)
        _refresh_list()

    def on_clear() -> None:
        file_paths.clear()
        _refresh_list()

    add_btn = ttk.Button(btn_col, text="Add Files…", command=on_add_files, style="Secondary.TButton")
    add_btn.pack(fill="x", pady=(0, 6))
    up_btn = ttk.Button(btn_col, text="Move Up", command=lambda: on_move(-1), style="Secondary.TButton")
    up_btn.pack(fill="x", pady=(0, 4))
    down_btn = ttk.Button(btn_col, text="Move Down", command=lambda: on_move(1), style="Secondary.TButton")
    down_btn.pack(fill="x", pady=(0, 8))
    remove_btn = ttk.Button(btn_col, text="Remove", command=on_remove, style="Secondary.TButton")
    remove_btn.pack(fill="x", pady=(0, 4))
    clear_btn = ttk.Button(btn_col, text="Clear", command=on_clear, style="Secondary.TButton")
    clear_btn.pack(fill="x")

    ttk.Label(
        files_inner,
        text=(
            "Each file starts on a new page. .html/.htm uses Chrome; "
            f"{fc.format_office_extensions()} require LibreOffice."
        ),
        style="CardMuted.TLabel",
    ).pack(anchor="w", pady=(6, 0))

    # Output & options card
    opts_card = tk.Frame(container, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
    opts_card.pack(fill="x")
    opts_inner = ttk.Frame(opts_card, style="Card.TFrame", padding=(12, 10))
    opts_inner.pack(fill="x")

    def on_browse_folder() -> None:
        chosen = filedialog.askdirectory(
            parent=dialog,
            title="Choose folder to save PDF",
            initialdir=output_folder_var.get().strip() or str(app.output_dir_var.get()),
        )
        if chosen:
            output_folder_var.set(chosen)

    def on_browse_font() -> None:
        chosen = filedialog.askopenfilename(
            parent=dialog,
            title="Choose Unicode TTF/OTF font",
            filetypes=[("Font files", "*.ttf *.otf"), ("All files", "*.*")],
        )
        if chosen:
            font_var.set(chosen)

    name_row = ttk.Frame(opts_inner, style="Card.TFrame")
    name_row.pack(fill="x", pady=(0, 6))
    ttk.Label(name_row, text="Output name", style="CardLabelBold.TLabel", width=13).pack(side="left")
    ttk.Entry(name_row, textvariable=output_name_var).pack(side="left", fill="x", expand=True, padx=(0, 8))
    ttk.Label(name_row, text="(.pdf added automatically)", style="CardMuted.TLabel").pack(side="left")

    folder_row = ttk.Frame(opts_inner, style="Card.TFrame")
    folder_row.pack(fill="x", pady=(0, 2))
    ttk.Label(folder_row, text="Save folder", style="CardLabelBold.TLabel", width=13).pack(side="left")
    ttk.Entry(folder_row, textvariable=output_folder_var).pack(side="left", fill="x", expand=True, padx=(0, 8))
    ttk.Button(folder_row, text="Browse…", command=on_browse_folder, style="Secondary.TButton").pack(side="left")

    ttk.Label(
        opts_inner,
        textvariable=output_preview_var,
        style="CardMuted.TLabel",
        wraplength=620,
        justify="left",
    ).pack(anchor="w", pady=(0, 8))

    layout_row = ttk.Frame(opts_inner, style="Card.TFrame")
    layout_row.pack(fill="x", pady=(0, 8))
    ttk.Label(layout_row, text="Page size", style="CardLabelBold.TLabel", width=13).pack(side="left")
    ttk.Combobox(
        layout_row,
        textvariable=page_size_var,
        values=("letter", "a4", "legal"),
        width=10,
    ).pack(side="left", padx=(0, 16))
    ttk.Label(layout_row, text="Margin", style="CardLabel.TLabel").pack(side="left", padx=(0, 6))
    ttk.Entry(layout_row, textvariable=margin_var, width=9).pack(side="left", padx=(0, 16))
    ttk.Checkbutton(
        layout_row,
        text="Overwrite existing file",
        variable=force_var,
        style="Card.TCheckbutton",
    ).pack(side="left")

    font_row = ttk.Frame(opts_inner, style="Card.TFrame")
    font_row.pack(fill="x")
    ttk.Label(font_row, text="Font (optional)", style="CardLabel.TLabel", width=13).pack(side="left")
    ttk.Entry(font_row, textvariable=font_var).pack(side="left", fill="x", expand=True, padx=(0, 8))
    ttk.Button(font_row, text="Browse…", command=on_browse_font, style="Secondary.TButton").pack(side="left")

    def _set_busy(busy: bool) -> None:
        state = "disabled" if busy else "normal"
        for btn in (convert_btn, close_btn, add_btn, up_btn, down_btn, remove_btn, clear_btn, install_lo_btn):
            btn.configure(state=state)
        if busy:
            open_pdf_btn.configure(state="disabled")

    def on_open_pdf() -> None:
        target = last_output["path"]
        if target is not None and target.is_file():
            open_path_in_os(target)

    open_pdf_btn.configure(command=on_open_pdf)

    def _run_conversion() -> None:
        inputs_snapshot = list(file_paths)
        out_path = _resolved_output_path()
        page_size = page_size_var.get().strip() or "letter"
        margin = margin_var.get().strip() or "0.6in"
        force = bool(force_var.get())
        font_raw = font_var.get().strip()
        font_path = Path(font_raw) if font_raw else None

        converting["active"] = True
        _set_busy(True)
        status_var.set(f"Converting {len(inputs_snapshot)} file(s)…")

        def _worker() -> None:
            try:
                stats = fc.convert_files_to_pdf(
                    inputs_snapshot,
                    out_path,
                    force=force,
                    page_size=page_size,
                    margin=margin,
                    font_path=font_path,
                )
            except Exception as exc:
                err_msg = str(exc)

                def _on_error() -> None:
                    if not dialog.winfo_exists():
                        return
                    converting["active"] = False
                    _set_busy(False)
                    status_var.set(f"Error: {err_msg}")
                    messagebox.showerror("Conversion Failed", err_msg, parent=dialog)

                dialog.after(0, _on_error)
                return

            def _on_done() -> None:
                if not dialog.winfo_exists():
                    return
                converting["active"] = False
                _set_busy(False)
                last_output["path"] = stats.output_path
                open_pdf_btn.configure(state="normal")
                summary = (
                    f"Done! Saved {stats.page_count} page(s) from {stats.file_count} file(s) "
                    f"({od.format_bytes(stats.file_size_bytes)}) to {stats.output_path.name}"
                )
                status_var.set(summary)
                app._append_log(summary)

            dialog.after(0, _on_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _start_libreoffice_install(*, auto_convert: bool = False) -> None:
        if installing["active"] or converting["active"]:
            return
        cmd = fc.libreoffice_install_command()
        if cmd is None:
            messagebox.showinfo(
                "Manual Install Required",
                fc.missing_libreoffice_message(),
                parent=dialog,
            )
            return

        installing["active"] = True
        _set_busy(True)
        status_var.set(
            f"Installing LibreOffice via {cmd[0]}… (this may take a couple of minutes)."
        )

        def _install_worker() -> None:
            try:
                soffice_path = fc.install_libreoffice()
            except Exception as exc:
                err_msg = str(exc)

                def _on_install_error() -> None:
                    if not dialog.winfo_exists():
                        return
                    installing["active"] = False
                    _set_busy(False)
                    status_var.set(f"LibreOffice install failed: {err_msg.splitlines()[0]}")
                    messagebox.showerror("LibreOffice Install Failed", err_msg, parent=dialog)

                dialog.after(0, _on_install_error)
                return

            def _on_install_done() -> None:
                if not dialog.winfo_exists():
                    return
                installing["active"] = False
                _set_busy(False)
                if lo_banner.winfo_manager():
                    lo_banner.pack_forget()
                app._append_log(f"Installed LibreOffice: {soffice_path}")
                status_var.set("LibreOffice installed successfully.")
                if auto_convert:
                    _run_conversion()

            dialog.after(0, _on_install_done)

        threading.Thread(target=_install_worker, daemon=True).start()

    install_lo_btn.configure(command=lambda: _start_libreoffice_install(auto_convert=False))

    def on_convert() -> None:
        if converting["active"] or installing["active"]:
            return
        if not file_paths:
            messagebox.showwarning("No Files Selected", "Add at least one file to convert.", parent=dialog)
            return

        if fc.has_office_inputs(file_paths) and fc.find_libreoffice() is None:
            should_install = messagebox.askyesno(
                "LibreOffice Required for Office Files",
                (
                    f"One or more selected files are Office documents/spreadsheets "
                    f"({fc.format_office_extensions()}).\n\n"
                    "LibreOffice is required to convert them to PDF while preserving "
                    "their formatting and layout.\n\n"
                    "These file types work without downloading LibreOffice:\n"
                    f"  {fc.format_non_office_extensions()}\n\n"
                    "Would you like the app to install LibreOffice for you now?"
                ),
                parent=dialog,
            )
            if should_install:
                _start_libreoffice_install(auto_convert=True)
            else:
                status_var.set(
                    f"Conversion cancelled — LibreOffice is needed for {fc.format_office_extensions()} "
                    f"(no download needed for {fc.format_non_office_extensions()})."
                )
            return

        _run_conversion()

    convert_btn.configure(command=on_convert)

    # Auto-fit dialog size and center over parent
    dialog.update_idletasks()
    screen_w = dialog.winfo_screenwidth()
    screen_h = dialog.winfo_screenheight()
    width = min(max(720, dialog.winfo_reqwidth()), max(620, screen_w - 60))
    height = min(max(560, dialog.winfo_reqheight() + 12), max(480, screen_h - 80))
    parent_x = app.root.winfo_rootx()
    parent_y = app.root.winfo_rooty()
    parent_w = max(app.root.winfo_width(), width)
    parent_h = max(app.root.winfo_height(), height)
    pos_x = max(20, min(parent_x + (parent_w - width) // 2, screen_w - width - 20))
    pos_y = max(20, min(parent_y + (parent_h - height) // 2, screen_h - height - 40))
    dialog.geometry(f"{width}x{height}+{pos_x}+{pos_y}")
    dialog.minsize(min(620, width), min(480, height))

    return dialog


# ---------------------------------------------------------------------------
# Main Tkinter Application
# ---------------------------------------------------------------------------


class OreillyDownloaderApp:
    """Streamlined desktop queue GUI for O'Reilly PDF Downloader."""

    def __init__(self, root: Any, *, prefs_path: Path | None = None) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.root = root
        self.prefs_path = prefs_path or (APP_DIR / PREFS_FILENAME)
        self.prefs = load_prefs(self.prefs_path)
        self.font_family = _choose_ui_font()

        self.queue_items: list[QueueItem] = []
        self._items_by_id: dict[str, QueueItem] = {}
        self._selected_item_id: str | None = None
        self._active_item_id: str | None = None
        self._user_pinned_selection = False

        self._running = False
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._ui_events: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()

        self.detected_cookie_path: Path | None = None
        self._cookie_count = 0
        self._cookie_source = ""
        self._cookie_ok: bool | None = None
        self._cookie_msg = ""

        # Tkinter variables
        self.target_var = tk.StringVar()
        self.output_dir_var = tk.StringVar(value=str(self.prefs.resolved_output_dir()))
        self.workers_var = tk.IntVar(value=self.prefs.workers)
        self.page_size_var = tk.StringVar(value=self.prefs.page_size)
        self.margin_var = tk.StringVar(value=self.prefs.margin)
        self.keep_chapters_var = tk.BooleanVar(value=self.prefs.keep_chapters)
        self.create_subfolder_var = tk.BooleanVar(value=self.prefs.create_subfolder)
        self.resolve_links_var = tk.BooleanVar(value=self.prefs.resolve_links)
        self.resume_var = tk.BooleanVar(value=self.prefs.resume)
        self.clear_cookies_on_exit_var = tk.BooleanVar(value=self.prefs.clear_cookies_on_exit)
        self.timeout_var = tk.IntVar(value=int(round(self.prefs.timeout)))
        self.retries_var = tk.IntVar(value=self.prefs.retries)

        self.cookie_badge_var = tk.StringVar(value="● Checking…")
        self.status_summary_var = tk.StringVar(value="Ready")
        self.footer_var = tk.StringVar(value="")
        self.chapter_header_var = tk.StringVar(value="Chapters")
        self.chapter_filter_var = tk.StringVar(value="all")
        self.queue_hint_var = tk.StringVar(value="Add one or more Book IDs or URLs above to get started.")

        self._options_visible = False
        self._log_visible = False

        self.root.title("O'Reilly PDF Downloader")
        self.root.geometry("940x680")
        self.root.minsize(760, 540)
        self.root.configure(bg=BG_APP)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._configure_styles()
        self._build_layout()
        self.refresh_cookie_status()
        self._update_controls()
        self._update_footer()

        self.root.after(75, self._drain_ui_events)
        if should_prompt_cookie_setup(
            has_cookies=bool(self._cookie_source),
            show_on_launch=self.prefs.show_cookie_setup_on_launch,
        ):
            self.root.after(200, self._maybe_show_cookie_setup)

    def _maybe_show_cookie_setup(self) -> None:
        if not self.root.winfo_exists():
            return
        if not should_prompt_cookie_setup(
            has_cookies=bool(self._cookie_source),
            show_on_launch=self.prefs.show_cookie_setup_on_launch,
        ):
            return
        _build_cookies_dialog(
            self,
            first_run=True,
            intro_message=(
                "No O'Reilly cookies were detected yet. Grab them once below to start downloading — "
                "or click 'Skip for Now' to explore the queue first."
            ),
        )

    # ------------------------------------------------------------------
    # Styling & layout
    # ------------------------------------------------------------------

    def _configure_styles(self) -> None:
        style = self.ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        f = self.font_family
        style.configure("App.TFrame", background=BG_APP)
        style.configure("Card.TFrame", background=BG_CARD)
        style.configure(
            "CardBorder.TFrame",
            background=BG_CARD,
            borderwidth=1,
            relief="solid",
        )
        style.configure(
            "Title.TLabel",
            background=BG_APP,
            foreground=TEXT_PRIMARY,
            font=(f, 15, "bold"),
        )
        style.configure(
            "Subtitle.TLabel",
            background=BG_APP,
            foreground=TEXT_MUTED,
            font=(f, 9),
        )
        style.configure(
            "SectionTitle.TLabel",
            background=BG_APP,
            foreground=TEXT_PRIMARY,
            font=(f, 10, "bold"),
        )
        style.configure(
            "CardTitle.TLabel",
            background=BG_CARD,
            foreground=TEXT_PRIMARY,
            font=(f, 10, "bold"),
        )
        style.configure(
            "CardLabel.TLabel",
            background=BG_CARD,
            foreground=TEXT_PRIMARY,
            font=(f, 9),
        )
        style.configure(
            "CardLabelBold.TLabel",
            background=BG_CARD,
            foreground=TEXT_PRIMARY,
            font=(f, 9, "bold"),
        )
        style.configure(
            "CardMuted.TLabel",
            background=BG_CARD,
            foreground=TEXT_MUTED,
            font=(f, 8),
        )
        style.configure(
            "Muted.TLabel",
            background=BG_APP,
            foreground=TEXT_MUTED,
            font=(f, 9),
        )
        style.configure(
            "Summary.TLabel",
            background=BG_APP,
            foreground=TEXT_PRIMARY,
            font=(f, 9),
        )
        style.configure(
            "App.TCheckbutton",
            background=BG_APP,
            foreground=TEXT_MUTED,
            font=(f, 8),
        )
        style.map(
            "App.TCheckbutton",
            background=[("active", BG_APP)],
            foreground=[("active", TEXT_PRIMARY)],
        )
        style.configure(
            "Card.TCheckbutton",
            background=BG_CARD,
            foreground=TEXT_PRIMARY,
            font=(f, 9),
        )
        style.map(
            "Card.TCheckbutton",
            background=[("active", BG_CARD)],
        )
        style.configure(
            "Card.TRadiobutton",
            background=BG_CARD,
            foreground=TEXT_MUTED,
            font=(f, 8),
        )
        style.map(
            "Card.TRadiobutton",
            background=[("active", BG_CARD)],
            foreground=[("selected", TEXT_PRIMARY)],
        )
        style.configure(
            "TEntry",
            fieldbackground="#FFFFFF",
            foreground=TEXT_PRIMARY,
            bordercolor=BORDER_INPUT,
            padding=(6, 4),
            font=(f, 9),
        )
        style.configure(
            "Primary.TButton",
            background=ACCENT,
            foreground="#FFFFFF",
            borderwidth=0,
            padding=(14, 6),
            font=(f, 9, "bold"),
        )
        style.map(
            "Primary.TButton",
            background=[("disabled", "#E5E7EB"), ("pressed", ACCENT_PRESSED), ("active", ACCENT_HOVER)],
            foreground=[("disabled", "#9CA3AF")],
        )
        style.configure(
            "Retry.TButton",
            background="#FEF2F2",
            foreground=ACCENT,
            bordercolor=ACCENT,
            borderwidth=1,
            padding=(12, 6),
            font=(f, 9, "bold"),
        )
        style.map(
            "Retry.TButton",
            background=[("disabled", "#F3F4F6"), ("active", "#FEE2E2")],
            foreground=[("disabled", "#9CA3AF")],
            bordercolor=[("disabled", BORDER)],
        )
        style.configure(
            "Secondary.TButton",
            background="#FFFFFF",
            foreground=TEXT_PRIMARY,
            bordercolor=BORDER_INPUT,
            borderwidth=1,
            padding=(10, 5),
            font=(f, 9),
        )
        style.map(
            "Secondary.TButton",
            background=[("disabled", "#F3F4F6"), ("active", "#F3F4F6")],
            foreground=[("disabled", "#9CA3AF")],
        )
        style.configure(
            "Link.TButton",
            background=BG_CARD,
            foreground=TEXT_MUTED,
            borderwidth=0,
            padding=(6, 2),
            font=(f, 8),
        )
        style.map(
            "Link.TButton",
            background=[("active", "#F3F4F6")],
            foreground=[("active", TEXT_PRIMARY), ("disabled", "#CBD2DC")],
        )
        style.configure(
            "Accent.Horizontal.TProgressbar",
            troughcolor="#E5E7EB",
            background=ACCENT,
            borderwidth=0,
            thickness=6,
        )
        style.configure(
            "Queue.Treeview",
            background="#FFFFFF",
            fieldbackground="#FFFFFF",
            foreground=TEXT_PRIMARY,
            borderwidth=0,
            rowheight=28,
            font=(f, 9),
        )
        style.configure(
            "Queue.Treeview.Heading",
            background=BG_SUBTLE,
            foreground=TEXT_MUTED,
            borderwidth=0,
            padding=(6, 5),
            font=(f, 8, "bold"),
        )
        style.map(
            "Queue.Treeview",
            background=[("selected", "#E0E7FF")],
            foreground=[("selected", "#111827")],
        )
        style.configure(
            "Chapters.Treeview",
            background="#FFFFFF",
            fieldbackground="#FFFFFF",
            foreground=TEXT_PRIMARY,
            borderwidth=0,
            rowheight=24,
            font=(f, 9),
        )
        style.configure(
            "Chapters.Treeview.Heading",
            background=BG_SUBTLE,
            foreground=TEXT_MUTED,
            borderwidth=0,
            padding=(6, 4),
            font=(f, 8, "bold"),
        )
        style.map(
            "Chapters.Treeview",
            background=[("selected", "#E0E7FF")],
            foreground=[("selected", "#111827")],
        )
        style.configure("App.TPanedwindow", background=BG_APP)

    def _build_layout(self) -> None:
        tk = self.tk
        ttk = self.ttk

        outer = ttk.Frame(self.root, style="App.TFrame", padding=(16, 14, 16, 10))
        outer.pack(fill="both", expand=True)

        # ---- 1. Header ----
        header = ttk.Frame(outer, style="App.TFrame")
        header.pack(fill="x", pady=(0, 12))

        title_block = ttk.Frame(header, style="App.TFrame")
        title_block.pack(side="left", fill="x", expand=True)
        ttk.Label(title_block, text="O'Reilly PDF Downloader", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            title_block,
            text="Queue books, auto-named by title, with resumable per-chapter progress.",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(1, 0))

        cookie_box = ttk.Frame(header, style="App.TFrame")
        cookie_box.pack(side="right", anchor="e")
        self.cookie_badge_label = tk.Label(
            cookie_box,
            textvariable=self.cookie_badge_var,
            bg="#FFFFFF",
            fg=TEXT_MUTED,
            font=(self.font_family, 8, "bold"),
            padx=10,
            pady=4,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        self.cookie_badge_label.pack(side="left", padx=(0, 8))
        ttk.Button(
            cookie_box,
            text="Convert Files…",
            command=lambda: _build_converter_dialog(self),
            style="Secondary.TButton",
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            cookie_box,
            text="Cookies…",
            command=lambda: _build_cookies_dialog(self),
            style="Secondary.TButton",
        ).pack(side="left")

        # ---- 2. Input & Save Location Card ----
        top_card = tk.Frame(outer, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
        top_card.pack(fill="x", pady=(0, 10))

        card_inner = ttk.Frame(top_card, style="Card.TFrame", padding=(14, 12))
        card_inner.pack(fill="x")

        # Row A: Book ID / URL input
        input_row = ttk.Frame(card_inner, style="Card.TFrame")
        input_row.pack(fill="x", pady=(0, 8))
        ttk.Label(input_row, text="Book ID / URL", style="CardLabelBold.TLabel", width=13).pack(side="left")
        self.target_entry = ttk.Entry(input_row, textvariable=self.target_var)
        self.target_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.target_entry.bind("<Return>", lambda _e: self.add_from_entry())
        self.target_entry.bind("<<Paste>>", self._on_paste_targets)

        ttk.Button(
            input_row,
            text="Add to Queue",
            command=self.add_from_entry,
            style="Primary.TButton",
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            input_row,
            text="Import .txt",
            command=self.import_batch_file,
            style="Secondary.TButton",
        ).pack(side="left")

        # Row B: Download destination
        dest_row = ttk.Frame(card_inner, style="Card.TFrame")
        dest_row.pack(fill="x")
        ttk.Label(dest_row, text="Save to", style="CardLabelBold.TLabel", width=13).pack(side="left")
        self.output_entry = ttk.Entry(dest_row, textvariable=self.output_dir_var)
        self.output_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.output_entry.bind("<FocusOut>", lambda _e: self._sync_prefs_from_ui())
        ttk.Button(
            dest_row,
            text="Browse…",
            command=self.choose_output_dir,
            style="Secondary.TButton",
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            dest_row,
            text="Open Folder",
            command=self.open_output_dir,
            style="Secondary.TButton",
        ).pack(side="left", padx=(0, 6))
        self.options_toggle_btn = ttk.Button(
            dest_row,
            text="Options ▾",
            command=self.toggle_options,
            style="Secondary.TButton",
        )
        self.options_toggle_btn.pack(side="left")

        # Row C: Output mode (always consolidated PDF, optional individual chapter PDFs)
        mode_row = ttk.Frame(card_inner, style="Card.TFrame")
        mode_row.pack(fill="x", pady=(8, 0))
        ttk.Label(mode_row, text="Output", style="CardLabelBold.TLabel", width=13).pack(side="left")
        ttk.Checkbutton(
            mode_row,
            text="Also save individual chapter PDFs",
            variable=self.keep_chapters_var,
            style="Card.TCheckbutton",
            command=self._sync_prefs_from_ui,
        ).pack(side="left", padx=(0, 12))
        ttk.Label(
            mode_row,
            text="Combines all pages into one PDF named by book title (temp cache auto-deletes when done).",
            style="CardMuted.TLabel",
        ).pack(side="left")

        # Collapsible Options Panel (hidden by default)
        self.options_frame = ttk.Frame(card_inner, style="Card.TFrame", padding=(0, 10, 0, 0))
        ttk.Separator(self.options_frame, orient="horizontal").pack(fill="x", pady=(0, 10))

        opt_row1 = ttk.Frame(self.options_frame, style="Card.TFrame")
        opt_row1.pack(fill="x", pady=(0, 6))
        ttk.Label(opt_row1, text="Workers", style="CardLabel.TLabel").pack(side="left")
        ttk.Spinbox(opt_row1, from_=1, to=8, width=4, textvariable=self.workers_var).pack(
            side="left", padx=(6, 16)
        )
        ttk.Label(opt_row1, text="Page size", style="CardLabel.TLabel").pack(side="left")
        ttk.Combobox(
            opt_row1,
            values=("letter", "a4", "legal"),
            width=8,
            state="readonly",
            textvariable=self.page_size_var,
        ).pack(side="left", padx=(6, 16))
        ttk.Label(opt_row1, text="Margin", style="CardLabel.TLabel").pack(side="left")
        ttk.Entry(opt_row1, width=7, textvariable=self.margin_var).pack(side="left", padx=(6, 16))
        ttk.Label(opt_row1, text="Timeout (s)", style="CardLabel.TLabel").pack(side="left")
        ttk.Spinbox(opt_row1, from_=5, to=120, width=5, textvariable=self.timeout_var).pack(
            side="left", padx=(6, 16)
        )
        ttk.Label(opt_row1, text="Retries", style="CardLabel.TLabel").pack(side="left")
        ttk.Spinbox(opt_row1, from_=0, to=10, width=4, textvariable=self.retries_var).pack(side="left", padx=(6, 0))

        opt_row2 = ttk.Frame(self.options_frame, style="Card.TFrame")
        opt_row2.pack(fill="x")
        ttk.Checkbutton(
            opt_row2,
            text="Put each book in its own folder",
            variable=self.create_subfolder_var,
            style="Card.TCheckbutton",
            command=self._sync_prefs_from_ui,
        ).pack(side="left", padx=(0, 16))
        ttk.Checkbutton(
            opt_row2,
            text="Resolve internal links",
            variable=self.resolve_links_var,
            style="Card.TCheckbutton",
            command=self._sync_prefs_from_ui,
        ).pack(side="left", padx=(0, 16))
        ttk.Checkbutton(
            opt_row2,
            text="Auto-resume cache",
            variable=self.resume_var,
            style="Card.TCheckbutton",
            command=self._sync_prefs_from_ui,
        ).pack(side="left", padx=(0, 16))
        ttk.Checkbutton(
            opt_row2,
            text="Clear cookies when finished / on close",
            variable=self.clear_cookies_on_exit_var,
            style="Card.TCheckbutton",
            command=self._sync_prefs_from_ui,
        ).pack(side="left")

        # ---- 3. Action bar & Progress ----
        action_bar = ttk.Frame(outer, style="App.TFrame")
        action_bar.pack(fill="x", pady=(0, 6))

        self.start_btn = ttk.Button(
            action_bar, text="Start Queue", command=self.start_queue, style="Primary.TButton"
        )
        self.start_btn.pack(side="left", padx=(0, 8))

        self.stop_btn = ttk.Button(
            action_bar, text="Stop", command=self.stop_queue, style="Secondary.TButton"
        )
        self.stop_btn.pack(side="left", padx=(0, 8))

        self.retry_btn = ttk.Button(
            action_bar, text="Retry Failed", command=self.retry_failed, style="Retry.TButton"
        )
        self.retry_btn.pack(side="left", padx=(0, 8))

        self.clear_done_btn = ttk.Button(
            action_bar, text="Clear Done", command=self.clear_done, style="Secondary.TButton"
        )
        self.clear_done_btn.pack(side="left")

        ttk.Label(action_bar, textvariable=self.status_summary_var, style="Summary.TLabel").pack(side="right")

        self.progress_bar = ttk.Progressbar(
            outer,
            mode="determinate",
            maximum=100.0,
            style="Accent.Horizontal.TProgressbar",
        )
        self.progress_bar.pack(fill="x", pady=(0, 10))

        # ---- 4. Resizable split pane: Queue + Per-Chapter Progress ----
        paned = ttk.PanedWindow(outer, orient="vertical", style="App.TPanedwindow")
        paned.pack(fill="both", expand=True)

        # Top pane: Book Queue card
        queue_card = tk.Frame(paned, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
        paned.add(queue_card, weight=3)

        q_head = ttk.Frame(queue_card, style="Card.TFrame", padding=(12, 8, 10, 6))
        q_head.pack(fill="x")
        ttk.Label(q_head, text="Book Queue", style="CardTitle.TLabel").pack(side="left")
        ttk.Label(q_head, textvariable=self.queue_hint_var, style="CardMuted.TLabel").pack(
            side="left", padx=(10, 0)
        )

        self.remove_btn = ttk.Button(q_head, text="Remove", command=self.remove_selected, style="Link.TButton")
        self.remove_btn.pack(side="right")
        self.retry_selected_btn = ttk.Button(
            q_head, text="Retry Book", command=self.retry_selected, style="Link.TButton"
        )
        self.retry_selected_btn.pack(side="right", padx=(0, 4))
        self.open_pdf_btn = ttk.Button(
            q_head, text="Open PDF", command=self.open_selected_pdf, style="Link.TButton"
        )
        self.open_pdf_btn.pack(side="right", padx=(0, 4))

        q_body = ttk.Frame(queue_card, style="Card.TFrame")
        q_body.pack(fill="both", expand=True, padx=(1, 1), pady=(0, 1))

        self.queue_tree = ttk.Treeview(
            q_body,
            columns=("title", "book_id", "status", "chapters", "output"),
            show="headings",
            selectmode="browse",
            style="Queue.Treeview",
        )
        self.queue_tree.heading("title", text="Book Title", anchor="w")
        self.queue_tree.heading("book_id", text="ID", anchor="w")
        self.queue_tree.heading("status", text="Status", anchor="center")
        self.queue_tree.heading("chapters", text="Chapters", anchor="center")
        self.queue_tree.heading("output", text="PDF File / Note", anchor="w")

        self.queue_tree.column("title", width=270, minwidth=150, anchor="w", stretch=True)
        self.queue_tree.column("book_id", width=115, minwidth=95, anchor="w", stretch=False)
        self.queue_tree.column("status", width=95, minwidth=80, anchor="center", stretch=False)
        self.queue_tree.column("chapters", width=105, minwidth=80, anchor="center", stretch=False)
        self.queue_tree.column("output", width=280, minwidth=160, anchor="w", stretch=True)

        q_scroll = ttk.Scrollbar(q_body, orient="vertical", command=self.queue_tree.yview)
        self.queue_tree.configure(yscrollcommand=q_scroll.set)
        self.queue_tree.pack(side="left", fill="both", expand=True)
        q_scroll.pack(side="right", fill="y")

        for status_key, (_, fg, bg) in STATUS_STYLES.items():
            self.queue_tree.tag_configure(status_key, foreground=fg, background=bg)

        self.queue_tree.bind("<<TreeviewSelect>>", self._on_queue_select)
        self.queue_tree.bind("<Double-1>", lambda _e: self.open_selected_pdf())
        self.queue_tree.bind("<Delete>", lambda _e: self.remove_selected())
        self._build_queue_context_menu()

        # Bottom pane: Chapter Progress card
        ch_card = tk.Frame(paned, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
        paned.add(ch_card, weight=2)

        ch_head = ttk.Frame(ch_card, style="Card.TFrame", padding=(12, 8, 10, 6))
        ch_head.pack(fill="x")
        ttk.Label(ch_head, textvariable=self.chapter_header_var, style="CardTitle.TLabel").pack(side="left")

        filter_box = ttk.Frame(ch_head, style="Card.TFrame")
        filter_box.pack(side="right")
        for label, value in (("All", "all"), ("Failed", "failed"), ("Active", "active")):
            ttk.Radiobutton(
                filter_box,
                text=label,
                value=value,
                variable=self.chapter_filter_var,
                command=self._refresh_chapters_view,
                style="Card.TRadiobutton",
            ).pack(side="left", padx=(6, 0))

        ch_body = ttk.Frame(ch_card, style="Card.TFrame")
        ch_body.pack(fill="both", expand=True, padx=(1, 1), pady=(0, 1))

        self.chapter_tree = ttk.Treeview(
            ch_body,
            columns=("num", "title", "status", "detail"),
            show="headings",
            selectmode="browse",
            style="Chapters.Treeview",
        )
        self.chapter_tree.heading("num", text="#", anchor="center")
        self.chapter_tree.heading("title", text="Chapter", anchor="w")
        self.chapter_tree.heading("status", text="Status", anchor="center")
        self.chapter_tree.heading("detail", text="Details", anchor="w")

        self.chapter_tree.column("num", width=48, minwidth=40, anchor="center", stretch=False)
        self.chapter_tree.column("title", width=380, minwidth=180, anchor="w", stretch=True)
        self.chapter_tree.column("status", width=95, minwidth=78, anchor="center", stretch=False)
        self.chapter_tree.column("detail", width=300, minwidth=120, anchor="w", stretch=True)

        ch_scroll = ttk.Scrollbar(ch_body, orient="vertical", command=self.chapter_tree.yview)
        self.chapter_tree.configure(yscrollcommand=ch_scroll.set)
        self.chapter_tree.pack(side="left", fill="both", expand=True)
        ch_scroll.pack(side="right", fill="y")

        for status_key, (_, fg, bg) in STATUS_STYLES.items():
            self.chapter_tree.tag_configure(status_key, foreground=fg, background=bg)

        # ---- 5. Collapsible Log Drawer + Footer ----
        self.log_frame = tk.Frame(outer, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
        log_inner = ttk.Frame(self.log_frame, style="Card.TFrame", padding=6)
        log_inner.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            log_inner,
            height=6,
            wrap="word",
            state="disabled",
            font=(self.font_family, 8),
            bg="#FFFFFF",
            fg=TEXT_PRIMARY,
            borderwidth=0,
            highlightthickness=0,
        )
        log_scroll = ttk.Scrollbar(log_inner, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

        footer = ttk.Frame(outer, style="App.TFrame", padding=(0, 8, 0, 0))
        footer.pack(fill="x")
        ttk.Label(footer, textvariable=self.footer_var, style="Muted.TLabel").pack(side="left")
        self.log_toggle_btn = ttk.Button(
            footer, text="Show Log ▾", command=self.toggle_log, style="Secondary.TButton"
        )
        self.log_toggle_btn.pack(side="right")

    def _build_queue_context_menu(self) -> None:
        tk = self.tk
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Open PDF", command=self.open_selected_pdf)
        menu.add_command(label="Open Folder", command=self.open_selected_folder)
        menu.add_separator()
        menu.add_command(label="Retry Book (Resume)", command=self.retry_selected)
        menu.add_command(label="Remove from Queue", command=self.remove_selected)

        def show_menu(event: Any) -> None:
            row_id = self.queue_tree.identify_row(event.y)
            if row_id:
                self.queue_tree.selection_set(row_id)
                self._selected_item_id = row_id
                self._user_pinned_selection = True
                self._refresh_chapters_view()
                menu.tk_popup(event.x_root, event.y_root)

        self.queue_tree.bind("<Button-3>", show_menu)
        if sys.platform == "darwin":
            self.queue_tree.bind("<Button-2>", show_menu)

    # ------------------------------------------------------------------
    # Cookies & preferences helpers
    # ------------------------------------------------------------------

    def cookie_summary_text(self) -> str:
        if not self._cookie_source:
            return (
                "No cookies file found yet. Select cookies.json / cookies.txt or paste your "
                "O'Reilly session cookies below."
            )
        base = f"Loaded {self._cookie_count} cookies from {self._cookie_source}"
        if self._cookie_msg:
            return f"{base}\n{self._cookie_msg}"
        return base

    def refresh_cookie_status(self) -> None:
        self._cookie_ok = None
        self._cookie_msg = ""
        self.detected_cookie_path = od.find_default_cookie_file([APP_DIR, Path.cwd()])
        explicit = Path(self.prefs.cookie_file) if self.prefs.cookie_file else None
        try:
            cookies, src = od.load_cookies(cookie_file=explicit)
        except od.DownloaderError as exc:
            self._cookie_count = 0
            self._cookie_source = ""
            self._cookie_ok = False
            self._cookie_msg = str(exc).splitlines()[0]
            self.cookie_badge_var.set("● Cookies needed")
            self.cookie_badge_label.configure(fg="#991B1B", bg="#FEF2F2", highlightbackground="#FECACA")
            self._update_footer()
            return

        self._cookie_count = len(cookies)
        self._cookie_source = src
        short_name = Path(src).name
        self.cookie_badge_var.set(f"● {short_name} ({len(cookies)})")
        self.cookie_badge_label.configure(fg="#166534", bg="#ECFDF3", highlightbackground="#BBF7D0")
        self._update_footer()

    def set_cookie_file(self, path_str: str, count: int, source: str) -> None:
        self.prefs.cookie_file = path_str
        save_prefs(self.prefs, self.prefs_path)
        self._cookie_ok = None
        self._cookie_msg = ""
        if path_str and count:
            self._cookie_count = count
            self._cookie_source = source
            self.cookie_badge_var.set(f"● {Path(source).name} ({count})")
            self.cookie_badge_label.configure(fg="#166534", bg="#ECFDF3", highlightbackground="#BBF7D0")
        self._update_footer()

    def set_cookie_verified(self, ok: bool, msg: str) -> None:
        self._cookie_ok = ok
        self._cookie_msg = msg
        if ok:
            self.cookie_badge_var.set("● Cookies verified")
            self.cookie_badge_label.configure(fg="#166534", bg="#ECFDF3", highlightbackground="#BBF7D0")
        else:
            self.cookie_badge_var.set("● Cookies rejected")
            self.cookie_badge_label.configure(fg="#991B1B", bg="#FEF2F2", highlightbackground="#FECACA")
        self._append_log(f"[Cookies] {msg}")

    def clear_all_cookies(self, *, reason: str = "") -> list[Path]:
        """Wipe saved cookie files, clear saved cookie path, and reset UI cookie state."""
        explicit: list[Path] = []
        if self.prefs.cookie_file:
            explicit.append(Path(self.prefs.cookie_file))
        if self._cookie_source:
            src_path = Path(self._cookie_source)
            if src_path.is_file():
                explicit.append(src_path)

        removed = od.clear_saved_cookies(
            explicit_paths=explicit,
            search_dirs=[APP_DIR, Path.cwd()],
        )
        self.prefs.cookie_file = ""
        self._cookie_source = ""
        self._cookie_count = 0
        self._cookie_ok = None
        self._cookie_msg = ""
        self.detected_cookie_path = None
        save_prefs(self.prefs, self.prefs_path)

        self.cookie_badge_var.set("● Cookies cleared")
        self.cookie_badge_label.configure(fg=TEXT_MUTED, bg="#F3F4F6", highlightbackground=BORDER)
        detail = f" ({', '.join(p.name for p in removed)})" if removed else ""
        prefix = f"Final step ({reason}): " if reason else ""
        self._append_log(f"{prefix}cleared all cookie data{detail}.")
        self._update_footer()
        return removed

    def _sync_prefs_from_ui(self) -> None:
        out_dir = self.output_dir_var.get().strip()
        if out_dir:
            self.prefs.output_dir = out_dir
        try:
            self.prefs.workers = max(1, min(8, int(self.workers_var.get())))
        except (ValueError, self.tk.TclError):
            self.prefs.workers = 2
        self.prefs.page_size = self.page_size_var.get().strip() or "letter"
        self.prefs.margin = self.margin_var.get().strip() or "0.6in"
        try:
            self.prefs.timeout = max(5.0, min(120.0, float(self.timeout_var.get())))
        except (ValueError, self.tk.TclError):
            self.prefs.timeout = 20.0
        try:
            self.prefs.retries = max(0, min(10, int(self.retries_var.get())))
        except (ValueError, self.tk.TclError):
            self.prefs.retries = 2
        self.prefs.keep_chapters = bool(self.keep_chapters_var.get())
        self.prefs.create_subfolder = bool(self.create_subfolder_var.get())
        self.prefs.resolve_links = bool(self.resolve_links_var.get())
        self.prefs.resume = bool(self.resume_var.get())
        self.prefs.clear_cookies_on_exit = bool(self.clear_cookies_on_exit_var.get())
        save_prefs(self.prefs, self.prefs_path)
        self._update_footer()

    # ------------------------------------------------------------------
    # UI toggles & actions
    # ------------------------------------------------------------------

    def toggle_options(self) -> None:
        if self._options_visible:
            self.options_frame.pack_forget()
            self.options_toggle_btn.configure(text="Options ▾")
            self._options_visible = False
        else:
            self.options_frame.pack(fill="x")
            self.options_toggle_btn.configure(text="Options ▴")
            self._options_visible = True

    def toggle_log(self) -> None:
        if self._log_visible:
            self.log_frame.pack_forget()
            self.log_toggle_btn.configure(text="Show Log ▾")
            self._log_visible = False
        else:
            self.log_frame.pack(fill="x", pady=(8, 0), before=self.log_toggle_btn.master)
            self.log_toggle_btn.configure(text="Hide Log ▴")
            self._log_visible = True

    def _on_paste_targets(self, _event: Any) -> str | None:
        try:
            clipboard = self.root.clipboard_get()
        except self.tk.TclError:
            return None
        if "\n" in clipboard or "\r" in clipboard:
            flattened = " ".join(parse_targets_text(clipboard))
            if self.target_entry.selection_present():
                self.target_entry.delete("sel.first", "sel.last")
            self.target_entry.insert("insert", flattened)
            return "break"
        return None

    def add_from_entry(self) -> None:
        from tkinter import messagebox

        raw = self.target_var.get().strip()
        if not raw:
            return
        tokens = parse_targets_text(raw)
        added, duplicates, errors = add_targets_to_queue(self.queue_items, tokens)
        self._insert_queue_items(added)
        if added:
            self.target_var.set("")
            self._append_log(f"Added {len(added)} book(s) to queue.")
        if duplicates:
            self._append_log(f"Skipped duplicate book ID(s): {', '.join(duplicates)}")
        if errors:
            messagebox.showwarning("Some entries could not be added", "\n".join(errors), parent=self.root)
        self._update_controls()

    def import_batch_file(self) -> None:
        from tkinter import filedialog, messagebox

        chosen = filedialog.askopenfilename(
            parent=self.root,
            title="Import batch book list",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if not chosen:
            return
        try:
            raw_targets = od.load_batch_ids(Path(chosen))
        except od.DownloaderError as exc:
            messagebox.showerror("Import failed", str(exc), parent=self.root)
            return
        added, duplicates, errors = add_targets_to_queue(self.queue_items, raw_targets)
        self._insert_queue_items(added)
        parts = [f"Imported {len(added)} book(s) from {Path(chosen).name}."]
        if duplicates:
            parts.append(f"Skipped {len(duplicates)} duplicate(s).")
        if errors:
            parts.append(f"Ignored {len(errors)} invalid line(s).")
        self._append_log(" ".join(parts))
        if errors:
            messagebox.showwarning("Some lines were skipped", "\n".join(errors[:10]), parent=self.root)
        self._update_controls()

    def _insert_queue_items(self, items: list[QueueItem]) -> None:
        for item in items:
            self.queue_items.append(item)
            self._items_by_id[item.item_id] = item
            self.queue_tree.insert(
                "",
                "end",
                iid=item.item_id,
                values=self._queue_row_values(item),
                tags=(item.status,),
            )
        if items and self._selected_item_id is None:
            self.queue_tree.selection_set(items[0].item_id)
            self._selected_item_id = items[0].item_id
            self._refresh_chapters_view()

    def _queue_row_values(self, item: QueueItem) -> tuple[str, str, str, str, str]:
        label = STATUS_STYLES.get(item.status, (item.status.title(), TEXT_PRIMARY, BG_CARD))[0]
        return (
            item.display_title,
            item.book_id,
            label,
            item.progress_label,
            item.note_label(),
        )

    def _update_queue_row(self, item: QueueItem) -> None:
        if self.queue_tree.exists(item.item_id):
            self.queue_tree.item(
                item.item_id,
                values=self._queue_row_values(item),
                tags=(item.status,),
            )

    def choose_output_dir(self) -> None:
        from tkinter import filedialog

        current = self.output_dir_var.get().strip() or str(self.prefs.resolved_output_dir())
        chosen = filedialog.askdirectory(parent=self.root, title="Choose download folder", initialdir=current)
        if chosen:
            self.output_dir_var.set(chosen)
            self._sync_prefs_from_ui()

    def open_output_dir(self) -> None:
        from tkinter import messagebox

        folder = Path(self.output_dir_var.get().strip() or self.prefs.resolved_output_dir())
        folder.mkdir(parents=True, exist_ok=True)
        try:
            open_path_in_os(folder)
        except Exception as exc:
            messagebox.showerror("Could not open folder", str(exc), parent=self.root)

    def open_selected_pdf(self) -> None:
        from tkinter import messagebox

        item = self._items_by_id.get(self._selected_item_id or "")
        if item is None or item.output_path is None or not item.output_path.is_file():
            return
        try:
            open_path_in_os(item.output_path)
        except Exception as exc:
            messagebox.showerror("Could not open PDF", str(exc), parent=self.root)

    def open_selected_folder(self) -> None:
        from tkinter import messagebox

        item = self._items_by_id.get(self._selected_item_id or "")
        folder = (
            item.output_path.parent
            if item is not None and item.output_path is not None and item.output_path.parent.is_dir()
            else Path(self.output_dir_var.get().strip() or self.prefs.resolved_output_dir())
        )
        folder.mkdir(parents=True, exist_ok=True)
        try:
            open_path_in_os(folder)
        except Exception as exc:
            messagebox.showerror("Could not open folder", str(exc), parent=self.root)

    def remove_selected(self) -> None:
        item = self._items_by_id.get(self._selected_item_id or "")
        if item is None:
            return
        if self._running and item.item_id == self._active_item_id:
            return
        self.queue_items = [it for it in self.queue_items if it.item_id != item.item_id]
        self._items_by_id.pop(item.item_id, None)
        if self.queue_tree.exists(item.item_id):
            self.queue_tree.delete(item.item_id)
        self._selected_item_id = None
        if self.queue_items:
            first_id = self.queue_items[0].item_id
            self.queue_tree.selection_set(first_id)
            self._selected_item_id = first_id
        self._refresh_chapters_view()
        self._update_controls()

    def clear_done(self) -> None:
        kept: list[QueueItem] = []
        for item in self.queue_items:
            if item.status == "done":
                self._items_by_id.pop(item.item_id, None)
                if self.queue_tree.exists(item.item_id):
                    self.queue_tree.delete(item.item_id)
            else:
                kept.append(item)
        self.queue_items = kept
        if self._selected_item_id not in self._items_by_id:
            self._selected_item_id = kept[0].item_id if kept else None
            if self._selected_item_id:
                self.queue_tree.selection_set(self._selected_item_id)
        self._refresh_chapters_view()
        self._update_controls()

    def retry_failed(self) -> None:
        retried = 0
        for item in self.queue_items:
            if item.is_retryable:
                item.prepare_for_retry()
                self._update_queue_row(item)
                retried += 1
        if retried:
            self._append_log(f"Re-queued {retried} failed/stopped book(s) with resume enabled.")
            self._refresh_chapters_view()
            self._update_controls()
            if not self._running:
                self.start_queue()

    def retry_selected(self) -> None:
        item = self._items_by_id.get(self._selected_item_id or "")
        if item is None or not item.is_retryable:
            return
        if self._running and item.item_id == self._active_item_id:
            return
        item.prepare_for_retry()
        self._update_queue_row(item)
        self._refresh_chapters_view()
        self._update_controls()
        if not self._running:
            self.start_queue()

    # ------------------------------------------------------------------
    # Queue execution (background thread + event queue)
    # ------------------------------------------------------------------

    def start_queue(self) -> None:
        from tkinter import messagebox

        if self._running:
            return

        # If user pressed Start with text sitting in the entry box, add it automatically
        if self.target_var.get().strip():
            self.add_from_entry()

        pending = [item for item in self.queue_items if item.status == "queued"]
        if not pending:
            if any(item.is_retryable for item in self.queue_items):
                self.retry_failed()
            else:
                messagebox.showinfo(
                    "Queue is empty",
                    "Add one or more Book IDs or URLs before starting.",
                    parent=self.root,
                )
            return

        self._sync_prefs_from_ui()
        explicit_cookie = Path(self.prefs.cookie_file) if self.prefs.cookie_file else None
        try:
            cookies, src = od.load_cookies(cookie_file=explicit_cookie)
        except od.DownloaderError:
            _build_cookies_dialog(
                self,
                intro_message=(
                    "O'Reilly cookies are needed before downloading. Follow the 3 steps below "
                    "and your queue will start automatically once saved."
                ),
                on_saved=self.start_queue,
            )
            return

        output_dir = Path(self.prefs.output_dir or self.prefs.resolved_output_dir())
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("Invalid save folder", f"Cannot use {output_dir}:\n{exc}", parent=self.root)
            return

        self._running = True
        self._stop_event.clear()
        self._user_pinned_selection = False
        self._append_log(
            f"Starting queue ({len(pending)} book(s), {self.prefs.workers} worker(s), saving to {output_dir})."
        )
        self._update_controls()

        settings = GuiPrefs(**asdict(self.prefs))
        self._worker_thread = threading.Thread(
            target=self._run_queue_worker,
            args=(cookies, src, settings, output_dir),
            daemon=True,
        )
        self._worker_thread.start()

    def stop_queue(self) -> None:
        if not self._running:
            return
        self._stop_event.set()
        self.stop_btn.configure(state="disabled")
        self.status_summary_var.set("Stopping after current page…")
        self._append_log("Stop requested — finishing active page(s); completed chapters remain cached.")

    def _run_queue_worker(
        self,
        cookies: dict[str, str],
        cookie_src: str,
        settings: GuiPrefs,
        output_dir: Path,
    ) -> None:
        session = od.build_session(cookies)
        try:
            while not self._stop_event.is_set():
                # Pull the next queued item from current queue list snapshot
                next_item = next((it for it in list(self.queue_items) if it.status == "queued"), None)
                if next_item is None:
                    break
                self._process_single_item(next_item, session, cookies, settings, output_dir)
        finally:
            session.cookies.clear()
            session.close()
            cookies.clear()
            self._ui_events.put(("queue_finished", {"stopped": self._stop_event.is_set(), "src": cookie_src}))

    def _process_single_item(
        self,
        item: QueueItem,
        session: Any,
        cookies: dict[str, str],
        settings: GuiPrefs,
        output_dir: Path,
    ) -> None:
        t0 = time.monotonic()
        self._ui_events.put(("book_fetching", {"item_id": item.item_id}))
        try:
            book = od.fetch_book(item.book_id, session)
            pdf_path, chapters_dir = od.resolve_book_output_paths(
                book,
                output_dir=output_dir,
                use_id_name=False,
                no_subfolder=not settings.create_subfolder,
                keep_chapters=settings.keep_chapters,
            )
            self._ui_events.put(
                (
                    "book_meta",
                    {
                        "item_id": item.item_id,
                        "title": book.title,
                        "authors": book.authors,
                        "output_path": pdf_path,
                        "chapters_dir": chapters_dir,
                        "chapters": [
                            ChapterState(index=i, title=ch.title, filename=ch.filename)
                            for i, ch in enumerate(book.chapters)
                        ],
                    },
                )
            )

            def on_chapter_event(
                stats: od.RenderStats,
                idx: int,
                chapter: od.Chapter,
                status: str,
                detail: str,
            ) -> None:
                self._ui_events.put(
                    (
                        "chapter_event",
                        {
                            "item_id": item.item_id,
                            "index": idx,
                            "title": chapter.title,
                            "status": status,
                            "detail": detail,
                            "completed": stats.completed,
                            "cached": stats.cached,
                            "failed": len(stats.failures),
                            "total": stats.total,
                            "elapsed": time.monotonic() - stats.start_time,
                        },
                    )
                )

            def on_log(msg: str) -> None:
                self._ui_events.put(("log_message", {"message": msg}))

            pdf_paths, render_stats = od.render_chapters(
                book,
                cookies,
                chapters_dir,
                workers=settings.workers,
                timeout=settings.timeout,
                retries=settings.retries,
                resume=settings.resume or item.force_resume,
                page_size=settings.page_size,
                margin=settings.margin,
                on_chapter_event=on_chapter_event,
                on_log=on_log,
                stop_event=self._stop_event,
            )

            if render_stats.failures:
                first_err = render_stats.failures[0][2]
                self._ui_events.put(
                    (
                        "book_done",
                        {
                            "item_id": item.item_id,
                            "status": "partial",
                            "error": f"{len(render_stats.failures)} chapter(s) failed: {first_err}",
                            "failed": len(render_stats.failures),
                            "rendered": render_stats.rendered,
                            "cached": render_stats.cached,
                            "elapsed": time.monotonic() - t0,
                        },
                    )
                )
                return

            if render_stats.cancelled or self._stop_event.is_set():
                self._ui_events.put(
                    (
                        "book_done",
                        {
                            "item_id": item.item_id,
                            "status": "stopped",
                            "error": "",
                            "rendered": render_stats.rendered,
                            "cached": render_stats.cached,
                            "elapsed": time.monotonic() - t0,
                        },
                    )
                )
                return

            self._ui_events.put(("book_merging", {"item_id": item.item_id, "output_path": pdf_path}))
            merge_stats = od.merge_and_enhance_pdfs(
                pdf_paths,
                pdf_path,
                chapter_titles=[ch.title for ch in book.chapters],
                book_id=book.book_id,
                title=book.title,
                authors=book.authors,
                resolve_links=settings.resolve_links,
            )

            if not settings.keep_chapters and chapters_dir.exists():
                shutil.rmtree(chapters_dir, ignore_errors=True)
                parent = chapters_dir.parent
                if parent.name == ".oreilly_cache":
                    try:
                        if not any(parent.iterdir()):
                            parent.rmdir()
                    except OSError:
                        pass

            self._ui_events.put(
                (
                    "book_done",
                    {
                        "item_id": item.item_id,
                        "status": "done",
                        "output_path": pdf_path,
                        "size": merge_stats.file_size_bytes,
                        "pages": merge_stats.page_count,
                        "bookmarks": merge_stats.bookmark_count,
                        "elapsed": time.monotonic() - t0,
                    },
                )
            )
        except od.DownloaderError as exc:
            self._ui_events.put(
                (
                    "book_done",
                    {
                        "item_id": item.item_id,
                        "status": "error",
                        "error": str(exc),
                        "elapsed": time.monotonic() - t0,
                    },
                )
            )
        except Exception as exc:
            self._ui_events.put(
                (
                    "book_done",
                    {
                        "item_id": item.item_id,
                        "status": "error",
                        "error": str(exc),
                        "elapsed": time.monotonic() - t0,
                    },
                )
            )

    # ------------------------------------------------------------------
    # Event draining & view updates
    # ------------------------------------------------------------------

    def _drain_ui_events(self) -> None:
        try:
            while True:
                kind, payload = self._ui_events.get_nowait()
                self._handle_ui_event(kind, payload)
        except queue.Empty:
            pass
        if self.root.winfo_exists():
            self.root.after(75, self._drain_ui_events)

    def _handle_ui_event(self, kind: str, payload: dict[str, Any]) -> None:
        if kind == "queue_finished":
            self._running = False
            self._active_item_id = None
            stopped = payload.get("stopped", False)
            has_remaining = any(it.status == "queued" or it.is_retryable for it in self.queue_items)
            if stopped:
                self._append_log("Queue paused by user. Cookies remain until you close the app.")
            elif has_remaining:
                self._append_log(
                    "Queue finished with incomplete book(s). Cookies kept for Retry Failed (cleared on close)."
                )
            else:
                self._append_log("Queue finished.")
                if self.prefs.clear_cookies_on_exit:
                    self.clear_all_cookies(reason="download complete")
            self._update_controls()
            return

        if kind == "log_message":
            msg = str(payload.get("message", "")).strip()
            if msg:
                self._append_log(msg)
            return

        item = self._items_by_id.get(payload.get("item_id", ""))
        if item is None:
            return

        if kind == "book_fetching":
            item.status = "fetching"
            item.error_message = ""
            self._active_item_id = item.item_id
            if not self._user_pinned_selection:
                self._selected_item_id = item.item_id
                if self.queue_tree.exists(item.item_id):
                    self.queue_tree.selection_set(item.item_id)
            self._update_queue_row(item)
            self._append_log(f"Fetching metadata for {item.book_id}…")
            self._update_controls()

        elif kind == "book_meta":
            item.title = payload["title"]
            item.authors = payload["authors"]
            item.output_path = payload["output_path"]
            item.chapters_dir = payload["chapters_dir"]
            item.chapters = payload["chapters"]
            item.total_chapters = len(item.chapters)
            item.completed_chapters = 0
            item.cached_chapters = 0
            item.failed_chapters = 0
            item.status = "rendering"
            self._update_queue_row(item)
            self._append_log(
                f"Rendering '{item.title}' ({item.total_chapters} chapters) — "
                f"will merge into one PDF: {item.output_path.name}"
            )
            if self._selected_item_id == item.item_id:
                self._refresh_chapters_view()
            self._update_controls()

        elif kind == "chapter_event":
            idx = payload["index"]
            ev_status = payload["status"]
            ev_detail = payload["detail"]
            if 0 <= idx < len(item.chapters):
                ch = item.chapters[idx]
                ch.status = ev_status
                ch.detail = ev_detail
                if self._selected_item_id == item.item_id:
                    self._update_single_chapter_row(ch)
            if ev_status in ("retrying", "failed") and ev_detail:
                label = "FAILED" if ev_status == "failed" else "RETRY"
                self._append_log(f"  [Ch {idx + 1}] {label}: {payload['title']} — {ev_detail}")
            item.completed_chapters = payload["completed"]
            item.cached_chapters = payload["cached"]
            item.failed_chapters = payload["failed"]
            self._update_queue_row(item)
            self._update_progress_banner(item, payload["elapsed"])

        elif kind == "book_merging":
            item.status = "merging"
            self._update_queue_row(item)
            self.status_summary_var.set(f"Merging into {item.pdf_filename}…")
            self._append_log(f"Combining {item.total_chapters} chapters into {item.pdf_filename}…")
            self.progress_bar.configure(value=99.0)

        elif kind == "book_done":
            item.status = payload["status"]
            item.elapsed_seconds = payload.get("elapsed", 0.0)
            item.force_resume = False
            if item.status == "done":
                item.output_path = payload["output_path"]
                item.file_size_bytes = payload["size"]
                item.page_count = payload["pages"]
                item.bookmark_count = payload["bookmarks"]
                item.error_message = ""
                item.failed_chapters = 0
                self._append_log(
                    f"Done: {item.output_path} ({od.format_bytes(item.file_size_bytes)}, "
                    f"{item.page_count} pages, {od.format_duration(item.elapsed_seconds)})"
                )
            elif item.status == "partial":
                item.error_message = payload.get("error", "")
                item.failed_chapters = payload.get("failed", item.failed_chapters)
                rendered = payload.get("rendered", 0)
                cached = payload.get("cached", 0)
                self._append_log(
                    f"Partial: {item.display_title} (rendered={rendered}, cached={cached}, "
                    f"failed={item.failed_chapters}) — {item.error_message}"
                )
            elif item.status == "stopped":
                rendered = payload.get("rendered", 0)
                cached = payload.get("cached", 0)
                self._append_log(
                    f"Stopped: {item.display_title} (rendered={rendered}, cached={cached}; "
                    "completed chapters cached for resume)."
                )
            else:
                item.error_message = payload.get("error", "Unknown error")
                self._append_log(f"Error: {item.display_title} — {item.error_message}")

            self._update_queue_row(item)
            if self._selected_item_id == item.item_id:
                self._refresh_chapters_view()
            self._update_controls()

    def _update_progress_banner(self, item: QueueItem, elapsed: float) -> None:
        if item.total_chapters > 0:
            pct = (item.completed_chapters / item.total_chapters) * 100.0
            self.progress_bar.configure(value=min(pct, 99.0))
        rendered_or_failed = item.completed_chapters - item.cached_chapters
        remaining = item.total_chapters - item.completed_chapters
        eta = ""
        if rendered_or_failed > 0 and remaining > 0:
            avg = elapsed / rendered_or_failed
            eta = f" · ETA {od.format_duration(avg * remaining)}"
        self.status_summary_var.set(
            f"{item.display_title}: {item.completed_chapters}/{item.total_chapters}{eta}"
        )

    def _on_queue_select(self, _event: Any) -> None:
        sel = self.queue_tree.selection()
        if not sel:
            return
        self._selected_item_id = sel[0]
        if self._running and sel[0] != self._active_item_id:
            self._user_pinned_selection = True
        self._refresh_chapters_view()
        self._update_controls()

    def _chapter_matches_filter(self, ch: ChapterState) -> bool:
        flt = self.chapter_filter_var.get()
        if flt == "failed":
            return ch.status in ("failed", "cancelled")
        if flt == "active":
            return ch.status in ("rendering", "retrying")
        return True

    def _refresh_chapters_view(self) -> None:
        for child in self.chapter_tree.get_children():
            self.chapter_tree.delete(child)
        item = self._items_by_id.get(self._selected_item_id or "")
        if item is None:
            self.chapter_header_var.set("Chapters")
            return
        if item.total_chapters:
            self.chapter_header_var.set(
                f"Chapters — {item.display_title} ({item.completed_chapters}/{item.total_chapters})"
            )
        else:
            self.chapter_header_var.set(f"Chapters — {item.display_title}")

        for ch in item.chapters:
            if not self._chapter_matches_filter(ch):
                continue
            label = STATUS_STYLES.get(ch.status, (ch.status.title(), TEXT_PRIMARY, BG_CARD))[0]
            self.chapter_tree.insert(
                "",
                "end",
                iid=f"ch_{ch.index}",
                values=(ch.index + 1, ch.title, label, ch.detail),
                tags=(ch.status,),
            )

    def _update_single_chapter_row(self, ch: ChapterState) -> None:
        iid = f"ch_{ch.index}"
        matches = self._chapter_matches_filter(ch)
        exists = self.chapter_tree.exists(iid)
        label = STATUS_STYLES.get(ch.status, (ch.status.title(), TEXT_PRIMARY, BG_CARD))[0]
        if matches:
            if exists:
                self.chapter_tree.item(iid, values=(ch.index + 1, ch.title, label, ch.detail), tags=(ch.status,))
            else:
                self.chapter_tree.insert(
                    "",
                    "end",
                    iid=iid,
                    values=(ch.index + 1, ch.title, label, ch.detail),
                    tags=(ch.status,),
                )
        elif exists:
            self.chapter_tree.delete(iid)

        item = self._items_by_id.get(self._selected_item_id or "")
        if item is not None and item.total_chapters:
            self.chapter_header_var.set(
                f"Chapters — {item.display_title} ({item.completed_chapters}/{item.total_chapters})"
            )

    def _update_controls(self) -> None:
        queued_count = sum(1 for it in self.queue_items if it.status == "queued")
        done_count = sum(1 for it in self.queue_items if it.status == "done")
        retryable_count = sum(1 for it in self.queue_items if it.is_retryable)

        self.start_btn.configure(state="disabled" if self._running or (queued_count == 0 and retryable_count == 0) else "normal")
        self.stop_btn.configure(state="normal" if (self._running and not self._stop_event.is_set()) else "disabled")
        self.retry_btn.configure(
            text=f"Retry Failed ({retryable_count})" if retryable_count else "Retry Failed",
            state="normal" if (retryable_count > 0 and not self._running) else "disabled",
        )
        self.clear_done_btn.configure(state="normal" if done_count > 0 else "disabled")

        sel_item = self._items_by_id.get(self._selected_item_id or "")
        can_open = sel_item is not None and sel_item.output_path is not None and sel_item.output_path.is_file()
        can_retry_sel = sel_item is not None and sel_item.is_retryable and not (
            self._running and sel_item.item_id == self._active_item_id
        )
        can_remove_sel = sel_item is not None and not (
            self._running and sel_item.item_id == self._active_item_id
        )
        self.open_pdf_btn.configure(state="normal" if can_open else "disabled")
        self.retry_selected_btn.configure(state="normal" if can_retry_sel else "disabled")
        self.remove_btn.configure(state="normal" if can_remove_sel else "disabled")

        if self.queue_items:
            self.queue_hint_var.set(f"{len(self.queue_items)} book(s) in queue")
        else:
            self.queue_hint_var.set("Add one or more Book IDs or URLs above to get started.")

        if not self._running:
            if not self.queue_items:
                self.status_summary_var.set("Ready")
                self.progress_bar.configure(value=0.0)
            else:
                parts = []
                if queued_count:
                    parts.append(f"{queued_count} queued")
                if done_count:
                    parts.append(f"{done_count} done")
                if retryable_count:
                    parts.append(f"{retryable_count} to retry")
                self.status_summary_var.set(" · ".join(parts) if parts else "Ready")
                total_done = done_count
                self.progress_bar.configure(value=(total_done / len(self.queue_items)) * 100.0)

    def _update_footer(self) -> None:
        folder = self.output_dir_var.get().strip() or str(self.prefs.resolved_output_dir())
        naming = "Subfolder per book" if self.create_subfolder_var.get() else "Flat folder"
        cookies_note = " · Auto-clear cookies ON" if self.clear_cookies_on_exit_var.get() else ""
        self.footer_var.set(f"Saving to: {folder}  ·  {naming}  ·  Auto-named by book title{cookies_note}")

    def _append_log(self, message: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{timestamp}] {message}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _on_close(self) -> None:
        from tkinter import messagebox

        if self._running:
            extra = (
                "\nSaved cookies will be cleared on exit."
                if self.clear_cookies_on_exit_var.get()
                else ""
            )
            if not messagebox.askyesno(
                "Downloads in progress",
                f"Stop active downloads and close?\nCompleted chapters will stay cached so you can resume later.{extra}",
                parent=self.root,
            ):
                return
            self._stop_event.set()
            if self._worker_thread is not None and self._worker_thread.is_alive():
                self._worker_thread.join(timeout=1.0)
        self._sync_prefs_from_ui()
        if self.prefs.clear_cookies_on_exit:
            self.clear_all_cookies(reason="app closed")
        self.root.destroy()


def main() -> int:
    if sys.platform.startswith("win"):
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    import tkinter as tk

    root = tk.Tk()
    OreillyDownloaderApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

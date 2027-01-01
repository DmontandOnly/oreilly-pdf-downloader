#!/usr/bin/env python3
"""Local file-to-PDF converter for text, Markdown, images, PDF, HTML, spreadsheets, and Office files.

Merges one or more local inputs into a single PDF in argument order, with each
input starting on a new page. Reuses ``pypdf`` for merging and atomic temp-file
replacement so errors never leave a partial output PDF.
"""

from __future__ import annotations

import argparse
import base64
import csv
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError

TEXT_EXTENSIONS = frozenset({".txt", ".md"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tiff"})
PDF_EXTENSIONS = frozenset({".pdf"})
HTML_EXTENSIONS = frozenset({".html", ".htm"})
CSV_EXTENSIONS = frozenset({".csv", ".tsv"})
DOCX_EXTENSIONS = frozenset({".docx"})
OFFICE_EXTENSIONS = frozenset({".docx", ".xlsx", ".xls", ".ods"})
SUPPORTED_EXTENSIONS = (
    TEXT_EXTENSIONS
    | IMAGE_EXTENSIONS
    | PDF_EXTENSIONS
    | HTML_EXTENSIONS
    | CSV_EXTENSIONS
    | OFFICE_EXTENSIONS
)
NON_OFFICE_EXTENSIONS = tuple(sorted(SUPPORTED_EXTENSIONS - OFFICE_EXTENSIONS))
NON_DOCX_EXTENSIONS = NON_OFFICE_EXTENSIONS
LIBREOFFICE_DOWNLOAD_URL = "https://www.libreoffice.org/download/"
LANDSCAPE_COLUMN_THRESHOLD = 6

PAGE_SIZE_PRESETS_PT: dict[str, tuple[float, float]] = {
    "letter": (612.0, 792.0),
    "a4": (595.28, 841.89),
    "legal": (612.0, 1008.0),
}
_UNIT_TO_PT = {
    "pt": 1.0,
    "in": 72.0,
    "mm": 72.0 / 25.4,
    "cm": 72.0 / 2.54,
}
_DIM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(pt|in|mm|cm)\s*$", re.IGNORECASE)

FONT_CANDIDATES = (
    # Windows
    Path(r"C:\Windows\Fonts\arial.ttf"),
    Path(r"C:\Windows\Fonts\segoeui.ttf"),
    Path(r"C:\Windows\Fonts\calibri.ttf"),
    Path(r"C:\Windows\Fonts\DejaVuSans.ttf"),
    # Linux
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
    Path("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"),
    # macOS
    Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    Path("/Library/Fonts/Arial.ttf"),
)

LIBREOFFICE_CANDIDATES = (
    Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
    Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"),
    Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"),
)

DEFAULT_FONT_SIZE_PT = 10.5
DEFAULT_LINE_HEIGHT_PT = 14.5


class ConverterError(RuntimeError):
    """User-facing error raised when local file conversion fails."""


@dataclass(frozen=True)
class ConvertStats:
    """Summary of a completed file-to-PDF conversion."""

    output_path: Path
    file_count: int
    page_count: int
    file_size_bytes: int


def parse_dimension_pt(raw: str, *, label: str = "dimension") -> float:
    """Parse a CSS length like ``0.6in``, ``15mm``, or ``36pt`` into points."""
    match = _DIM_RE.match(raw)
    if not match:
        raise ConverterError(
            f"Invalid {label}: {raw!r}. Use a number with unit (pt, in, mm, cm), e.g. '0.6in' or '15mm'."
        )
    value = float(match.group(1))
    unit = match.group(2).lower()
    if value <= 0:
        raise ConverterError(f"Invalid {label}: {raw!r}. Value must be positive.")
    return value * _UNIT_TO_PT[unit]


def parse_page_size_pt(raw: str) -> tuple[float, float]:
    """Parse a preset name (``letter``, ``a4``, ``legal``) or ``'<w> <h>'`` into points."""
    key = raw.strip().lower()
    if key in PAGE_SIZE_PRESETS_PT:
        return PAGE_SIZE_PRESETS_PT[key]
    parts = raw.split()
    if len(parts) != 2:
        raise ConverterError(
            f"Invalid page size: {raw!r}. Use letter, a4, legal, or '<width> <height>' (e.g. '210mm 297mm')."
        )
    return (
        parse_dimension_pt(parts[0], label="page width"),
        parse_dimension_pt(parts[1], label="page height"),
    )


def find_unicode_font(explicit_path: Path | None = None) -> Path:
    """Locate a Unicode TTF font file for rendering text inputs."""
    if explicit_path is not None:
        resolved = explicit_path.expanduser()
        if not resolved.is_file():
            raise ConverterError(f"Font file not found: {resolved}")
        if resolved.suffix.lower() not in {".ttf", ".otf"}:
            raise ConverterError(f"Unsupported font format: {resolved.suffix or '(none)'}. Use a TTF/OTF file.")
        return resolved

    for candidate in FONT_CANDIDATES:
        if candidate.is_file():
            return candidate

    raise ConverterError(
        "No Unicode TTF font found on this system. Pass --font <path-to-font.ttf> to specify one."
    )


def validate_font_coverage(text: str, font_path: Path) -> None:
    """Raise ``ConverterError`` if ``text`` contains printable characters missing from ``font_path``."""
    from fontTools.ttLib import TTFont

    with TTFont(str(font_path)) as ttfont:
        cmap = ttfont.getBestCmap() or {}

    missing: list[str] = []
    seen: set[int] = set()
    for ch in text:
        if ch in ("\n", "\r", "\t"):
            continue
        code = ord(ch)
        if code not in cmap and code not in seen:
            seen.add(code)
            missing.append(f"{ch!r} (U+{code:04X})")
            if len(missing) >= 10:
                break

    if missing:
        raise ConverterError(
            f"Font '{font_path.name}' is missing required glyph(s): {', '.join(missing)}. "
            "Pass a font with broader Unicode coverage via --font."
        )


def format_non_office_extensions() -> str:
    """Return a readable list of supported extensions that do not require LibreOffice."""
    return ", ".join(NON_OFFICE_EXTENSIONS)


def format_non_docx_extensions() -> str:
    """Backwards-compatible alias for ``format_non_office_extensions``."""
    return format_non_office_extensions()


def format_office_extensions() -> str:
    """Return a readable list of Office extensions that require LibreOffice."""
    return ", ".join(sorted(OFFICE_EXTENSIONS))


def has_office_inputs(paths: Sequence[Path]) -> bool:
    """Return True when any path in ``paths`` requires LibreOffice (Office docs/spreadsheets)."""
    return any(Path(p).suffix.lower() in OFFICE_EXTENSIONS for p in paths)


def has_docx_inputs(paths: Sequence[Path]) -> bool:
    """Return True when any path in ``paths`` requires LibreOffice."""
    return has_office_inputs(paths)


def libreoffice_install_command() -> list[str] | None:
    """Return the platform package-manager command to install LibreOffice, if available."""
    if sys.platform.startswith("win") and shutil.which("winget"):
        return [
            "winget",
            "install",
            "--id",
            "TheDocumentFoundation.LibreOffice",
            "-e",
            "--accept-package-agreements",
            "--accept-source-agreements",
        ]
    if sys.platform == "darwin" and shutil.which("brew"):
        return ["brew", "install", "--cask", "libreoffice"]
    return None


def missing_libreoffice_message() -> str:
    """Build an actionable error explaining that LibreOffice is only needed for Office files."""
    office = format_office_extensions()
    no_download = format_non_office_extensions()
    install_cmd = libreoffice_install_command()
    if install_cmd is not None:
        install_hint = f"Install it with: {' '.join(install_cmd)}"
    else:
        install_hint = f"Download and install it from: {LIBREOFFICE_DOWNLOAD_URL}"
    return (
        f"LibreOffice is required to convert Office files ({office}) to PDF (to preserve layout), "
        "but 'soffice' was not found on PATH or in standard install locations.\n"
        f"File types that do NOT require LibreOffice: {no_download}.\n"
        f"{install_hint}"
    )


def install_libreoffice(*, timeout: float = 600.0) -> Path:
    """Install LibreOffice using the platform package manager and return ``soffice`` path."""
    existing = find_libreoffice()
    if existing is not None:
        return existing

    if timeout <= 0:
        raise ConverterError("LibreOffice install timeout must be positive.")

    cmd = libreoffice_install_command()
    if cmd is None:
        raise ConverterError(
            "No supported automatic installer (winget/brew) was found on this system. "
            f"Please install LibreOffice manually from {LIBREOFFICE_DOWNLOAD_URL}"
        )

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConverterError(
            f"LibreOffice installation timed out after {timeout:.0f}s. "
            f"You can install it manually from {LIBREOFFICE_DOWNLOAD_URL}"
        ) from exc
    except OSError as exc:
        raise ConverterError(f"Failed to start installer ({cmd[0]}): {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        raise ConverterError(
            f"LibreOffice installation failed: {detail}\n"
            f"You can install it manually from {LIBREOFFICE_DOWNLOAD_URL}"
        )

    installed = find_libreoffice()
    if installed is None:
        raise ConverterError(
            "LibreOffice installer finished, but 'soffice' was not found yet. "
            "Restart the app and try again."
        )
    return installed


def find_libreoffice() -> Path | None:
    """Locate the LibreOffice ``soffice`` executable, or return ``None`` if absent."""
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return Path(found)
    for candidate in LIBREOFFICE_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def _validate_input_file(path: Path) -> None:
    if not path.exists():
        raise ConverterError(f"Input file not found: {path}")
    if not path.is_file():
        raise ConverterError(f"Input path is not a file: {path}")
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        raise ConverterError(f"Unsupported file type '{ext or '(none)'}' for {path}. Supported: {supported}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ConverterError(f"Could not read input file {path}: {exc}") from exc
    if size == 0:
        raise ConverterError(f"Input file is empty: {path}")


def _new_fpdf(page_size_pt: tuple[float, float], margin_pt: float):
    from fpdf import FPDF

    pdf = FPDF(unit="pt", format=page_size_pt)
    pdf.set_margins(margin_pt, margin_pt, margin_pt)
    pdf.set_auto_page_break(auto=True, margin=margin_pt)
    return pdf


def add_text(
    input_path: Path,
    pdf_out: Path,
    *,
    page_size_pt: tuple[float, float] = PAGE_SIZE_PRESETS_PT["letter"],
    margin_pt: float = 43.2,
    font_path: Path | None = None,
) -> int:
    """Render a UTF-8 ``.txt`` or ``.md`` file as wrapped, paginated PDF pages."""
    try:
        raw_bytes = input_path.read_bytes()
    except OSError as exc:
        raise ConverterError(f"Could not read text file {input_path}: {exc}") from exc

    if not raw_bytes:
        raise ConverterError(f"Input file is empty: {input_path}")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConverterError(f"Text file is not valid UTF-8: {input_path} ({exc})") from exc

    if not text:
        raise ConverterError(f"Input file is empty: {input_path}")

    normalized = text.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    resolved_font = find_unicode_font(font_path)
    validate_font_coverage(normalized, resolved_font)

    pdf = _new_fpdf(page_size_pt, margin_pt)
    pdf.add_font(family="BodyFont", fname=str(resolved_font))
    pdf.set_font("BodyFont", size=DEFAULT_FONT_SIZE_PT)
    pdf.add_page()

    for line in normalized.split("\n"):
        if line == "":
            pdf.ln(DEFAULT_LINE_HEIGHT_PT)
        else:
            pdf.multi_cell(
                w=pdf.epw,
                h=DEFAULT_LINE_HEIGHT_PT,
                text=line,
                new_x="LMARGIN",
                new_y="NEXT",
            )

    pdf.output(str(pdf_out))
    return len(pdf.pages)


def _normalize_image_frame(frame):
    from PIL import Image, ImageOps

    oriented = ImageOps.exif_transpose(frame)
    if oriented.mode in ("RGBA", "LA", "PA"):
        rgba = oriented.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if oriented.mode != "RGB":
        return oriented.convert("RGB")
    return oriented.copy()


def add_image(
    input_path: Path,
    pdf_out: Path,
    *,
    page_size_pt: tuple[float, float] = PAGE_SIZE_PRESETS_PT["letter"],
    margin_pt: float = 43.2,
) -> int:
    """Render an image file to PDF, preserving aspect ratio and EXIF rotation.

    Multi-frame GIF and TIFF files produce one PDF page per frame.
    """
    from PIL import Image, ImageSequence, UnidentifiedImageError

    page_w, page_h = page_size_pt
    max_w = page_w - 2 * margin_pt
    max_h = page_h - 2 * margin_pt
    if max_w <= 0 or max_h <= 0:
        raise ConverterError("Margin is too large for the selected page size.")

    pdf = _new_fpdf(page_size_pt, margin_pt)
    pdf.set_auto_page_break(auto=False)

    frame_count = 0
    try:
        with Image.open(input_path) as img, tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            for idx, raw_frame in enumerate(ImageSequence.Iterator(img)):
                frame = _normalize_image_frame(raw_frame)
                width, height = frame.size
                if width <= 0 or height <= 0:
                    raise ConverterError(f"Image has invalid dimensions: {input_path}")

                scale = min(max_w / width, max_h / height)
                draw_w = width * scale
                draw_h = height * scale
                pos_x = margin_pt + (max_w - draw_w) / 2
                pos_y = margin_pt + (max_h - draw_h) / 2

                frame_file = tmp_root / f"frame_{idx:04d}.png"
                frame.save(frame_file, format="PNG")

                pdf.add_page()
                pdf.image(str(frame_file), x=pos_x, y=pos_y, w=draw_w, h=draw_h)
                frame_count += 1
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise ConverterError(f"Corrupt or unreadable image file {input_path}: {exc}") from exc

    if frame_count == 0:
        raise ConverterError(f"Image contains no frames: {input_path}")

    pdf.output(str(pdf_out))
    return frame_count


def add_pdf(input_path: Path, pdf_out: Path) -> int:
    """Validate and pass through an existing ``.pdf`` file unchanged."""
    try:
        reader = PdfReader(str(input_path))
        if reader.is_encrypted:
            raise ConverterError(
                f"PDF file is encrypted and cannot be merged: {input_path}"
            )
        page_count = len(reader.pages)
    except ConverterError:
        raise
    except (PdfReadError, OSError, ValueError) as exc:
        raise ConverterError(f"Corrupt or unreadable PDF file {input_path}: {exc}") from exc

    if page_count == 0:
        raise ConverterError(f"PDF file contains no pages: {input_path}")

    writer = PdfWriter()
    try:
        writer.append(str(input_path))
        with pdf_out.open("wb") as fh:
            writer.write(fh)
    finally:
        writer.close()
    return page_count


def _create_html_driver():
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-extensions")
    return webdriver.Chrome(options=options)


def add_html(
    input_path: Path,
    pdf_out: Path,
    *,
    page_size_pt: tuple[float, float] = PAGE_SIZE_PRESETS_PT["letter"],
    margin_pt: float = 43.2,
    timeout: float = 30.0,
) -> int:
    """Render a local ``.html`` or ``.htm`` file to PDF via headless Chrome CDP."""
    if timeout <= 0:
        raise ConverterError("HTML conversion timeout must be positive.")

    try:
        driver = _create_html_driver()
    except Exception as exc:
        raise ConverterError(
            "Google Chrome (with Selenium) is required to convert .html/.htm files to PDF: "
            f"{exc}"
        ) from exc

    try:
        driver.set_page_load_timeout(timeout)
        driver.get(input_path.resolve().as_uri())

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready = driver.execute_script("return document.readyState")
            if ready == "complete":
                break
            time.sleep(0.1)
        else:
            raise ConverterError(
                f"Timed out after {timeout:.0f}s waiting for HTML file to load: {input_path}"
            )

        result = driver.execute_cdp_cmd(
            "Page.printToPDF",
            {
                "printBackground": True,
                "paperWidth": page_size_pt[0] / 72.0,
                "paperHeight": page_size_pt[1] / 72.0,
                "marginTop": margin_pt / 72.0,
                "marginBottom": margin_pt / 72.0,
                "marginLeft": margin_pt / 72.0,
                "marginRight": margin_pt / 72.0,
            },
        )
        pdf_bytes = base64.b64decode(result["data"])
    except ConverterError:
        raise
    except Exception as exc:
        raise ConverterError(f"Failed to render HTML file {input_path}: {exc}") from exc
    finally:
        try:
            driver.quit()
        except Exception:
            pass

    pdf_out.write_bytes(pdf_bytes)
    reader = PdfReader(str(pdf_out))
    page_count = len(reader.pages)
    if page_count == 0:
        raise ConverterError(f"Rendered HTML produced an empty PDF: {input_path}")
    return page_count


def add_spreadsheet_text(
    input_path: Path,
    pdf_out: Path,
    *,
    page_size_pt: tuple[float, float] = PAGE_SIZE_PRESETS_PT["letter"],
    margin_pt: float = 43.2,
    font_path: Path | None = None,
) -> int:
    """Render a UTF-8 ``.csv`` or ``.tsv`` file as a paginated PDF table."""
    from fpdf.fonts import FontFace

    try:
        raw_bytes = input_path.read_bytes()
    except OSError as exc:
        raise ConverterError(f"Could not read spreadsheet file {input_path}: {exc}") from exc

    if not raw_bytes:
        raise ConverterError(f"Input file is empty: {input_path}")

    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConverterError(f"Spreadsheet file is not valid UTF-8: {input_path} ({exc})") from exc

    delimiter = "\t" if input_path.suffix.lower() == ".tsv" else ","
    rows = list(csv.reader(text.splitlines(), delimiter=delimiter))
    if not rows or all(not any(cell.strip() for cell in row) for row in rows):
        raise ConverterError(f"Spreadsheet file contains no data rows: {input_path}")

    max_cols = max(len(row) for row in rows)
    padded_rows = [row + [""] * (max_cols - len(row)) for row in rows]

    all_text = "\n".join("\n".join(row) for row in padded_rows)
    resolved_font = find_unicode_font(font_path)
    validate_font_coverage(all_text, resolved_font)

    page_w, page_h = page_size_pt
    if max_cols >= LANDSCAPE_COLUMN_THRESHOLD and page_w < page_h:
        page_size_pt = (page_h, page_w)

    font_size = 8.5 if max_cols >= LANDSCAPE_COLUMN_THRESHOLD else 9.5
    line_height = font_size * 1.45

    pdf = _new_fpdf(page_size_pt, margin_pt)
    pdf.add_font(family="TableFont", fname=str(resolved_font))
    pdf.set_font("TableFont", size=font_size)
    pdf.add_page()

    headings_style = FontFace(color=(24, 28, 35), fill_color=(240, 242, 245))
    with pdf.table(
        borders_layout="ALL",
        cell_fill_color=(250, 251, 252),
        cell_fill_mode="EVEN_ROWS",
        line_height=line_height,
        padding=3,
        text_align="LEFT",
        headings_style=headings_style,
        first_row_as_headings=True,
        repeat_headings=1,
    ) as table:
        for row in padded_rows:
            table_row = table.row()
            for cell in row:
                table_row.cell(cell.replace("\r\n", "\n").replace("\r", "\n"))

    pdf.output(str(pdf_out))
    return len(pdf.pages)


def add_office_document(
    input_path: Path,
    pdf_out: Path,
    *,
    timeout: float = 60.0,
) -> int:
    """Convert an Office file (``.docx``, ``.xlsx``, ``.xls``, ``.ods``) via headless LibreOffice."""
    if timeout <= 0:
        raise ConverterError("Office conversion timeout must be positive.")

    soffice = find_libreoffice()
    if soffice is None:
        raise ConverterError(missing_libreoffice_message())

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        cmd = [
            str(soffice),
            "--headless",
            "--convert-to",
            "pdf",
            "--outdir",
            str(tmp_root),
            str(input_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ConverterError(
                f"LibreOffice timed out after {timeout:.0f}s while converting {input_path}."
            ) from exc
        except OSError as exc:
            raise ConverterError(f"Failed to launch LibreOffice ({soffice}): {exc}") from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            raise ConverterError(f"LibreOffice failed to convert {input_path}: {detail}")

        generated = tmp_root / f"{input_path.stem}.pdf"
        if not generated.is_file():
            pdf_candidates = list(tmp_root.glob("*.pdf"))
            if not pdf_candidates:
                raise ConverterError(f"LibreOffice did not produce a PDF for {input_path}.")
            generated = pdf_candidates[0]

        reader = PdfReader(str(generated))
        page_count = len(reader.pages)
        if page_count == 0:
            raise ConverterError(f"LibreOffice produced an empty PDF for {input_path}.")
        shutil.copyfile(generated, pdf_out)
        return page_count


def add_docx(
    input_path: Path,
    pdf_out: Path,
    *,
    timeout: float = 60.0,
) -> int:
    """Convert a ``.docx`` file to PDF using headless LibreOffice."""
    return add_office_document(input_path, pdf_out, timeout=timeout)


def convert_files_to_pdf(
    input_paths: Sequence[Path],
    output_path: Path,
    *,
    force: bool = False,
    page_size: str = "letter",
    margin: str = "0.6in",
    font_path: Path | None = None,
    docx_timeout: float = 60.0,
) -> ConvertStats:
    """Convert and merge ``input_paths`` into a single PDF atomically."""
    if not input_paths:
        raise ConverterError("Provide at least one input file to convert.")

    resolved_output = output_path.expanduser().resolve()
    if resolved_output.exists() and not force:
        raise ConverterError(
            f"Output file already exists: {resolved_output}. Pass --force to overwrite."
        )
    if resolved_output.is_dir():
        raise ConverterError(f"Output path is a directory: {resolved_output}")

    page_size_pt = parse_page_size_pt(page_size)
    margin_pt = parse_dimension_pt(margin, label="margin")
    if margin_pt * 2 >= min(page_size_pt):
        raise ConverterError("Margin is too large for the selected page size.")

    resolved_inputs = [Path(p).expanduser().resolve() for p in input_paths]
    for path in resolved_inputs:
        _validate_input_file(path)

    total_pages = 0
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_root = Path(tmp_dir)
        part_pdfs: list[Path] = []

        for idx, path in enumerate(resolved_inputs):
            part_pdf = tmp_root / f"part_{idx:04d}.pdf"
            ext = path.suffix.lower()
            if ext in TEXT_EXTENSIONS:
                pages = add_text(
                    path,
                    part_pdf,
                    page_size_pt=page_size_pt,
                    margin_pt=margin_pt,
                    font_path=font_path,
                )
            elif ext in IMAGE_EXTENSIONS:
                pages = add_image(
                    path,
                    part_pdf,
                    page_size_pt=page_size_pt,
                    margin_pt=margin_pt,
                )
            elif ext in PDF_EXTENSIONS:
                pages = add_pdf(path, part_pdf)
            elif ext in HTML_EXTENSIONS:
                pages = add_html(
                    path,
                    part_pdf,
                    page_size_pt=page_size_pt,
                    margin_pt=margin_pt,
                )
            elif ext in CSV_EXTENSIONS:
                pages = add_spreadsheet_text(
                    path,
                    part_pdf,
                    page_size_pt=page_size_pt,
                    margin_pt=margin_pt,
                    font_path=font_path,
                )
            elif ext in OFFICE_EXTENSIONS:
                pages = add_office_document(path, part_pdf, timeout=docx_timeout)
            else:
                raise ConverterError(f"Unsupported file type '{ext}' for {path}")

            total_pages += pages
            part_pdfs.append(part_pdf)

        resolved_output.parent.mkdir(parents=True, exist_ok=True)
        tmp_output = resolved_output.with_name(f".{resolved_output.name}.{os.getpid()}.tmp")
        writer = PdfWriter()
        try:
            for part in part_pdfs:
                writer.append(str(part))
            with tmp_output.open("wb") as fh:
                writer.write(fh)
            os.replace(tmp_output, resolved_output)
        except Exception:
            if tmp_output.exists():
                tmp_output.unlink(missing_ok=True)
            raise
        finally:
            writer.close()

    return ConvertStats(
        output_path=resolved_output,
        file_count=len(resolved_inputs),
        page_count=total_pages,
        file_size_bytes=resolved_output.stat().st_size,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="file_converter.py",
        description=(
            "Convert local text (.txt, .md), image (.png, .jpg, .jpeg, .bmp, .gif, .tiff), "
            "and .docx files into a single merged PDF."
        ),
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="Input files to convert and merge in order.",
    )
    parser.add_argument(
        "-o",
        "--output",
        required=True,
        type=Path,
        help="Output PDF file path.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite output PDF if it already exists.",
    )
    parser.add_argument(
        "--page-size",
        default="letter",
        help="PDF page size: letter, a4, legal, or '<width> <height>' (default: letter).",
    )
    parser.add_argument(
        "--margin",
        default="0.6in",
        help="Page margin, e.g. '0.6in' or '15mm' (default: 0.6in).",
    )
    parser.add_argument(
        "--font",
        type=Path,
        default=None,
        help="Path to a Unicode TTF font file for text inputs.",
    )
    parser.add_argument(
        "--docx-timeout",
        type=float,
        default=60.0,
        help="Timeout in seconds for LibreOffice .docx conversion (default: 60).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        stats = convert_files_to_pdf(
            args.inputs,
            args.output,
            force=args.force,
            page_size=args.page_size,
            margin=args.margin,
            font_path=args.font,
            docx_timeout=args.docx_timeout,
        )
    except ConverterError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(
        f"Saved {stats.page_count} page(s) from {stats.file_count} file(s) "
        f"({stats.file_size_bytes} bytes) to {stats.output_path}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

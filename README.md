# O'Reilly PDF Downloader (Optimized)

An optimized, self-contained Python tool and Windows launcher for exporting O'Reilly Learning books you already have access to as clean, bookmarked PDFs for **personal, offline study**.

> **Disclaimer:** For personal, educational use only with your own active O'Reilly subscription. This tool does **not** bypass paywalls or DRM, and includes no copyrighted content. Read the full [DISCLAIMER.md](./DISCLAIMER.md) before use.

---

## Key Improvements

Compared to basic sequential `oreilly2pdf` wrapper scripts:

- **Parallel Rendering (`--workers`)**: Uses reusable headless Chrome workers (default `2`) instead of rendering every chapter sequentially in one tab.
- **Resumable Chapter Cache**: Saves completed chapter PDFs atomically and skips valid cached chapters on re-run — surviving network blips, timeouts, crashes, and `Ctrl+C`.
- **Smart Cookie Auto-Detection**: Automatically finds `cookies.json`, `Cookies.JSON`, or `cookies.txt` (case-insensitive) and supports **4 formats**:
  - JSON dictionary (`{"name": "value"}`)
  - Browser-extension JSON array (Cookie-Editor / EditThisCookie exports)
  - Netscape `cookies.txt` format
  - Raw `key=value; key2=value2` cookie header strings
- **Fast Auth & Pre-Flight Checks**: Validates cookies before spawning Chrome, detects login redirects immediately, and supports `--check-cookies`.
- **Actual Print Layout Fixes**: Applies real print CSS (`@page` size/margin, centered article layout, wrapped `<pre>`/`<code>` blocks so code isn't clipped, responsive tables/images, clean heading/figure page breaks).
- **Rich PDF Output**: Adds **clickable PDF bookmarks (TOC outline)**, document metadata (title, authors, ISBN), and resolves cross-chapter hyperlinks into internal PDF `/GoTo` links.
- **URL, Title Naming & Batch Support**: Accepts Book IDs, hyphenated ISBNs, or full `learning.oreilly.com` URLs; names outputs cleanly from the book title (`<Title>/<Title>.pdf`); supports `--batch` files.
- **Single Improved Windows Launcher**: One interactive `download_oreilly.bat` replaces separate scripts, checks Python/dependencies/cookies, offers `--keep-chapters`, and checks `%ERRORLEVEL%` properly.
- **Safe Allowlist `.gitignore`**: Ignores everything by default so session cookies and downloaded PDFs can never be accidentally committed.

---

## Requirements

- **Python 3.10+** (on Windows, check *"Add Python to PATH"* during install)
- **Google Chrome** (installed and up to date; Selenium 4 manages ChromeDriver automatically)
- **Python packages**: `requests`, `selenium`, `pypdf`, `fpdf2` (pulls in `Pillow`; see [requirements.txt](./requirements.txt))
- **LibreOffice (optional)**: Only required when converting `.docx` files via `--convert`
- **An active O'Reilly Learning account** with access to the book(s) you export (not required for `--convert`)

---

## Installation

1. Clone this repository:
   ```bash
   git clone https://github.com/DmontandOnly/oreilly-pdf-downloader.git
   cd oreilly-pdf-downloader
   ```

2. Install Python dependencies:
   ```bash
   pip install -r requirements.txt
   ```
   *(On Windows, `download_oreilly.bat` will also detect missing packages and offer to install them automatically.)*

---

## Setup: Exporting Your O'Reilly Cookies

> **Security Warning:** Your cookies grant access to your O'Reilly account. Never share them or commit them to Git.

1. Log in to [learning.oreilly.com](https://learning.oreilly.com) in Chrome.
2. Open DevTools (`F12` or `Ctrl+Shift+I`) and switch to the **Console** tab.
3. Paste this snippet and press **Enter** to copy your cookies as JSON to the clipboard:
   ```js
   copy(JSON.stringify(document.cookie.split(';').reduce((o, c) => {
     const i = c.indexOf('=');
     if (i > 0) o[c.slice(0, i).trim()] = c.slice(i + 1).trim();
     return o;
   }, {}), null, 2));
   ```
4. Copy `cookies.example.json` to `cookies.json` (in the same folder as the script), open it, select all (`Ctrl+A`), paste (`Ctrl+V`), and save.

*(Tip: You can also export cookies using a trusted browser extension as a JSON array or Netscape `cookies.txt` — the script parses all of them automatically.)*

> **Note about `HttpOnly` cookies:** JavaScript's `document.cookie` cannot read `HttpOnly` cookies. If O'Reilly rejects your exported cookies with HTTP 401/403 or redirects to the login page, export cookies using a Netscape/JSON cookie exporter that includes `HttpOnly` cookies.

5. *(Optional)* Verify your cookies work:
   ```bash
   python oreilly_downloader.py --check-cookies
   # Or test access to a specific book:
   python oreilly_downloader.py --check-cookies 9781787785144
   ```

---

## Usage

### Option 1: Standalone Windows `.exe` (No Python Needed)

A GitHub Actions workflow (`.github/workflows/build-windows-exe.yml`) builds a single-file desktop app (`OReillyPDFDownloader.exe`) with PyInstaller on every push to `main`, PR, manual dispatch, and `v*` release tag:
1. Open the repo's **Actions** tab → latest **Build Windows EXE** run → **Artifacts** → download **`OReillyPDFDownloader-windows-x64`** (or grab it from **Releases** on tagged versions).
2. Unzip and double-click **`OReillyPDFDownloader.exe`**. *(Only Google Chrome is required; Python is bundled.)*
3. If Windows SmartScreen warns about an unsigned app, click **More info → Run anyway**.

*(Cookies and preferences are saved right next to the `.exe`, and cookies are automatically wiped when your queue finishes or when you close the app.)*

### Option 2: Desktop GUI App from Source (Zero Extra Dependencies)

Double-click **`launch_gui.bat`** (Windows) or run:
```bash
python oreilly_gui.py
```

The desktop interface gives you:
- **Multi-book queue**: paste one or more Book IDs/URLs (or import a `.txt` batch list).
- **Live per-chapter progress**: watch every chapter render/cache in real time, with **All / Failed / Active** filters.
- **Auto-renaming by book title**: fetched book titles automatically name each output PDF.
- **Choose save folder**: pick any download location with **Browse…** (remembered between sessions).
- **One-click resume & retry**: stop anytime or hit **Retry Failed** to re-render only missing/failed chapters from cache.
- **Guided cookie setup**: on first run (or whenever cookies are missing), walks you step by step through signing in, copying cookies from DevTools with a one-click snippet button, pasting from clipboard, verifying online, or clearing them manually.
- **Automatic cookie cleanup**: clears in-memory session cookies, Chrome storage, and saved cookie files when the queue completes or when you close the app (toggleable in **Options ▾**).
- **Clean defaults**: workers, page size, margin, subfolder, and link options are tucked behind **Options ▾**.
- **Local file-to-PDF converter**: click **Convert Files…** in the top bar to merge PDF, HTML, `.txt`, `.md`, spreadsheets (`.csv`, `.tsv`, `.xlsx`, `.xls`, `.ods`), `.docx`, and image files into one PDF without needing cookies.

### Option 3: Windows Interactive CLI Launcher

Double-click **`download_oreilly.bat`**. It will:
1. Check Python, dependencies, and your cookies file.
2. Prompt for one or more Book IDs or full O'Reilly URLs (space-separated).
3. Ask whether to keep individual chapter PDFs (`y/N`), how many parallel Chrome workers to use (default `2`), and page size (`letter`/`a4`, default `letter`).
4. Build the PDF(s) and report success or actionable error guidance.

### Option 4: Command Line (Windows, macOS, Linux)

Download a single book by ISBN/ID:
```bash
python oreilly_downloader.py 9781787785144
```

Download using a full O'Reilly URL (ID is extracted automatically):
```bash
python oreilly_downloader.py "https://learning.oreilly.com/library/view/some-book/9781787785144/"
```

Keep individual chapter PDFs and use 3 workers with A4 pages:
```bash
python oreilly_downloader.py 9781787785144 --keep-chapters --workers 3 --page-size a4
```

Preview book metadata and chapter list without launching Chrome:
```bash
python oreilly_downloader.py 9781787785144 --dry-run
```

Download multiple books from a batch file (`books.txt`, one ID/URL per line, `#` for comments):
```bash
python oreilly_downloader.py --batch books.txt --workers 2
```

### Converting Local Files to PDF (`--convert`)

Convert local PDF (passthrough), HTML (`.html`, `.htm` via headless Chrome), `.txt`, `.md` (plain text), spreadsheets (`.csv`, `.tsv` via built-in table renderer; `.xlsx`, `.xls`, `.ods` via LibreOffice), `.docx` (via LibreOffice), and image files (`.png`, `.jpg`, `.jpeg`, `.bmp`, `.gif`, `.tiff`) into one merged PDF in argument order (no cookies required):

```bash
# Integrated flag
python oreilly_downloader.py --convert notes.txt sheet.csv page.html existing.pdf -o out.pdf

# Standalone module
python file_converter.py notes.txt photo.jpg report.docx -o out.pdf --force --page-size a4
```

Each input starts on a new page. Text/CSV/TSV must be UTF-8 and use a Unicode TTF font (override with `--font <path.ttf>`); missing glyphs fail with a clear error. Wide CSV/TSV tables (6+ columns) auto-switch to landscape. Images preserve aspect ratio and apply EXIF rotation, with one page per frame for multi-frame GIF/TIFF files. Existing output files are not overwritten without `--force`.

Resume an interrupted download:
- Just **re-run the exact same command**. Completed chapters cached in `.oreilly_cache/<book_id>/` (or `<Book Title>/chapters/` with `--keep-chapters`) are automatically validated and reused.
- Pass `--no-resume` to force re-rendering all chapters from scratch.

### All CLI Options

| Option | Default | Description |
| --- | --- | --- |
| `targets` | — | One or more Book IDs/ISBNs or O'Reilly URLs |
| `--batch FILE` | — | Text file with Book IDs/URLs (one per line; `#` comments) |
| `--cookie-file PATH` | auto-detect | Explicit path to cookies file |
| `--cookies STR` | — | Inline `'k=v; k2=v2'` cookie string |
| `--check-cookies` | off | Test session cookie validity and exit |
| `--dry-run` | off | Fetch metadata and list chapters without rendering |
| `-o, --output PATH` | title-based | Exact output PDF path (single book only) |
| `--output-dir DIR` | `.` | Base directory for generated folders/PDFs |
| `--use-id-name` | off | Name folder and PDF with Book ID instead of title |
| `--no-subfolder` | off | Place PDF directly inside `--output-dir` |
| `--keep-chapters` | off | Keep individual chapter PDFs in `<book>/chapters/` |
| `-w, --workers N` | `2` | Parallel Chrome workers (`1–8`; recommended `1–4`) |
| `--timeout SEC` | `20` | Seconds to wait for each chapter SPA to load |
| `--retries N` | `2` | Retry attempts per failed chapter |
| `--no-resume` | off | Ignore cached chapters and render fresh |
| `--page-size SIZE` | `letter` | `letter`, `a4`, `legal`, or CSS dimensions |
| `--margin DIM` | `0.6in` | CSS `@page` margin (e.g., `0.6in`, `15mm`) |
| `--no-resolve-links` | off | Skip cross-chapter link rewriting (faster/less RAM) |
| `--keep-cookies` | off | Keep saved cookies file after a completed download (default: wipe cookies on finish) |
| `--convert` | off | Convert local files to one PDF (bypasses cookie loading) |
| `--force` | off | Overwrite existing output PDF when using `--convert` |
| `--font PATH` | auto-detect | Explicit Unicode TTF font file for `--convert` text inputs |
| `-v, --verbose` | off | Print extra diagnostics (retries, skipped cookies) |

---

## Troubleshooting

| Issue | Solution |
| --- | --- |
| `Authentication failed (401/403)` or login redirect | Your cookies expired or are missing `HttpOnly` auth cookies. Refresh `cookies.json` and re-run to resume. |
| `Resource not found (404)` | Check the ISBN/ID and make sure it's a book (not a video course or live event). |
| Some chapters fail or time out | Re-run the same command to resume only failed chapters. Try `--workers 1 --timeout 35`. |
| Rate limited / slow responses | Reduce `--workers` to `1` and retry later. |
| Code or images look clipped | Try `--page-size a4` or a smaller margin like `--margin 0.45in`. |
| `Failed to start headless Chrome` | Install or update Google Chrome. |
| Very large book uses high RAM during merge | Add `--no-resolve-links` to skip loading named destinations into memory. |

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

---

## Credits & License

- Inspired by and builds upon concepts from [cruzlorite/oreilly2pdf](https://github.com/cruzlorite/oreilly2pdf) (MIT License).
- Licensed under the [MIT License](./LICENSE).
- Please review [DISCLAIMER.md](./DISCLAIMER.md) before using this project.

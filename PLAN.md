# Plan: Integrate Local File-to-PDF Converter

**Project:** `oreilly-pdf-downloader` (`C:\Users\Dmont\OneDrive\Documents\School\Oreilly Download`)
**Stack:** Python 3.10+, `requests`, `selenium`, `pypdf` (existing), plus `fpdf2` (installs `Pillow`). External tool: headless LibreOffice (`soffice`) for `.docx`.
**Branch:** `feat/file-converter` (never push directly to `main`).
**Source Plan:** Adapted from `C:\Users\Dmont\Projects\file converter\PLAN.md`.

## Integration Design
- Add a focused module `file_converter.py` so `oreilly_downloader.py` stays small-diff and backwards compatible with existing book-download commands (`python oreilly_downloader.py <book_id>`).
- Expose conversion both standalone (`python file_converter.py notes.txt photo.jpg report.docx -o out.pdf`) and via `oreilly_downloader.py --convert <files...> -o out.pdf [--force] [--page-size letter]`.
- Reuse `pypdf` for merging intermediate PDFs and atomic temp-file replacement (`os.replace`) so failures never leave a partial output PDF.
- Keep `download_oreilly.bat` compatible with existing download behavior (optional mode picker in Backlog unless requested).

## Dependency Justification (`AGENTS.md` §2)
- **`fpdf2` (installs `Pillow`):** Existing dependencies (`requests`, `selenium`, `pypdf`) cannot wrap/paginate UTF-8 text using Unicode TTF fonts or decode images, apply EXIF orientation, and split multi-frame GIF/TIFF files into PDF pages. `pypdf` is reused for merging.
- **LibreOffice (optional system binary):** Required only when converting `.docx` inputs; raises a clear error if not found on `PATH` or standard Windows install path.

## Spec
- Supported inputs: `.txt`, `.md` (as plain text), `.docx`, `.png`, `.jpg`, `.jpeg`, `.bmp`, `.gif`, `.tiff`.
- Multiple inputs merge into one PDF in argument order; each input starts on a new page.
- **Text (`.txt`, `.md`):** Strict UTF-8 decoding, line wrapping and pagination, Unicode TTF font (system font discovery + explicit override), fail with a clear error if required glyphs are missing in the font.
- **Images (`.png`, `.jpg`, `.jpeg`, `.bmp`, `.gif`, `.tiff`):** Fit within page margins preserving aspect ratio, apply EXIF rotation (`ImageOps.exif_transpose`), one page per frame for multi-frame GIF/TIFF.
- **DOCX (`.docx`):** Convert via headless LibreOffice (`--headless --convert-to pdf`) in a temp dir with a timeout to preserve layout; clear error if LibreOffice is missing or times out.
- **Safety & Errors:** Refuse to overwrite an existing output file without `--force`; validate inputs before writing; write errors to `stderr`, exit code `1`, and leave no partial PDF on failure.
- **Non-regression:** All existing `oreilly_downloader.py` CLI options and unit tests continue to pass without requiring cookies when running `--convert`.

## Tasks
- [x] Create branch `feat/file-converter` from `main`.
- [x] Update `.gitignore` allowlist (`!/AGENTS.md`, `!/PLAN.md`, `!/file_converter.py`, `!/tests/test_file_converter.py`) and fill in Section 1 of `AGENTS.md`.
- [x] Add `fpdf2>=2.8.0` to `requirements.txt` (install locally after approval).
- [x] Write `tests/test_file_converter.py` (`unittest`):
  - Text (`.txt`, `.md` UTF-8 wrapping, pagination, missing-glyph failure).
  - Images (aspect ratio fit, EXIF rotation, multi-frame GIF/TIFF page count).
  - DOCX (mocked LibreOffice success, timeout, and missing binary error).
  - Merged multi-input PDF order (each input starts a new page).
  - Bad inputs: missing file, empty file, unsupported extension, corrupt image, non-UTF-8 text.
  - CLI `--force` overwrite protection, exit codes (`0`/`1`), `stderr` messages, and no partial PDF left behind.
  - `oreilly_downloader.py --convert` works without cookies and does not break existing download tests.
- [x] Implement `file_converter.py` with small, single-purpose functions: `add_text`, `add_image`, `add_docx`, `convert_files_to_pdf`, and standalone `argparse` `main()`.
- [x] Wire `--convert` and `--force` into `oreilly_downloader.py` (bypass cookie loading when `--convert` is used).
- [x] Verify: `python -m unittest discover -s tests -v` passes with zero new warnings; `python -m py_compile oreilly_downloader.py file_converter.py tests/test_file_converter.py` succeeds.
- [x] Visually inspect sample generated PDFs (text + image) and note DOCX requires LibreOffice (not currently installed on this machine).
- [x] Update checkboxes in `PLAN.md`, update `README.md` with `--convert` usage, commit atomically on `feat/file-converter`, push, and open a PR.

## Backlog
- Add a menu option in `download_oreilly.bat` for local file conversion.
- Allow `.pdf` passthrough mixing in `--convert`.
- HTML and spreadsheet input; folder batch mode.
- Optional: append converted local notes/covers when exporting an O'Reilly book.

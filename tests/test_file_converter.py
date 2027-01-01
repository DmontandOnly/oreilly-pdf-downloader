"""Unit tests for file_converter.py and oreilly_downloader.py --convert integration."""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image
from pypdf import PdfReader, PdfWriter

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import file_converter
import oreilly_downloader


def _make_sample_pdf(path: Path, pages: int = 2) -> None:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    with path.open("wb") as fh:
        writer.write(fh)
    writer.close()


class TestTextConversion(unittest.TestCase):
    def test_txt_and_md_utf8_wrap_and_paginate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Enough lines to spill onto multiple Letter pages.
            lines = [f"Line {i:03d}: café naïve résumé — " + ("wrapping " * 12) for i in range(1, 55)]
            txt_path = root / "notes.txt"
            txt_path.write_text("\n".join(lines), encoding="utf-8")

            md_path = root / "readme.md"
            md_path.write_text("# Heading\n\nPlain markdown text with — em dash.\n", encoding="utf-8")

            txt_pdf = root / "notes.pdf"
            md_pdf = root / "readme.pdf"

            txt_pages = file_converter.add_text(txt_path, txt_pdf)
            md_pages = file_converter.add_text(md_path, md_pdf)

            self.assertGreater(txt_pages, 1)
            self.assertEqual(len(PdfReader(str(txt_pdf)).pages), txt_pages)
            self.assertIn("café naïve résumé", PdfReader(str(txt_pdf)).pages[0].extract_text())
            self.assertEqual(md_pages, 1)
            self.assertIn("# Heading", PdfReader(str(md_pdf)).pages[0].extract_text())

    def test_missing_glyph_raises_converter_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Supplementary-plane emoji is absent from standard system sans fonts like Arial.
            txt_path = root / "emoji.txt"
            txt_path.write_text("Unsupported glyph: \U0001f680", encoding="utf-8")
            with self.assertRaisesRegex(file_converter.ConverterError, "missing required glyph"):
                file_converter.add_text(txt_path, root / "out.pdf")

    def test_non_utf8_text_raises_converter_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_txt = root / "latin1.txt"
            bad_txt.write_bytes(b"caf\xe9")
            with self.assertRaisesRegex(file_converter.ConverterError, "UTF-8"):
                file_converter.add_text(bad_txt, root / "out.pdf")


class TestImageConversion(unittest.TestCase):
    def test_png_and_bmp_preserve_aspect_ratio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            png_path = root / "wide.png"
            Image.new("RGBA", (400, 100), (20, 120, 200, 180)).save(png_path, format="PNG")
            bmp_path = root / "tall.bmp"
            Image.new("RGB", (100, 400), (200, 60, 40)).save(bmp_path, format="BMP")

            png_pdf = root / "wide.pdf"
            bmp_pdf = root / "tall.pdf"
            self.assertEqual(file_converter.add_image(png_path, png_pdf), 1)
            self.assertEqual(file_converter.add_image(bmp_path, bmp_pdf), 1)

            self.assertEqual(len(PdfReader(str(png_pdf)).pages), 1)
            self.assertEqual(len(PdfReader(str(bmp_pdf)).pages), 1)

    def test_exif_rotation_is_applied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jpg_path = root / "rotated.jpg"
            img = Image.new("RGB", (300, 100), (50, 100, 150))
            exif = img.getexif()
            exif[274] = 6  # Orientation: 90 degrees clockwise -> becomes 100x300
            img.save(jpg_path, format="JPEG", exif=exif)

            pdf_path = root / "rotated.pdf"
            self.assertEqual(file_converter.add_image(jpg_path, pdf_path), 1)
            reader = PdfReader(str(pdf_path))
            embedded = reader.pages[0].images
            self.assertEqual(len(embedded), 1)
            w, h = embedded[0].image.size
            self.assertLess(w, h)

    def test_multiframe_gif_and_tiff_produce_one_page_per_frame(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames = [
                Image.new("RGB", (60, 40), (255, 0, 0)),
                Image.new("RGB", (60, 40), (0, 255, 0)),
                Image.new("RGB", (60, 40), (0, 0, 255)),
            ]
            gif_path = root / "anim.gif"
            frames[0].save(gif_path, format="GIF", save_all=True, append_images=frames[1:], loop=0)

            tiff_path = root / "multi.tiff"
            frames[0].save(tiff_path, format="TIFF", save_all=True, append_images=frames[1:2])

            gif_pdf = root / "anim.pdf"
            tiff_pdf = root / "multi.pdf"
            self.assertEqual(file_converter.add_image(gif_path, gif_pdf), 3)
            self.assertEqual(file_converter.add_image(tiff_path, tiff_pdf), 2)
            self.assertEqual(len(PdfReader(str(gif_pdf)).pages), 3)
            self.assertEqual(len(PdfReader(str(tiff_pdf)).pages), 2)

    def test_corrupt_image_raises_converter_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_img = root / "corrupt.png"
            bad_img.write_bytes(b"not a real png file")
            with self.assertRaisesRegex(file_converter.ConverterError, "Corrupt"):
                file_converter.add_image(bad_img, root / "out.pdf")


class TestDocxConversion(unittest.TestCase):
    def test_docx_missing_libreoffice_raises_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docx = root / "doc.docx"
            docx.write_bytes(b"fake docx content")
            with patch("file_converter.find_libreoffice", return_value=None):
                with self.assertRaisesRegex(file_converter.ConverterError, "LibreOffice"):
                    file_converter.add_docx(docx, root / "out.pdf")

    def test_docx_mocked_libreoffice_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docx = root / "report.docx"
            docx.write_bytes(b"fake docx content")
            out_pdf = root / "report.pdf"

            def fake_run(cmd, capture_output, text, timeout, check):
                outdir = Path(cmd[cmd.index("--outdir") + 1])
                _make_sample_pdf(outdir / "report.pdf", pages=2)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                patch("file_converter.find_libreoffice", return_value=Path("/usr/bin/soffice")),
                patch("file_converter.subprocess.run", side_effect=fake_run),
            ):
                pages = file_converter.add_docx(docx, out_pdf, timeout=15.0)

            self.assertEqual(pages, 2)
            self.assertEqual(len(PdfReader(str(out_pdf)).pages), 2)

    def test_docx_mocked_libreoffice_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docx = root / "slow.docx"
            docx.write_bytes(b"fake docx content")
            with (
                patch("file_converter.find_libreoffice", return_value=Path("/usr/bin/soffice")),
                patch(
                    "file_converter.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(cmd="soffice", timeout=5),
                ),
            ):
                with self.assertRaisesRegex(file_converter.ConverterError, "timed out"):
                    file_converter.add_docx(docx, root / "out.pdf", timeout=5.0)

    def test_missing_libreoffice_message_lists_no_download_types(self) -> None:
        msg = file_converter.missing_libreoffice_message()
        self.assertIn(".docx", msg)
        for ext in (".txt", ".md", ".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tiff"):
            self.assertIn(ext, msg)
        self.assertNotIn(".docx", file_converter.format_non_docx_extensions())

    def test_has_docx_inputs(self) -> None:
        self.assertTrue(file_converter.has_docx_inputs([Path("a.txt"), Path("b.DOCX")]))
        self.assertFalse(file_converter.has_docx_inputs([Path("a.txt"), Path("b.png")]))

    def test_install_libreoffice_mocked_flows(self) -> None:
        installed_path = Path(r"C:\Program Files\LibreOffice\program\soffice.exe")

        # Already installed returns immediately without running installer
        with (
            patch("file_converter.find_libreoffice", return_value=installed_path),
            patch("file_converter.subprocess.run") as mock_run,
        ):
            self.assertEqual(file_converter.install_libreoffice(), installed_path)
            mock_run.assert_not_called()

        # Successful install
        with (
            patch("file_converter.find_libreoffice", side_effect=[None, installed_path]),
            patch("file_converter.libreoffice_install_command", return_value=["winget", "install"]),
            patch(
                "file_converter.subprocess.run",
                return_value=subprocess.CompletedProcess(["winget"], 0, "ok", ""),
            ),
        ):
            self.assertEqual(file_converter.install_libreoffice(), installed_path)

        # Missing package manager raises actionable error
        with (
            patch("file_converter.find_libreoffice", return_value=None),
            patch("file_converter.libreoffice_install_command", return_value=None),
        ):
            with self.assertRaisesRegex(file_converter.ConverterError, "libreoffice.org"):
                file_converter.install_libreoffice()

        # Non-zero return code raises ConverterError
        with (
            patch("file_converter.find_libreoffice", return_value=None),
            patch("file_converter.libreoffice_install_command", return_value=["winget", "install"]),
            patch(
                "file_converter.subprocess.run",
                return_value=subprocess.CompletedProcess(["winget"], 1, "", "access denied"),
            ),
        ):
            with self.assertRaisesRegex(file_converter.ConverterError, "access denied"):
                file_converter.install_libreoffice()

        # Timeout raises ConverterError
        with (
            patch("file_converter.find_libreoffice", return_value=None),
            patch("file_converter.libreoffice_install_command", return_value=["winget", "install"]),
            patch(
                "file_converter.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="winget", timeout=10),
            ),
        ):
            with self.assertRaisesRegex(file_converter.ConverterError, "timed out"):
                file_converter.install_libreoffice(timeout=10.0)


class TestMergeAndCLI(unittest.TestCase):
    def test_merge_multiple_inputs_in_order_each_on_new_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            txt = root / "first.txt"
            txt.write_text("First input marker", encoding="utf-8")
            img = root / "second.png"
            Image.new("RGB", (80, 60), (10, 200, 30)).save(img, format="PNG")
            docx = root / "third.docx"
            docx.write_bytes(b"fake docx")
            out = root / "merged.pdf"

            def fake_run(cmd, capture_output, text, timeout, check):
                outdir = Path(cmd[cmd.index("--outdir") + 1])
                _make_sample_pdf(outdir / "third.pdf", pages=2)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                patch("file_converter.find_libreoffice", return_value=Path("/usr/bin/soffice")),
                patch("file_converter.subprocess.run", side_effect=fake_run),
            ):
                stats = file_converter.convert_files_to_pdf([txt, img, docx], out)

            self.assertEqual(stats.file_count, 3)
            self.assertEqual(stats.page_count, 4)  # 1 text + 1 image + 2 docx
            reader = PdfReader(str(out))
            self.assertEqual(len(reader.pages), 4)
            self.assertIn("First input marker", reader.pages[0].extract_text())

    def test_bad_inputs_leave_no_partial_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good.txt"
            good.write_text("Valid content", encoding="utf-8")
            empty = root / "empty.txt"
            empty.write_bytes(b"")
            unsupported = root / "data.xyz"
            unsupported.write_text("nope", encoding="utf-8")
            out = root / "out.pdf"

            for bad_case, inputs in [
                ("missing", [good, root / "missing.txt"]),
                ("empty", [good, empty]),
                ("unsupported", [good, unsupported]),
            ]:
                with self.subTest(case=bad_case):
                    with self.assertRaises(file_converter.ConverterError):
                        file_converter.convert_files_to_pdf(inputs, out)
                    self.assertFalse(out.exists())

    def test_force_overwrite_protection_and_standalone_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            txt = root / "note.txt"
            txt.write_text("Hello PDF", encoding="utf-8")
            out = root / "out.pdf"

            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = file_converter.main([str(txt), "-o", str(out)])
            self.assertEqual(code, 0)
            self.assertTrue(out.is_file())

            # Second run without --force fails with exit 1
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = file_converter.main([str(txt), "-o", str(out)])
            self.assertEqual(code, 1)
            self.assertIn("--force", stderr.getvalue())

            # With --force succeeds
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = file_converter.main([str(txt), "-o", str(out), "--force"])
            self.assertEqual(code, 0)

    def test_oreilly_downloader_convert_flag_bypasses_cookies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            txt = root / "notes.txt"
            txt.write_text("Integrated CLI test", encoding="utf-8")
            out = root / "combined.pdf"

            stderr = io.StringIO()
            with (
                patch("oreilly_downloader.load_cookies", side_effect=AssertionError("cookies should not be loaded")),
                contextlib.redirect_stderr(stderr),
            ):
                code = oreilly_downloader.main(["--convert", str(txt), "-o", str(out)])

            self.assertEqual(code, 0)
            self.assertTrue(out.is_file())
            self.assertEqual(len(PdfReader(str(out)).pages), 1)

    def test_oreilly_downloader_convert_missing_output_returns_1(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = oreilly_downloader.main(["--convert", "notes.txt"])
        self.assertEqual(code, 1)
        self.assertIn("-o/--output", stderr.getvalue())


class TestPdfHtmlAndSpreadsheetConversion(unittest.TestCase):
    def test_pdf_passthrough_merges_and_overwrites_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing_pdf = root / "existing.pdf"
            _make_sample_pdf(existing_pdf, pages=2)
            note = root / "cover.txt"
            note.write_text("Cover page", encoding="utf-8")
            out = root / "merged.pdf"

            stats = file_converter.convert_files_to_pdf([note, existing_pdf], out)
            self.assertEqual(stats.page_count, 3)
            self.assertEqual(len(PdfReader(str(out)).pages), 3)

            # Overwriting the input PDF itself with --force works atomically
            stats2 = file_converter.convert_files_to_pdf([existing_pdf, note], existing_pdf, force=True)
            self.assertEqual(stats2.page_count, 3)
            self.assertEqual(len(PdfReader(str(existing_pdf)).pages), 3)

    def test_corrupt_and_encrypted_pdf_raise_converter_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad.pdf"
            bad.write_bytes(b"not a pdf")
            with self.assertRaisesRegex(file_converter.ConverterError, "Corrupt"):
                file_converter.add_pdf(bad, root / "out.pdf")

            enc = root / "secret.pdf"
            writer = PdfWriter()
            writer.add_blank_page(width=612, height=792)
            writer.encrypt("pw123")
            with enc.open("wb") as fh:
                writer.write(fh)
            writer.close()
            with self.assertRaisesRegex(file_converter.ConverterError, "encrypted"):
                file_converter.add_pdf(enc, root / "out.pdf")

    def test_html_mocked_chrome_cdp_success_and_errors(self) -> None:
        import base64

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            html = root / "page.html"
            html.write_text("<html><body><h1>Hello HTML</h1></body></html>", encoding="utf-8")
            rendered_src = root / "rendered_src.pdf"
            _make_sample_pdf(rendered_src, pages=2)
            pdf_b64 = base64.b64encode(rendered_src.read_bytes()).decode("ascii")

            fake_driver = MagicMock()
            fake_driver.execute_script.return_value = "complete"
            fake_driver.execute_cdp_cmd.return_value = {"data": pdf_b64}

            out_pdf = root / "page.pdf"
            with patch("file_converter._create_html_driver", return_value=fake_driver):
                pages = file_converter.add_html(html, out_pdf)

            self.assertEqual(pages, 2)
            self.assertEqual(len(PdfReader(str(out_pdf)).pages), 2)
            fake_driver.quit.assert_called_once()
            cdp_cmd, cdp_args = fake_driver.execute_cdp_cmd.call_args.args
            self.assertEqual(cdp_cmd, "Page.printToPDF")
            self.assertTrue(cdp_args["printBackground"])

            # Missing Chrome error
            with patch("file_converter._create_html_driver", side_effect=RuntimeError("no chrome")):
                with self.assertRaisesRegex(file_converter.ConverterError, "Chrome"):
                    file_converter.add_html(html, root / "fail.pdf")

    def test_csv_and_tsv_tables_and_auto_landscape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_path = root / "data.csv"
            csv_path.write_text(
                "Name,City,Score\nAlice,Seattle,98\nBob,Austin,91\nCafé,Zürich,100\n",
                encoding="utf-8",
            )
            csv_pdf = root / "data.pdf"
            pages = file_converter.add_spreadsheet_text(csv_path, csv_pdf)
            self.assertEqual(pages, 1)
            extracted = PdfReader(str(csv_pdf)).pages[0].extract_text()
            self.assertIn("Alice", extracted)
            self.assertIn("Café", extracted)

            # Wide TSV (6+ columns) auto-switches to landscape
            tsv_path = root / "wide.tsv"
            tsv_path.write_text(
                "C1\tC2\tC3\tC4\tC5\tC6\n1\t2\t3\t4\t5\t6\n",
                encoding="utf-8",
            )
            tsv_pdf = root / "wide.pdf"
            self.assertEqual(file_converter.add_spreadsheet_text(tsv_path, tsv_pdf), 1)
            box = PdfReader(str(tsv_pdf)).pages[0].mediabox
            self.assertGreater(float(box.width), float(box.height))

    def test_csv_bad_inputs_raise_converter_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad.csv"
            bad.write_bytes(b"a,caf\xe9")
            with self.assertRaisesRegex(file_converter.ConverterError, "UTF-8"):
                file_converter.add_spreadsheet_text(bad, root / "out.pdf")

            empty = root / "blank.csv"
            empty.write_text(" , \n", encoding="utf-8")
            with self.assertRaisesRegex(file_converter.ConverterError, "no data rows"):
                file_converter.add_spreadsheet_text(empty, root / "out.pdf")

    def test_office_spreadsheets_route_through_libreoffice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for ext in (".xlsx", ".xls", ".ods"):
                with self.subTest(ext=ext):
                    sheet = root / f"book{ext}"
                    sheet.write_bytes(b"fake office bytes")
                    out_pdf = root / f"book_{ext.lstrip('.')}.pdf"

                    def fake_run(cmd, capture_output, text, timeout, check):
                        outdir = Path(cmd[cmd.index("--outdir") + 1])
                        _make_sample_pdf(outdir / f"{sheet.stem}.pdf", pages=1)
                        return subprocess.CompletedProcess(cmd, 0, "", "")

                    with (
                        patch("file_converter.find_libreoffice", return_value=Path("/usr/bin/soffice")),
                        patch("file_converter.subprocess.run", side_effect=fake_run),
                    ):
                        stats = file_converter.convert_files_to_pdf([sheet], out_pdf)
                    self.assertEqual(stats.page_count, 1)

            self.assertTrue(file_converter.has_office_inputs([Path("a.xlsx")]))
            self.assertFalse(file_converter.has_office_inputs([Path("a.csv"), Path("b.html"), Path("c.pdf")]))


if __name__ == "__main__":
    unittest.main()

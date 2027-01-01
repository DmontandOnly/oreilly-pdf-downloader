"""Unit tests for file_converter.py and oreilly_downloader.py --convert integration."""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()

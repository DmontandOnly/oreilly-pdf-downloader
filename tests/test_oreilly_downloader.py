"""Unit tests for oreilly_downloader.py (no network or Chrome required)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    TextStringObject,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import oreilly_downloader as od  # noqa: E402


def _make_blank_pdf(path: Path, pages: int = 1, link_uri: str | None = None, named_dest: str | None = None) -> None:
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=612, height=792)
        if link_uri:
            annot = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Annot"),
                    NameObject("/Subtype"): NameObject("/Link"),
                    NameObject("/Rect"): ArrayObject(
                        [FloatObject(10), FloatObject(10), FloatObject(100), FloatObject(30)]
                    ),
                    NameObject("/A"): DictionaryObject(
                        {
                            NameObject("/S"): NameObject("/URI"),
                            NameObject("/URI"): TextStringObject(link_uri),
                        }
                    ),
                }
            )
            page[NameObject("/Annots")] = ArrayObject([writer._add_object(annot)])
    if named_dest:
        writer.add_named_destination(named_dest, 0)
    with path.open("wb") as fh:
        writer.write(fh)
    writer.close()


class TestInputParsing(unittest.TestCase):
    def test_extract_book_id_raw_and_hyphenated(self) -> None:
        self.assertEqual(od.extract_book_id("9781787785144"), "9781787785144")
        self.assertEqual(od.extract_book_id("978-1-787-78514-4"), "9781787785144")
        self.assertEqual(od.extract_book_id("  9781787121072  "), "9781787121072")

    def test_extract_book_id_from_urls_and_urn(self) -> None:
        self.assertEqual(
            od.extract_book_id("https://learning.oreilly.com/library/view/my-book/9781787785144/ch01.html"),
            "9781787785144",
        )
        self.assertEqual(
            od.extract_book_id("https://learning.oreilly.com/library/view/-/9781787121072/"),
            "9781787121072",
        )
        self.assertEqual(
            od.extract_book_id("https://learning.oreilly.com/api/v2/epubs/urn:orm:book:9781787121072/"),
            "9781787121072",
        )
        self.assertEqual(
            od.extract_book_id("urn:orm:book:978-1-787-12107-2"),
            "9781787121072",
        )

    def test_extract_book_id_invalid(self) -> None:
        with self.assertRaises(od.DownloaderError):
            od.extract_book_id("")
        with self.assertRaises(od.DownloaderError):
            od.extract_book_id("https://learning.oreilly.com/home/")
        with self.assertRaises(od.DownloaderError):
            od.extract_book_id("not a valid id!")

    def test_sanitize_filename(self) -> None:
        self.assertEqual(
            od.sanitize_filename('AI: Ethics, Social & Security? "Vol. 1" '),
            "AI - Ethics, Social & Security - Vol. 1",
        )
        self.assertEqual(od.sanitize_filename("CON", fallback="9781234567890"), "9781234567890")
        self.assertEqual(od.sanitize_filename("...", fallback="9781234567890"), "9781234567890")
        self.assertLessEqual(len(od.sanitize_filename("A" * 200)), 120)

    def test_load_batch_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            batch_file = Path(tmp) / "books.txt"
            batch_file.write_text(
                "# Comment line\n\n9781787785144\nhttps://learning.oreilly.com/library/view/x/9781787121072/\n",
                encoding="utf-8",
            )
            self.assertEqual(
                od.load_batch_ids(batch_file),
                ["9781787785144", "https://learning.oreilly.com/library/view/x/9781787121072/"],
            )


class TestCookieParsing(unittest.TestCase):
    def test_json_dict(self) -> None:
        raw = json.dumps({"orm-jwt": "abc123", "session": "xyz"})
        self.assertEqual(od.parse_cookie_content(raw), {"orm-jwt": "abc123", "session": "xyz"})

    def test_json_array_filters_domain(self) -> None:
        raw = json.dumps(
            [
                {"name": "orm-jwt", "value": "token123", "domain": ".oreilly.com"},
                {"name": "other", "value": "ignoreme", "domain": ".example.com"},
            ]
        )
        self.assertEqual(od.parse_cookie_content(raw), {"orm-jwt": "token123"})

    def test_netscape_format(self) -> None:
        raw = (
            "# Netscape HTTP Cookie File\n"
            ".oreilly.com\tTRUE\t/\tTRUE\t0\torm-jwt\ttoken456\n"
            "#HttpOnly_.oreilly.com\tTRUE\t/\tTRUE\t0\tsessionid\tsess789\n"
            ".example.com\tTRUE\t/\tFALSE\t0\tignored\tno\n"
        )
        self.assertEqual(
            od.parse_cookie_content(raw),
            {"orm-jwt": "token456", "sessionid": "sess789"},
        )

    def test_raw_header_string(self) -> None:
        raw = "orm-jwt=abc=123; sessionid=def456"
        self.assertEqual(
            od.parse_cookie_content(raw),
            {"orm-jwt": "abc=123", "sessionid": "def456"},
        )

    def test_rejects_empty_placeholder_and_bad_json(self) -> None:
        with self.assertRaises(od.DownloaderError):
            od.parse_cookie_content("   ")
        with self.assertRaises(od.DownloaderError):
            od.parse_cookie_content('{"k": "PASTE_YOUR_COOKIE_VALUE_HERE"}')
        with self.assertRaises(od.DownloaderError):
            od.parse_cookie_content("{not valid json")

    def test_find_default_cookie_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "Cookies.JSON"
            target.write_text('{"a": "b"}', encoding="utf-8")
            self.assertEqual(od.find_default_cookie_file([root]), target.resolve())


class TestCleanupJsAndPdfMerge(unittest.TestCase):
    def test_cleanup_js_escapes_special_characters(self) -> None:
        js = od.build_cleanup_js("9781234567890", ["ch'1.xhtml", "ch\"2.xhtml"], page_size="a4", margin="15mm")
        self.assertIn(json.dumps("ch'1.xhtml"), js)
        self.assertIn("210mm 297mm", js)
        self.assertIn("margin: 15mm", js)
        self.assertIn("pre-wrap", js)

    def test_is_valid_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.pdf"
            bad = Path(tmp) / "bad.pdf"
            _make_blank_pdf(good, pages=1)
            bad.write_bytes(b"not a pdf")
            self.assertTrue(od.is_valid_pdf(good))
            self.assertFalse(od.is_valid_pdf(bad))
            self.assertFalse(od.is_valid_pdf(Path(tmp) / "missing.pdf"))

    def test_merge_and_enhance_pdfs_with_bookmarks_metadata_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            book_id = "9781787785144"
            ch1 = root / "0000_ch1.pdf"
            ch2 = root / "0001_ch2.pdf"
            out = root / "merged.pdf"

            _make_blank_pdf(
                ch1,
                pages=2,
                link_uri=f"https://learning.oreilly.com/library/view/-/{book_id}/ch2.xhtml#sec_intro",
            )
            _make_blank_pdf(ch2, pages=1, named_dest="sec_intro")

            stats = od.merge_and_enhance_pdfs(
                [ch1, ch2],
                out,
                chapter_titles=["Chapter 1: Intro", "Chapter 2: Deep Dive"],
                book_id=book_id,
                title="Test Book",
                authors=("Ada Lovelace", "Grace Hopper"),
                resolve_links=True,
            )

            self.assertEqual(stats.page_count, 3)
            self.assertEqual(stats.bookmark_count, 2)
            self.assertEqual(stats.links_resolved, 2)
            self.assertTrue(od.is_valid_pdf(out))

            reader = PdfReader(str(out))
            self.assertEqual(len(reader.pages), 3)
            self.assertEqual(reader.metadata.get("/Title"), "Test Book")
            self.assertEqual(reader.metadata.get("/Author"), "Ada Lovelace, Grace Hopper")
            self.assertEqual(len(reader.outline), 2)

            ann = reader.pages[0]["/Annots"][0].get_object()
            action = ann["/A"].get_object()
            self.assertEqual(str(action["/S"]), "/GoTo")
            self.assertEqual(str(action["/D"]), "sec_intro")


if __name__ == "__main__":
    unittest.main()

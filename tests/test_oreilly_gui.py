"""Unit tests for oreilly_gui.py and new render_chapters / output-path hooks."""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pypdf import PdfWriter

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import oreilly_downloader as od  # noqa: E402
import oreilly_gui as gui  # noqa: E402


def _make_blank_pdf(path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    with path.open("wb") as fh:
        writer.write(fh)
    writer.close()


def _make_sample_book(book_id: str = "9781787785144", title: str = "Designing Data: Apps?") -> od.BookMeta:
    chapters = (
        od.Chapter(ourn="o1", title="Chapter 1", reference_id="x-/ch01.xhtml", filename="ch01.xhtml", url="https://example.com/1"),
        od.Chapter(ourn="o2", title="Chapter 2", reference_id="x-/ch02.xhtml", filename="ch02.xhtml", url="https://example.com/2"),
    )
    return od.BookMeta(book_id=book_id, title=title, authors=("Author One",), chapters=chapters)


class TestGuiHelpers(unittest.TestCase):
    def test_parse_targets_text_mixed_delimiters_and_comments(self) -> None:
        raw = (
            "# Batch header\n"
            "9781787785144, https://learning.oreilly.com/library/view/foo/9781787121072/\n"
            "\n"
            "978-0-13-468599-1; 9781492078005\n"
        )
        self.assertEqual(
            gui.parse_targets_text(raw),
            [
                "9781787785144",
                "https://learning.oreilly.com/library/view/foo/9781787121072/",
                "978-0-13-468599-1",
                "9781492078005",
            ],
        )

    def test_add_targets_to_queue_deduplicates_and_reports_invalid(self) -> None:
        existing = [gui.QueueItem(raw_target="9781787785144", book_id="9781787785144")]
        added, dups, errs = gui.add_targets_to_queue(
            existing,
            [
                "https://learning.oreilly.com/library/view/x/9781787785144/",
                "978-1-787-12107-2",
                "not valid!",
                "9781787121072",
            ],
        )
        self.assertEqual([item.book_id for item in added], ["9781787121072"])
        self.assertEqual(dups, ["9781787785144", "9781787121072"])
        self.assertEqual(len(errs), 1)

    def test_prefs_roundtrip_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs_file = Path(tmp) / "prefs.json"
            prefs = gui.GuiPrefs(
                output_dir=str(Path(tmp) / "Books"),
                cookie_file=str(Path(tmp) / "cookies.json"),
                workers=4,
                page_size="a4",
                margin="12mm",
                keep_chapters=True,
                create_subfolder=True,
                resolve_links=False,
                resume=True,
                timeout=35.0,
                retries=3,
            )
            gui.save_prefs(prefs, prefs_file)
            loaded = gui.load_prefs(prefs_file)
            self.assertEqual(loaded, prefs)

            prefs_file.write_text('{"workers": 99, "timeout": 1, "retries": -2}', encoding="utf-8")
            clamped = gui.load_prefs(prefs_file)
            self.assertEqual(clamped.workers, 8)
            self.assertEqual(clamped.timeout, 5.0)
            self.assertEqual(clamped.retries, 0)

            prefs_file.write_text("{broken json", encoding="utf-8")
            fallback = gui.load_prefs(prefs_file)
            self.assertEqual(fallback.workers, 2)

    def test_queue_item_retry_preserves_completed_chapters(self) -> None:
        item = gui.QueueItem(
            raw_target="9781787785144",
            book_id="9781787785144",
            title="Designing Data: Apps?",
            status="partial",
            total_chapters=3,
            completed_chapters=2,
            failed_chapters=1,
            error_message="1 chapter(s) failed: timeout",
            chapters=[
                gui.ChapterState(0, "Ch 1", "ch1.xhtml", status="done"),
                gui.ChapterState(1, "Ch 2", "ch2.xhtml", status="cached"),
                gui.ChapterState(2, "Ch 3", "ch3.xhtml", status="failed", detail="timeout"),
            ],
        )
        self.assertTrue(item.is_retryable)
        self.assertEqual(item.pdf_filename, "Designing Data - Apps.pdf")
        item.prepare_for_retry()
        self.assertEqual(item.status, "queued")
        self.assertTrue(item.force_resume)
        self.assertEqual(item.failed_chapters, 0)
        self.assertEqual(item.completed_chapters, 2)
        self.assertEqual([c.status for c in item.chapters], ["cached", "cached", "pending"])


class TestCoreDownloaderHooks(unittest.TestCase):
    def test_resolve_book_output_paths_flat_and_subfolder(self) -> None:
        book = _make_sample_book()
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            flat_pdf, flat_cache = od.resolve_book_output_paths(
                book, output_dir=out_dir, no_subfolder=True, keep_chapters=False
            )
            self.assertEqual(flat_pdf, (out_dir / "Designing Data - Apps.pdf").resolve())
            self.assertEqual(flat_cache, (out_dir / ".oreilly_cache" / "Designing Data - Apps").resolve())

            flat_kept_pdf, flat_kept_chapters = od.resolve_book_output_paths(
                book, output_dir=out_dir, no_subfolder=True, keep_chapters=True
            )
            self.assertEqual(flat_kept_pdf, (out_dir / "Designing Data - Apps.pdf").resolve())
            self.assertEqual(flat_kept_chapters, (out_dir / "Designing Data - Apps (chapters)").resolve())

            sub_pdf, sub_chapters = od.resolve_book_output_paths(
                book, output_dir=out_dir, no_subfolder=False, keep_chapters=True
            )
            self.assertEqual(
                sub_pdf,
                (out_dir / "Designing Data - Apps" / "Designing Data - Apps.pdf").resolve(),
            )
            self.assertEqual(
                sub_chapters,
                (out_dir / "Designing Data - Apps" / "chapters").resolve(),
            )

    def test_render_chapters_respects_stop_event_and_emits_events(self) -> None:
        book = _make_sample_book()
        events: list[tuple[int, str]] = []

        def on_event(_stats: od.RenderStats, idx: int, _ch: od.Chapter, status: str, _detail: str) -> None:
            events.append((idx, status))

        with tempfile.TemporaryDirectory() as tmp:
            chapters_dir = Path(tmp)
            cached_path = chapters_dir / od.safe_chapter_filename(0, book.chapters[0])
            _make_blank_pdf(cached_path)

            stop = threading.Event()
            stop.set()
            _paths, stats = od.render_chapters(
                book,
                {"session": "abc"},
                chapters_dir,
                workers=1,
                resume=True,
                on_chapter_event=on_event,
                stop_event=stop,
            )
            self.assertTrue(stats.cancelled)
            self.assertEqual(stats.cached, 1)
            self.assertEqual(stats.failures, [])
            self.assertEqual(events, [(0, "cached")])

    def test_render_chapters_fatal_auth_error_records_failure(self) -> None:
        book = _make_sample_book()
        events: list[tuple[int, str]] = []

        def on_event(_stats: od.RenderStats, idx: int, _ch: od.Chapter, status: str, _detail: str) -> None:
            events.append((idx, status))

        with tempfile.TemporaryDirectory() as tmp:
            chapters_dir = Path(tmp)
            fake_driver = mock.MagicMock()
            with (
                mock.patch.object(od, "_make_driver", return_value=fake_driver),
                mock.patch.object(od, "_inject_cookies"),
                mock.patch.object(
                    od,
                    "_render_single_chapter",
                    side_effect=od.DownloaderError("Cookies expired"),
                ),
            ):
                _paths, stats = od.render_chapters(
                    book,
                    {"session": "abc"},
                    chapters_dir,
                    workers=1,
                    retries=2,
                    on_chapter_event=on_event,
                )
            self.assertFalse(stats.cancelled)
            self.assertEqual(len(stats.failures), 1)
            self.assertIn((0, "failed"), events)

    def test_clear_saved_cookies_removes_real_cookies_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cookies_json = root / "cookies.json"
            cookies_txt = root / "Cookies.txt"
            custom_cookie = root / "my_session.json"
            example_json = root / "cookies.example.json"
            unrelated = root / "notes.txt"

            for p in (cookies_json, cookies_txt, custom_cookie, example_json, unrelated):
                p.write_text('{"secret": "value"}', encoding="utf-8")

            removed = od.clear_saved_cookies(
                explicit_paths=[custom_cookie, example_json],
                search_dirs=[root],
            )
            self.assertEqual(
                sorted(p.name for p in removed),
                ["Cookies.txt", "cookies.json", "my_session.json"],
            )
            self.assertFalse(cookies_json.exists())
            self.assertFalse(cookies_txt.exists())
            self.assertFalse(custom_cookie.exists())
            self.assertTrue(example_json.exists())
            self.assertTrue(unrelated.exists())

    def test_quit_driver_clears_browser_cookies_and_storage(self) -> None:
        book = _make_sample_book()
        fake_driver = mock.MagicMock()
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(od, "_make_driver", return_value=fake_driver),
                mock.patch.object(od, "_inject_cookies"),
                mock.patch.object(od, "_render_single_chapter"),
            ):
                od.render_chapters(
                    book,
                    {"session": "abc"},
                    Path(tmp),
                    workers=1,
                    retries=0,
                )
        fake_driver.delete_all_cookies.assert_called_once()
        fake_driver.execute_cdp_cmd.assert_any_call("Network.clearBrowserCookies", {})
        fake_driver.execute_cdp_cmd.assert_any_call(
            "Storage.clearDataForOrigin",
            {"origin": od.BASE_URL, "storageTypes": "all"},
        )
        fake_driver.quit.assert_called_once()

    def test_cli_main_clears_cookies_after_success_unless_keep_cookies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cookie_file = Path(tmp) / "cookies.json"
            cookie_file.write_text('{"orm-jwt": "secret"}', encoding="utf-8")
            with mock.patch.object(od, "_process_book", return_value=True):
                rc_keep = od.main(
                    ["9781787785144", "--cookie-file", str(cookie_file), "--keep-cookies"]
                )
            self.assertEqual(rc_keep, 0)
            self.assertTrue(cookie_file.exists())

            with mock.patch.object(od, "_process_book", return_value=True):
                rc_clear = od.main(["9781787785144", "--cookie-file", str(cookie_file)])
            self.assertEqual(rc_clear, 0)
            self.assertFalse(cookie_file.exists())

    def test_clear_cookies_on_exit_pref_defaults_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs_file = Path(tmp) / "prefs.json"
            prefs = gui.load_prefs(prefs_file)
            self.assertTrue(prefs.clear_cookies_on_exit)
            prefs.clear_cookies_on_exit = False
            gui.save_prefs(prefs, prefs_file)
            self.assertFalse(gui.load_prefs(prefs_file).clear_cookies_on_exit)

    def test_get_app_dir_frozen_and_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "OReillyPDFDownloader.exe"
            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
            ):
                self.assertEqual(od.get_app_dir(), Path(tmp).resolve())
        self.assertEqual(od.get_app_dir(), Path(od.__file__).resolve().parent)

    def test_should_prompt_cookie_setup(self) -> None:
        self.assertTrue(gui.should_prompt_cookie_setup(has_cookies=False, show_on_launch=True))
        self.assertFalse(gui.should_prompt_cookie_setup(has_cookies=True, show_on_launch=True))
        self.assertFalse(gui.should_prompt_cookie_setup(has_cookies=False, show_on_launch=False))
        self.assertFalse(gui.should_prompt_cookie_setup(has_cookies=True, show_on_launch=False))

    def test_save_pasted_cookies_and_snippet(self) -> None:
        self.assertIn("document.cookie", gui.COOKIE_EXPORT_JS)
        self.assertIn("copy(", gui.COOKIE_EXPORT_JS)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "cookies.json"
            saved_path, count = gui.save_pasted_cookies('{"orm-jwt": "tok", "s": "1"}', dest=dest)
            self.assertEqual(saved_path, dest)
            self.assertEqual(count, 2)
            self.assertEqual(od.parse_cookie_content(dest.read_text(encoding="utf-8")), {"orm-jwt": "tok", "s": "1"})
            with self.assertRaises(od.DownloaderError):
                gui.save_pasted_cookies("{bad json", dest=dest)

    def test_show_cookie_setup_on_launch_pref_defaults_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs_file = Path(tmp) / "prefs.json"
            prefs = gui.load_prefs(prefs_file)
            self.assertTrue(prefs.show_cookie_setup_on_launch)
            prefs.show_cookie_setup_on_launch = False
            gui.save_prefs(prefs, prefs_file)
            self.assertFalse(gui.load_prefs(prefs_file).show_cookie_setup_on_launch)

    def test_diagnose_missing_article_cases(self) -> None:
        login_drv = mock.MagicMock()
        login_drv.execute_script.return_value = {
            "url": "https://learning.oreilly.com/member/login/",
            "title": "Sign In - O'Reilly",
            "text": "Sign in to O'Reilly Learning",
        }
        msg, fatal = od._diagnose_missing_article(login_drv)
        self.assertTrue(fatal)
        self.assertIn("login", msg.lower())

        cf_drv = mock.MagicMock()
        cf_drv.execute_script.return_value = {
            "url": "https://learning.oreilly.com/library/view/-/9781787121072/ch01.html",
            "title": "Just a moment...",
            "text": "Verify you are human",
        }
        msg, fatal = od._diagnose_missing_article(cf_drv)
        self.assertTrue(fatal)
        self.assertIn("verification", msg.lower())

        unknown_drv = mock.MagicMock()
        unknown_drv.execute_script.return_value = {
            "url": "https://learning.oreilly.com/library/view/-/9781787121072/ch01.html",
            "title": "Arduino Book",
            "text": "Unexpected container",
        }
        msg, fatal = od._diagnose_missing_article(unknown_drv)
        self.assertFalse(fatal)
        self.assertIn("Arduino Book", msg)
        self.assertIn("Unexpected container", msg)

        # Book preface text mentioning O'Reilly sign-in must NOT trigger a fatal login error
        preface_drv = mock.MagicMock()
        preface_drv.execute_script.return_value = {
            "url": "https://learning.oreilly.com/library/view/arduino-building-exciting/9781787121072/pr01.html",
            "title": "Arduino: Building exciting LED based projects",
            "text": "If you haven't already, sign in to O'Reilly to bookmark this chapter.",
        }
        _msg, fatal = od._diagnose_missing_article(preface_drv)
        self.assertFalse(fatal)

    def test_inject_cookies_reports_counts_and_skips(self) -> None:
        logs: list[str] = []
        fake_driver = mock.MagicMock()

        def add_cookie_side_effect(payload: dict) -> None:
            if payload["name"] == "bad_cookie":
                raise RuntimeError("invalid cookie domain")

        fake_driver.add_cookie.side_effect = add_cookie_side_effect
        injected, skipped = od._inject_cookies(
            fake_driver,
            {"good": "1", "bad_cookie": "2"},
            on_log=logs.append,
        )
        self.assertEqual(injected, 1)
        self.assertEqual(skipped, ["bad_cookie"])
        self.assertTrue(any("1/2" in line and "bad_cookie" in line for line in logs))

    def test_find_article_js_used_across_scripts(self) -> None:
        cleanup_js = od.build_cleanup_js("9781787121072", ["ch01.html"])
        self.assertTrue(cleanup_js.lstrip().startswith("return (function()"))
        self.assertIn("findArticle()", cleanup_js)
        self.assertIn("#sbo-rt-content", cleanup_js)
        self.assertIn("findArticle()", od.SCROLL_AND_WAIT_IMAGES_JS)


class TestGuiConverterHelpers(unittest.TestCase):
    def test_supported_extensions_match_file_converter(self) -> None:
        import file_converter as fc

        self.assertEqual(gui.converter_supported_extensions(), tuple(sorted(fc.SUPPORTED_EXTENSIONS)))

    def test_add_unique_paths_deduplicates(self) -> None:
        p1 = Path("C:/tmp/notes.txt")
        p2 = Path("C:/tmp/photo.png")
        merged, skipped = gui.add_unique_paths([p1], [p1, p2, Path("C:/tmp/NOTES.TXT")])
        expected_skipped = 2 if sys.platform.startswith("win") else 1
        self.assertEqual(skipped, expected_skipped)
        self.assertEqual(merged[0], p1)
        self.assertEqual(merged[1], p2)

    def test_reorder_paths_moves_and_clamps(self) -> None:
        paths = [Path("a.txt"), Path("b.txt"), Path("c.txt")]
        moved, idx = gui.reorder_paths(paths, 2, -1)
        self.assertEqual(moved, [Path("a.txt"), Path("c.txt"), Path("b.txt")])
        self.assertEqual(idx, 1)

        clamped, idx = gui.reorder_paths(paths, 0, -1)
        self.assertEqual(clamped, paths)
        self.assertEqual(idx, 0)

        clamped_end, idx = gui.reorder_paths(paths, 2, 1)
        self.assertEqual(clamped_end, paths)
        self.assertEqual(idx, 2)

    def test_default_converted_pdf_path(self) -> None:
        self.assertEqual(gui.default_converted_pdf_path(Path("/out")), Path("/out/converted.pdf"))

    def test_build_output_pdf_path_normalizes_and_sanitizes(self) -> None:
        folder = Path("/out")
        self.assertEqual(gui.build_output_pdf_path(folder, "study notes"), folder / "study notes.pdf")
        self.assertEqual(gui.build_output_pdf_path(folder, "report.pdf"), folder / "report.pdf")
        self.assertEqual(gui.build_output_pdf_path(folder, "REPORT.PDF"), folder / "REPORT.pdf")
        self.assertEqual(gui.build_output_pdf_path(folder, "   "), folder / "converted.pdf")
        self.assertEqual(gui.build_output_pdf_path(folder, "ch1: notes?"), folder / "ch1 - notes.pdf")


if __name__ == "__main__":
    unittest.main()

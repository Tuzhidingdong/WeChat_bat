import tempfile
import unittest
from pathlib import Path

from scripts.browser_control import (
    BrowserStageError, CircuitBreaker, normalize_text, validate_article_html, validate_editor_url, verify_account_identity, editor_has_unsaved_content, assert_editor_empty, assert_text_readback, assert_exact_readback, present_save_markers, browser_draft_attempt_path, ensure_browser_draft_not_attempted, write_browser_draft_attempt
)


class BrowserControlTests(unittest.TestCase):
    def test_circuit_breaker_allows_two_retries_then_opens(self):
        breaker = CircuitBreaker(max_retries=2)
        calls = []
        def fail():
            calls.append(1)
            raise RuntimeError("selector timeout")
        with self.assertRaises(BrowserStageError) as caught:
            breaker.run("fill_title", "#title", fail)
        self.assertEqual(len(calls), 3)
        self.assertEqual(caught.exception.attempts, 3)
        self.assertEqual(caught.exception.stage, "fill_title")

    def test_non_retryable_action_is_attempted_once(self):
        breaker = CircuitBreaker(max_retries=2)
        calls = []
        def fail():
            calls.append(1)
            raise RuntimeError("upload timeout")
        with self.assertRaises(BrowserStageError):
            breaker.run("upload", "input[type=file]", fail, retryable=False)
        self.assertEqual(len(calls), 1)

    def test_editor_url_must_be_official_wechat_origin(self):
        self.assertEqual(validate_editor_url("https://mp.weixin.qq.com/cgi-bin/appmsg"), "https://mp.weixin.qq.com/cgi-bin/appmsg")
        with self.assertRaises(ValueError):
            validate_editor_url("https://example.org/editor")
        with self.assertRaises(ValueError):
            validate_editor_url("http://mp.weixin.qq.com/editor")
        with self.assertRaises(ValueError):
            validate_editor_url("https://mp.weixin.qq.com:8443/editor")

    def test_account_identity_must_match_local_account_config(self):
        verify_account_identity("My Research Account", "My Research Account")
        with self.assertRaises(RuntimeError):
            verify_account_identity("My Research Account", "Other Account")
        with self.assertRaises(ValueError):
            verify_account_identity("Replace with your account name", "My Research Account")

    def test_editor_dirty_guard_detects_title_body_and_dirty_marker(self):
        self.assertFalse(editor_has_unsaved_content({"form_title":{"value":""},"body":{"text":""}}))
        self.assertTrue(editor_has_unsaved_content({"form_title":{"value":"unsaved"},"body":{"text":""}}))
        self.assertTrue(editor_has_unsaved_content({"form_title":{"value":""},"body":{"text":"draft"}}))
        self.assertTrue(editor_has_unsaved_content({"dirty_visible":True}))

    def test_assert_editor_empty_blocks_unsaved_content(self):
        assert_editor_empty({"form_title":{"value":""},"body":{"text":""}})
        with self.assertRaises(RuntimeError):
            assert_editor_empty({"form_title":{"value":"changed"},"body":{"text":""}})

    def test_readback_gate_and_stale_save_marker_detection(self):
        assert_text_readback("A long paragraph", "A long paragraph", "body")
        with self.assertRaises(RuntimeError):
            assert_text_readback("expected content", "different content", "body")
        self.assertEqual(present_save_markers("old saved toast", ["saved", "done"]), ["saved"])
        self.assertEqual(present_save_markers("nothing yet", ["saved", "done"]), [])

    def test_exact_readback_rejects_extra_metadata_characters(self):
        assert_exact_readback("Research Lab", "Research Lab", "author")
        with self.assertRaises(RuntimeError):
            assert_exact_readback("Research Lab", "Research Lab X", "author")

    def test_browser_draft_ledger_blocks_duplicate_and_unknown_outcomes(self):
        with tempfile.TemporaryDirectory() as temp:
            from unittest.mock import patch
            base = browser_draft_attempt_path("account-a", "Title", "<p>Body</p>")
            path = Path(temp) / base.name
            ensure_browser_draft_not_attempted(path)
            write_browser_draft_attempt(path, "editing_started", "account-a", "Title", "<p>Body</p>")
            with self.assertRaises(RuntimeError):
                ensure_browser_draft_not_attempted(path)
            write_browser_draft_attempt(path, "editing_interrupted", "account-a", "Title", "<p>Body</p>")
            with self.assertRaises(RuntimeError):
                ensure_browser_draft_not_attempted(path)
            write_browser_draft_attempt(path, "submitting", "account-a", "Title", "<p>Body</p>")
            with self.assertRaises(RuntimeError):
                ensure_browser_draft_not_attempted(path)
            write_browser_draft_attempt(path, "outcome_unknown", "account-a", "Title", "<p>Body</p>")
            with self.assertRaises(RuntimeError):
                ensure_browser_draft_not_attempted(path)
            write_browser_draft_attempt(path, "draft_saved_ui_confirmed", "account-a", "Title", "<p>Body</p>")
            with self.assertRaises(RuntimeError):
                ensure_browser_draft_not_attempted(path)

    def test_browser_draft_ledger_key_includes_account_and_article_content(self):
        one = browser_draft_attempt_path("account-a", "Title", "<p>A</p>")
        self.assertNotEqual(one, browser_draft_attempt_path("account-b", "Title", "<p>A</p>"))
        self.assertNotEqual(one, browser_draft_attempt_path("account-a", "Title", "<p>B</p>"))

    def test_normalize_text_collapses_layout_whitespace(self):
        self.assertEqual(normalize_text("A\n  B\tC"), "A B C")

    def test_rejects_active_html_and_untrusted_remote_images(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                validate_article_html("<script>alert(1)</script>", Path(temp))
            with self.assertRaises(ValueError):
                validate_article_html('<img src="https://example.org/a.png">', Path(temp))

    def test_valid_local_image_is_returned_for_direct_upload(self):
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "plot.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
            html = '<p>Figure</p><img alt="plot" src="" data-local-path="plot.png">'
            self.assertEqual(validate_article_html(html, Path(temp)), [image.resolve()])

    def test_rejects_image_at_or_above_one_mib(self):
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "plot.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * (1024 * 1024))
            html = '<img alt="plot" src="" data-local-path="plot.png">'
            with self.assertRaises(ValueError):
                validate_article_html(html, Path(temp))


if __name__ == "__main__":
    unittest.main()

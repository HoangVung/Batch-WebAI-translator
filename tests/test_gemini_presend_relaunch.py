"""Exercise the worker entry point with no real browser, account, or output."""
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, call, patch

import gemini_web as gemini
import run_chatgpt_batch as worker


class GeminiPreSendRelaunchTests(unittest.TestCase):
    source = Path("94_094.jpg")
    scope = "https://gemini.google.com/u/2/app"

    def crash(self, page):
        page.url = self.scope
        with patch.object(gemini, "empty_chat", side_effect=gemini.Error(
            "Locator.count: Target crashed\nCall log:")), patch.object(gemini, "upload") as upload:
            with self.assertRaises(gemini.PreSendTabCrash) as raised:
                gemini.prepare_image(page, self.source)
            upload.assert_not_called()
        self.assertEqual(raised.exception.chat_url, self.scope)
        return raised.exception

    def test_renderer_crash_classified_only_at_new_chat(self):
        self.crash(Mock())
        page = Mock(url=self.scope)
        with patch.object(gemini, "new_chat"), patch.object(
            gemini, "upload", side_effect=gemini.Error("Locator.count: Target crashed")
        ), self.assertRaises(gemini.Error):
            gemini.prepare_image(page, self.source)

    def run_worker(self, results, fail_navigation=False):
        original, replacement = Mock(), Mock()
        first, second = Mock(), Mock()
        original.pages, replacement.pages = [first], [second]
        if fail_navigation:
            second.goto.side_effect = worker.PlaywrightError("Page.goto: Page crashed")
        browser = Mock(side_effect=[original, replacement])
        process = Mock(side_effect=results)
        trace = Mock()
        trace.attach_mock(original.close, "close_old")
        trace.attach_mock(browser, "launch")
        trace.attach_mock(process, "process")
        trace.attach_mock(second.goto, "goto")
        trace.attach_mock(replacement.close, "close_new")
        finish = Mock(return_value=0)
        playwright = Mock(return_value=nullcontext(Mock()))
        with patch.multiple(
            worker, SERVICE="gemini", RUN_MODE="main", START_FROM="", BATCH_SIZE=10,
            PROFILE_DIR="same-profile", ensure_dirs=Mock(), init_progress=Mock(),
            get_images=Mock(return_value=[self.source]),
            apply_start_from=Mock(return_value=[self.source]),
            check_previous_submit=Mock(), get_job_state=Mock(return_value={"pending": 1}),
            get_next_batch=Mock(return_value=[self.source]), ordered_accounts=Mock(return_value=[]),
            write_job_checkpoint=Mock(), emit_account_event=Mock(), finish_batch_result=finish,
            launch_persistent_context=browser, sync_playwright=playwright,
            login_if_needed=Mock(return_value=None), minimize_own_browser=Mock(),
            process_one=process, sleep=Mock(), check_stop_requested=Mock(),
        ):
            worker.main()
        return finish.call_args.args[0], trace.mock_calls, first, second

    def test_worker_reopens_same_profile_retries_same_image_once_and_succeeds(self):
        result, calls, first, second = self.run_worker([self.crash(Mock()), None])
        indices = {self.source: 1}
        self.assertEqual([c[0] for c in calls],
                         ["launch", "process", "close_old", "launch", "goto", "process", "close_new"])
        self.assertEqual(calls[0].args, calls[3].args)
        self.assertEqual(calls[3].args[1], "same-profile")
        self.assertEqual(calls[4], call.goto(self.scope, wait_until="domcontentloaded", timeout=30000))
        self.assertEqual(calls[1], call.process(first, indices, self.source))
        self.assertEqual(calls[5], call.process(second, indices, self.source))
        self.assertEqual(result["success_count"], 1)
        self.assertNotIn("gemini_paused", result)

    def test_second_crash_keeps_the_image_pending(self):
        result, calls, _, _ = self.run_worker([self.crash(Mock()), self.crash(Mock())])
        self.assertEqual([c[0] for c in calls].count("launch"), 2)
        self.assertTrue(result["gemini_paused"])
        self.assertEqual(result["waiting_image"], self.source.name)
        self.assertEqual(result["success_count"], 0)

    def test_refusal_verification_and_unconfirmed_send_do_not_restart(self):
        for error in (
            gemini.Paused("Dịch • Gemini từ chối yêu cầu"),
            gemini.Paused("Mở chat • Google yêu cầu xác minh"),
            gemini.QuotaExhausted("Tạo ảnh", "quota reached"),
            worker.PromptSendUncertainError("Chưa xác nhận đã gửi"),
            worker.PlaywrightError("Locator.count: Target crashed"),
        ):
            with self.subTest(error=error), patch.object(worker, "browser_offset_minutes", return_value=0):
                result, calls, _, _ = self.run_worker([error])
                self.assertEqual([c[0] for c in calls].count("launch"), 1)
                self.assertEqual([c[0] for c in calls].count("process"), 1)
                self.assertEqual(result["waiting_image"], self.source.name)

    def test_no_second_browser_if_old_profile_cannot_be_closed(self):
        context = Mock()
        context.close.side_effect = worker.PlaywrightError("close failed")
        with patch.object(worker, "launch_persistent_context") as launch:
            with self.assertRaisesRegex(gemini.Paused, "close failed"):
                worker.reopen_gemini_after_tab_crash(Mock(), context, "same-profile", self.scope)
        launch.assert_not_called()

    def test_stop_during_delay_prevents_relaunch(self):
        from worker_control import WorkerStopRequested

        context = Mock()
        with patch.object(worker, "sleep", side_effect=WorkerStopRequested), \
                patch.object(worker, "launch_persistent_context") as launch:
            with self.assertRaises(WorkerStopRequested):
                worker.reopen_gemini_after_tab_crash(Mock(), context, "same-profile", self.scope)
        context.close.assert_called_once_with()
        launch.assert_not_called()

    def test_failed_reopen_closes_replacement_and_does_not_replay(self):
        result, calls, _, _ = self.run_worker([self.crash(Mock())], fail_navigation=True)
        self.assertEqual([c[0] for c in calls].count("process"), 1)
        self.assertIn("close_new", [c[0] for c in calls])
        self.assertEqual(result["waiting_image"], self.source.name)
        self.assertTrue(result["gemini_paused"])

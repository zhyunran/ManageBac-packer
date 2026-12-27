"""Synthetic checks for schedule connection failures and session recovery."""

import io
import json
import sys
import unittest
import urllib.error
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import autologin, schedule


class ScheduleTransportTests(unittest.TestCase):
    def setUp(self):
        self.session = {"access_token": "fixture-access", "refresh_token": "fixture-refresh",
                        "reflection_id": "fixture-person"}
        self.addCleanup(self.restore_patches)
        self.patches = []

    def restore_patches(self):
        for active in reversed(self.patches):
            active.stop()

    def mock(self, module, name, **options):
        active = patch.object(module, name, **options)
        self.patches.append(active)
        return active.start()

    def test_network_refusal_keeps_login_state(self):
        # Windows WSAECONNREFUSED is wrapped in URLError by urllib.
        refused = OSError(10061, "private-exception-detail")
        self.mock(schedule, "read_session", return_value=self.session)
        self.mock(schedule.urllib.request, "urlopen", side_effect=urllib.error.URLError(refused))
        renew = self.mock(schedule, "ensure_token_status")

        with self.assertLogs(schedule.log, level="WARNING") as calls:
            result = schedule.fetch_schedule()
        self.assertFalse(result.ready)
        self.assertEqual(result.error_kind, "network")
        self.assertIn("连接被拒绝", result.error)
        self.assertNotIn("HTTP 0", result.error)
        self.assertNotIn("private-exception-detail", result.error + str(calls.output))
        renew.assert_not_called()

    def test_http_and_missing_session_failures_remain_distinct(self):
        read_session = self.mock(schedule, "read_session", return_value=self.session)
        request = self.mock(schedule.urllib.request, "urlopen")
        renew = self.mock(schedule, "ensure_token_status")
        for status, kind in ((401, "auth"), (403, "auth"), (429, "service"), (503, "service")):
            with self.subTest(status=status):
                request.side_effect = urllib.error.HTTPError(
                    "https://fixture.invalid/calendar", status, "fixture", {}, io.BytesIO(b"fixture")
                )
                result = schedule.fetch_schedule(renew=False)
                self.assertEqual(result.error_kind, kind)
                self.assertFalse(result.ready)
        renew.assert_not_called()

        request.reset_mock()
        read_session.return_value = {"error": "raw internal browser detail"}
        result = schedule.fetch_schedule(renew=False)
        self.assertEqual(result.error_kind, "auth")
        self.assertNotIn("raw internal", result.error)
        request.assert_not_called()

    def test_401_can_still_recover_once_for_direct_callers(self):
        self.mock(schedule, "read_session", return_value=self.session)
        self.mock(schedule, "load_token", return_value=self.session)
        save = self.mock(schedule, "save_token")
        refreshed = self.mock(schedule, "_oauth_post", return_value=(200, json.dumps({
            "accessToken": "fixture-new-access",
        })))
        day = date.today().isoformat()
        events = json.dumps([{"title": "合成课程", "start_time": day + " 09:00:00",
                              "end_time": day + " 09:40:00"}])
        get = self.mock(schedule, "api_get", side_effect=[(401, ""), (200, events)])
        self.mock(schedule, "fetch_periods", return_value=[])

        result = schedule.fetch_schedule()
        self.assertTrue(result.ready)
        self.assertEqual(result.error_kind, "")
        self.assertIn("合成课程", [lesson.subject for lesson in result.lessons])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[1].args[1], "fixture-new-access")
        self.assertEqual(refreshed.call_count, 1)
        save.assert_called_once()

    def test_oauth_transport_failure_does_not_try_more_logins(self):
        self.mock(schedule, "load_token", return_value=self.session)
        request = self.mock(schedule.urllib.request, "urlopen", side_effect=TimeoutError("fixture"))
        browser = self.mock(autologin, "_schedule_login_browser")
        credentials = self.mock(autologin, "_schedule_credentials")
        self.mock(autologin, "_record_result")

        ok, message, kind = autologin.renew_schedule_status(allow_popup=True, force=True)
        self.assertFalse(ok)
        self.assertEqual(kind, "network")
        self.assertIn("超时", message)
        request.assert_called_once()
        credentials.assert_not_called()
        browser.assert_not_called()
        self.assertNotIn("sch", autologin._running)

    def test_recovery_claim_includes_the_http_step(self):
        self.mock(autologin, "_record_result")
        browser = self.mock(autologin, "_schedule_login_browser")

        def recover():
            ok, message, kind = autologin.renew_schedule_status(force=True)
            self.assertFalse(ok)
            self.assertIn("正在恢复", message)
            self.assertEqual(kind, "auth")
            return True, "合成续期成功", ""

        renew = self.mock(schedule, "ensure_token_status", side_effect=recover)
        self.assertEqual(autologin.renew_schedule(force=True), (True, "合成续期成功"))
        self.assertNotIn("sch", autologin._running)
        renew.assert_called_once()
        browser.assert_not_called()


if __name__ == "__main__":
    unittest.main()

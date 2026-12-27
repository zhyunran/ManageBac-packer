"""Offline regressions for schedule recovery, coalescing and durable cache."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import autologin, config, pipeline, schedule
from app.models import Lesson, Schedule, Task


def timetable(updated: str) -> Schedule:
    return Schedule(ready=True, updated=updated, lessons=[Lesson(subject="Fixture lesson")])


EARLIER = "2026-11-26 12:00:00"
LATEST = "2026-11-27 12:00:00"


class ObservedLock:
    def __init__(self):
        self._lock = Lock()
        self.joined = Event()

    def acquire(self, blocking=True):
        acquired = self._lock.acquire(blocking=blocking)
        if not acquired:
            self.joined.set()
        return acquired

    def release(self):
        self._lock.release()


class ScheduleCacheTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(TemporaryDirectory(prefix="mbpk-schedule-")))
        self.grade_cache = self.root / "cache.json"
        self.schedule_cache = self.root / "schedule_cache.json"
        stack.enter_context(patch.object(config, "DATA_DIR", self.root))
        stack.enter_context(patch.object(config, "CACHE_FILE", self.grade_cache))
        stack.enter_context(patch.object(pipeline, "_state", {**pipeline._state, "schedule": Schedule().to_dict()}))
        stack.enter_context(patch.object(pipeline, "_schedule_last_forced", False))

    def write_grades(self, timetable: Schedule, *, backup=False):
        path = self.grade_cache.with_suffix(".json.bak") if backup else self.grade_cache
        path.write_text(json.dumps({"tasks": [Task(title="Fixture task").to_dict()],
                                    "schedule": timetable.to_dict()}), encoding="utf-8")

    def test_migration_and_network_failure_keep_last_success_after_restart(self):
        old = timetable(EARLIER).to_dict()
        self.write_grades(timetable(EARLIER))
        self.assertTrue(pipeline.load_from_cache())
        self.assertEqual(json.loads(self.schedule_cache.read_text()), old)
        failure = Schedule(error="暂时无法连接课表服务", error_kind="network")
        with (patch.object(schedule, "fetch_schedule", return_value=failure) as fetch,
              patch.object(autologin, "renew_schedule_status", create=True) as renew):
            view = pipeline.retry_schedule_sync()
        fetch.assert_called_once_with(renew=False)
        renew.assert_not_called()
        self.assertEqual(view, {**old, "stale": True, "error": failure.error, "error_kind": "network"})

        # A grade-cache copy written earlier must never replace the latest schedule display.
        self.assertTrue(pipeline.load_from_cache())
        self.assertEqual(pipeline._schedule_view(), view)
        self.grade_cache.unlink()
        with patch.object(pipeline, "_state", {**pipeline._state, "schedule": Schedule().to_dict()}):
            self.assertFalse(pipeline.load_from_cache())
            self.assertEqual(pipeline._schedule_view(), view)

    def test_legacy_backup_and_exhausted_caches(self):
        old_failure = Schedule(error="接口 HTTP 0")
        self.write_grades(old_failure)
        self.write_grades(old_failure, backup=True)
        self.assertTrue(pipeline.load_from_cache())
        view = pipeline._schedule_view()
        self.assertFalse(view["ready"])
        self.assertEqual(view["error_kind"], "network")
        self.assertNotIn("HTTP 0", view["error"])
        self.assertFalse(self.schedule_cache.exists())

        self.write_grades(timetable(EARLIER), backup=True)
        self.assertTrue(pipeline.load_from_cache())
        view = pipeline._schedule_view()
        self.assertTrue(view["ready"] and view["stale"])
        self.assertEqual(view["updated"], EARLIER)
        self.assertTrue(self.schedule_cache.is_file())

        grade_data = self.grade_cache.read_bytes()
        with patch.object(schedule, "fetch_schedule", return_value=timetable(LATEST)):
            recovered = pipeline.retry_schedule_sync()
        self.assertTrue(recovered["ready"] and not recovered["stale"])
        self.assertEqual(recovered["updated"], LATEST)
        self.assertEqual(self.grade_cache.read_bytes(), grade_data)

    def test_manual_retry_joins_successful_automatic_attempt(self):
        active = Event()
        finish = Event()
        lock = ObservedLock()

        def fetch(*, force=False):
            self.assertFalse(force)
            active.set()
            self.assertTrue(finish.wait(3))
            return timetable(LATEST)

        with (patch.object(pipeline, "_schedule_lock", lock),
              patch.object(pipeline, "_fetch_schedule", side_effect=fetch) as mocked,
              ThreadPoolExecutor(max_workers=2) as pool):
            automatic = pool.submit(pipeline._refresh_schedule)
            try:
                self.assertTrue(active.wait(3))
                manual = pool.submit(pipeline.retry_schedule_sync)
                self.assertTrue(lock.joined.wait(3))
            finally:
                finish.set()
            self.assertEqual(automatic.result(timeout=3), manual.result(timeout=3))
            mocked.assert_called_once_with(force=False)

    def test_auth_only_renewal_returns_actual_second_read(self):
        auth = Schedule(error="需要更新课表登录态", error_kind="auth")
        second = Schedule(error="课表服务暂时不可用", error_kind="service")
        with (patch.object(schedule, "fetch_schedule", side_effect=[auth, second]) as fetch,
              patch.object(autologin, "renew_schedule_status", return_value=(True, "已登录", ""), create=True) as renew):
            actual = pipeline.retry_schedule_sync()
        self.assertEqual(fetch.call_count, 2)
        renew.assert_called_once_with(force=True)
        self.assertFalse(actual["ready"])
        self.assertEqual(actual["error_kind"], "service")


if __name__ == "__main__":
    unittest.main()

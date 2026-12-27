"""Verify effective manual completion when ManageBac reports an official status."""

import copy
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import manual_done, pipeline
from app.models import Course, Task


class ManualCompletionTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.mark_file = Path(tmp) / "manual_done.json"
        self.enterContext(patch.object(manual_done, "FILE", self.mark_file))
        self.enterContext(patch.object(manual_done, "_cache", None))
        self.enterContext(patch.object(manual_done.config, "ensure_dirs"))
        self.enterContext(patch.object(pipeline, "_state", copy.deepcopy(pipeline._state)))
        self.enterContext(patch.object(pipeline, "_restore_schedule"))

    def test_official_completion_takes_precedence(self):
        graded = Task(url="https://example.test/core_tasks/1", graded=True,
                      score="F 0 / 100 pts", manual=True, completed=True)
        submitted = Task(url="https://example.test/core_tasks/2", submitted=True)
        pending = Task(url="https://example.test/core_tasks/3")
        for task in (graded, submitted, pending):
            self.assertTrue(manual_done.mark(task.url))
        original = self.mark_file.read_bytes()

        self.assertEqual(1, manual_done.apply([graded, submitted, pending]))
        self.assertEqual(
            [(True, False), (True, False), (True, True)],
            [(task.completed, task.manual) for task in (graded, submitted, pending)],
        )
        self.assertEqual(original, self.mark_file.read_bytes())
        withdrawn = Task(url=graded.url, grade_unpublished=True)
        self.assertEqual(1, manual_done.apply([withdrawn]))
        self.assertTrue(withdrawn.manual and withdrawn.completed)
        self.assertTrue(manual_done.unmark(pending.url))
        self.assertEqual(0, manual_done.apply([pending]))
        self.assertFalse(pending.completed or pending.manual)

    def test_startup_and_targeted_refresh_update_both_views(self):
        graded = Task(url="https://example.test/core_tasks/1", title="Graded", course="English",
                      graded=True, score="A 90 / 100 pts", manual=True, completed=True)
        pending = Task(url="https://example.test/core_tasks/2", title="Pending", course="English")
        for task in (graded, pending):
            manual_done.mark(task.url, task.title, task.course)
        original_marks = json.loads(self.mark_file.read_text(encoding="utf-8"))
        cache = {"tasks": [graded.to_dict(), pending.to_dict()],
                 "courses": [Course(name="English", tasks=[graded, pending]).to_dict()]}

        with patch.object(pipeline.store, "load_cache", return_value=cache):
            self.assertTrue(pipeline.load_from_cache())
        before = pipeline.snapshot()
        for tasks in (before["tasks"], before["courses"][0]["tasks"]):
            self.assertEqual([(True, False), (True, True)],
                             [(t["completed"], t["manual"]) for t in tasks])

        def official_refresh(courses, **kwargs):
            courses[0].tasks[1].graded = True
            courses[0].tasks[1].score = "A 100 / 100 pts"

        with (patch.object(pipeline, "_fetch_courses_parallel", side_effect=official_refresh),
              patch.object(pipeline.store, "save_cache") as save):
            self.assertTrue(pipeline.refresh_courses_only(["English"])["ok"])
        for data in (pipeline.snapshot(), save.call_args.args[0]):
            for tasks in (data["tasks"], data["courses"][0]["tasks"]):
                self.assertTrue(all(t["completed"] and not t["manual"] for t in tasks))
        self.assertEqual(original_marks, json.loads(self.mark_file.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()

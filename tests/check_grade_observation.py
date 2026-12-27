"""Offline regressions for the grade observation panel and withdrawal refresh."""

from contextlib import ExitStack, closing
from pathlib import Path
from sqlite3 import connect
from tempfile import TemporaryDirectory
import copy
import sys
from unittest.mock import Mock, patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_teams_and_schedule import mock_app
from app import cleanup, ec_watch, pipeline, prefetch, store, today_new
from app.models import Course, Lesson, Schedule, Task
from app.scraper import Scraper


def task(title, *, grade=True, course="Math", submitted=False, unpublished=False):
    return Task(title=title, course=course, due_date="2026-10-30", submitted=submitted,
                score="A 90 / 100 pts" if grade else "Not Assessed Yet",
                graded=grade, completed=grade or submitted, grade_unpublished=unpublished)


def check_browser(page):
    previous = task("Known score")
    historical = task("Historical score first observed today", submitted=True)
    with patch.object(today_new, "today_str", return_value="2026-11-23"):
        today_new.update({"tasks": [previous.to_dict()]})
    today_new.update({"tasks": [previous.to_dict(), historical.to_dict()]})
    ledger = today_new.current()
    assert [item["title"] for item in ledger["grades"]] == [historical.title], ledger
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    payload = {"status": "ok", "tasks": [previous.to_dict(), historical.to_dict()],
               "courses": [Course(name="Math").to_dict()], "today_new": ledger, "schedule": {}}
    assert page.evaluate("data => window.__mbTest.setData(data)", payload) is None
    panel = page.locator('[data-anchor="sec-todaynew"]')
    expect(panel).to_contain_text("今日发现")
    expect(panel).to_contain_text("发现的成绩")
    expect(panel).to_contain_text(historical.title)
    expect(panel).not_to_contain_text("新成绩")
    expect(panel.locator(".card .st")).to_have_text("已评分")
    expect(panel.locator(".card .st")).to_have_attribute("title", "已提交，已评分")


def check_refresh_withdrawal():
    keep = task("Known score")
    missing = {**task("School withdrew this score").to_dict(), "id": "withdrawn"}
    explicit = task("School shows ungraded")
    whole_course = {**task("A course withdrawn", course="Art").to_dict(), "tid": "art"}
    today_new.update({"tasks": [keep.to_dict(), missing, explicit.to_dict(), whole_course]})
    assert today_new.current()["n_grades"] == 4

    session = Mock()
    session.check_login.return_value = True
    source = Mock()
    source.fetch_courses.return_value = [Course(name="Math", task_list_complete=True,
                                               tasks=[keep, task(explicit.title, grade=False, unpublished=True)])]
    source.official_gpa = None
    saved_schedule = Schedule(ready=True, updated="2026-11-23 19:00:00",
                              lessons=[Lesson(subject="Fixture schedule")]).to_dict()
    cached_course = Course(name="Math", tasks=[keep, task(missing["title"]), explicit])
    save_grades = Mock()
    record_daily = Mock()

    with ExitStack() as stack:
        controls = (
            (pipeline, "_state", {**copy.deepcopy(pipeline._state), "schedule": saved_schedule}),
            (pipeline, "FETCH_MODE", "browser"),
            (pipeline, "_make_session", Mock(return_value=session)),
            (pipeline, "Scraper", Mock(return_value=source)),
            (pipeline, "_fetch_schedule", Mock(return_value=Schedule(error="暂时无法连接课表服务",
                                                                       error_kind="network"))),
            (pipeline, "detect_attachments", Mock(return_value=0)),
            (pipeline.httpclient, "cooldown_remaining", Mock(return_value=0)),
            (pipeline.manual_done, "apply", Mock(return_value=0)),
            (pipeline.store, "load_cache", Mock(return_value={"courses": [cached_course.to_dict()]})),
            (pipeline.store, "save_cache", save_grades),
            (pipeline.store, "record_snapshot", Mock()),
            (pipeline.store, "record_daily_gpa", record_daily),
            (pipeline.store, "record_grades", Mock(return_value=1)),
            (pipeline.store, "LAST_RECALLED", [("Math", missing["title"]), ("Art", "*")]),
            (pipeline.digest, "ensure_today", Mock(side_effect=OSError("synthetic digest failure"))),
            (pipeline.digest, "save_snapshot", Mock()),
            (cleanup, "maybe_daily", Mock()),
            (prefetch, "start_async", Mock(return_value=False)),
            (ec_watch, "scan_recent", Mock(return_value={})),
        )
        for owner, name, value in controls:
            stack.enter_context(patch.object(owner, name, value))
        incomplete = Course(name="Math", tasks=[keep, task(explicit.title, grade=False)])
        complete = source.fetch_courses.return_value
        source.fetch_courses.return_value = [incomplete]
        with patch.object(pipeline.store, "LAST_RECALLED", []):
            pipeline._run_refresh_locked()
            partial = pipeline.snapshot()
            assert partial["status"] == "partial"
            assert partial["coverage"]["courses_partial"] == ["Math"]
            assert "Math" in partial["message"] and "任务列表" in partial["message"]
            saved_partial = save_grades.call_args.args[0]
            assert saved_partial["courses_partial"] == ["Math"]
            with patch.object(pipeline.store, "load_cache", return_value=saved_partial):
                assert pipeline.load_from_cache()
                assert pipeline.snapshot()["coverage"]["courses_partial"] == ["Math"]
                assert "Math" in pipeline.snapshot()["message"]
            assert len(partial["tasks"]) == 3 and all(t["graded"] for t in partial["tasks"])
            assert partial["coverage"]["tasks"] == 2
            assert partial["today_new"]["n_grades"] == 4
            record_daily.assert_not_called()
            assert pipeline.store.record_grades.call_args.kwargs["complete_courses"] == set()
        source.fetch_courses.return_value = complete
        pipeline._run_refresh_locked()
        result = pipeline.snapshot()
        # A valid gradebook can precede the first assignment in a semester.
        with (patch.object(pipeline.store, "load_cache", return_value={}),
              patch.object(pipeline.store, "LAST_RECALLED", []),
              patch.object(pipeline.httpclient, "set_cooldown") as cool,
              patch.object(pipeline, "_restore_schedule"),
              patch.object(today_new, "update")):
            source.fetch_courses.return_value = [Course(name="Art", overall_level="A")]
            pipeline._run_refresh_locked()
            book = pipeline.snapshot()
            assert book["status"] == "empty" and not book["tasks"]
            assert book["summary"]["levels"] == ["A"] and book["summary"]["gpa_estimated"] == 4
            record_daily.assert_called_with(percent=None, value=4.0)
            cool.assert_not_called()
            source.fetch_courses.return_value = [Course(name="Art")]
            pipeline._run_refresh_locked()
            assert pipeline.snapshot()["status"] == "unread"
            cool.assert_called_once()
    assert result["status"] == "ok", result["status"]
    assert not result["coverage"]["courses_partial"] and "Math" not in result["message"]
    assert not result["coverage"]["schedule_ready"]
    persisted = save_grades.call_args.args[0]["schedule"]
    assert persisted == result["schedule"]
    assert persisted["ready"] and persisted["stale"] and persisted["error_kind"] == "network"
    assert persisted["updated"] == saved_schedule["updated"] and persisted["lessons"] == saved_schedule["lessons"]
    assert [item["title"] for item in result["today_new"]["grades"]] == [
        "Historical score first observed today"
    ], result["today_new"]

    today_new.update({"tasks": [keep.to_dict(), missing, explicit.to_dict(), whole_course]})
    assert today_new.current()["n_grades"] == 4  # republished identical grades are observable again


def check_partial_read_and_recovery(path):
    def card(tid, title, score):
        return (f'<div><div class="fusion-card-item short-assignment">'
                f'<a href="/student/classes/1/core_tasks/{tid}">{title}</a></div>'
                f'<div class="assessment-cell">{score}</div></div>')

    old = [card(1, "Temporary blank", "A 90 / 100 pts"),
           card(2, "Temporary missing", "A 100 / 100 pts"),
           card(3, "Confirmed withdrawal", "A 100 / 100 pts")]
    course = Course(name="Math", class_id="1", url="https://example.test/student/classes/1")
    scraper = Scraper(Mock())

    def read(home, core):
        candidate = Course(name=course.name, class_id=course.class_id, url=course.url)
        scraper.goto = Mock(side_effect=[home, core, ""])
        return scraper.fetch_course_detail(candidate)

    def update(data):
        return today_new.update({
            "tasks": [t.to_dict() for t in data.tasks],
            "complete_courses": [data.name] if data.task_list_complete else [],
        })

    before = read("", "".join(old))
    assert before.task_list_complete
    fallback = read(card(1, "Temporary blank", "Not Assessed Yet"), TimeoutError("fixture"))
    assert not fallback.task_list_complete and not fallback.tasks[0].grade_unpublished

    with patch.object(today_new, "TODAY_FILE", path):
        update(before)
        observed = copy.deepcopy(fallback)
        assert pipeline._retain_cached_tasks(fallback, before.tasks)
        assert len(fallback.tasks) == 3 and all(t.graded for t in fallback.tasks)
        update(observed)
        assert update(before)["grades"] == {}

        # Even a valid task list can temporarily have a blank assessment cell.
        complete = read(old[2], card(1, "Temporary blank", "N/A") + old[1]
                        + card(3, "Confirmed withdrawal", "Not Assessed Yet"))
        assert complete.task_list_complete and complete.tasks[0].grade_unpublished
        assert not next(t for t in complete.tasks if t.title == "Temporary blank").grade_unpublished
        update(complete)

        # A confirmed withdrawal can be republished at the same value.
        assert [t["title"] for t in update(before)["grades"].values()] == ["Confirmed withdrawal"]
        changed = read("", card(1, "Temporary blank", "B 85 / 100 pts") + "".join(old[1:]))
        assert [t["title"] for t in update(changed)["grades"].values()] == [
            "Confirmed withdrawal", "Temporary blank"
        ]

    with patch.object(pipeline.config, "DB_FILE", path.with_suffix(".db")):
        def recalled_count():
            with closing(connect(pipeline.config.DB_FILE)) as db:
                return db.execute("SELECT COUNT(*) FROM grades WHERE recalled=1").fetchone()[0]

        assert store.record_grades([before], complete_courses=["Math"]) == 3
        assert store.record_grades([observed]) == 0
        assert recalled_count() == 0 and not store.LAST_RECALLED
        store.record_grades([complete], complete_courses=["Math"])
        assert recalled_count() == 1
        assert store.LAST_RECALLED == [("Math", "Confirmed withdrawal")]
        store.record_grades([before], complete_courses=["Math"])
        assert recalled_count() == 0 and not store.LAST_RECALLED


if __name__ == "__main__":
    with TemporaryDirectory(prefix="mbpk-grades-") as tmp, sync_playwright() as pw:
        with (
            patch.object(today_new, "TODAY_FILE", Path(tmp) / "today_new.json"),
            patch.object(today_new, "today_str", return_value="2026-11-24"),
            patch.object(pipeline.config, "DATA_DIR", Path(tmp)),
            patch.object(pipeline.config, "ensure_dirs"),
            patch.object(pipeline.config, "DATA_DIR", Path(tmp)),
        ):
            browser = pw.chromium.launch(headless=True, executable_path=sys.argv[1])
            try:
                check_browser(browser.new_page(viewport={"width": 1200, "height": 800}))
                check_refresh_withdrawal()
                check_partial_read_and_recovery(Path(tmp) / "partial.json")
            finally:
                browser.close()
    print("[OK] 历史首次发现、卡片评分、部分读取、撤回、恢复和改分")

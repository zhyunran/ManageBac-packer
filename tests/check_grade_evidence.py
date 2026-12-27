"""Offline tests for authoritative grade labels, missing data and stale detail caches."""
import copy
import json
import sys
from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from playwright.sync_api import expect, sync_playwright

from check_teams_and_schedule import mock_app
from app import config, digest, pipeline, store, taskdetail, today_new
from app.models import Course
from app.scraper import Scraper


def row(task_id, mark, *, inside=True, name="Exercise"):
    score = f'<div class="assessment-cell"><div>{mark}</div></div>' if mark is not None else ""
    return (
        f'<div class="fusion-card-item short-assignment"><div class="h4 title">'
        f'<a href="/student/classes/42/core_tasks/{task_id}">{name}</a></div>'
        f'{score if inside else ""}</div>{"" if inside else score}'
    )


def label(text):
    return f'<span class="label label-not-applicable">{text}</span>'


def read(home, core, name="Studio"):
    course = Course(name=name, url=config.BASE_URL + "/student/classes/42", class_id="42")
    parser = Scraper(Mock())
    parser.goto = Mock(side_effect=[home, core, ""])
    parser.fetch_course_detail(course)
    course.overall_level = "A"
    return course


def check_sites():
    for index, language in enumerate(("N/A", "不适用", "Non applicable", "No aplica")):
        host = f"https://campus-{index}.example.test"
        with patch.object(config, "BASE_URL", host):
            name = f"Course {index}"
            old = row(101, "B 17 / 20 pts")
            prior = read("", old, name)
            updated = read(old, row(101, label(language), inside=index % 2 == 0), name)
            assert updated.task_list_complete and not pipeline._retain_cached_tasks(updated, prior.tasks)
            item = updated.tasks[0]
            assert item.url.startswith(host) and item.grade_unpublished
            assert not item.graded and not item.completed and item.score == "N/A"
            assert not item.level and item.percent is item.score_num is item.score_max is None
            detail = taskdetail.parse_detail(row(101, label(language)), item.url)
            assert detail["grade"] == {"text": "N/A", "unpublished": True}
            assert not today_new._is_graded(item.to_dict())
            assert updated.overall_level == "A"

            for weak in (None, "", "N/A", "-", label(""), label("—"), "Not Submitted"):
                missing = read("", row(101, weak), name)
                assert not missing.tasks[0].grade_unpublished
                assert pipeline._retain_cached_tasks(missing, prior.tasks)
                assert missing.tasks[0].graded and missing.tasks[0].score == "B 17 / 20 pts"
            failed = read(row(101, label(language)), TimeoutError("network"), name)
            assert not failed.task_list_complete and not failed.tasks[0].grade_unpublished
            assert pipeline._retain_cached_tasks(failed, prior.tasks)
            assert failed.tasks[0].score == "B 17 / 20 pts"

    # Same title, different identities. A blank row must not borrow the next row's status.
    prior = read("", row(101, "A 8 / 8 pts") + row(102, "C 6 / 8 pts"))
    changed = read("", row(101, None) + row(102, label("N/A")))
    assert not changed.tasks[0].grade_unpublished and changed.tasks[1].grade_unpublished
    assert pipeline._retain_cached_tasks(changed, prior.tasks)
    assert [item.score for item in changed.tasks] == ["A 8 / 8 pts", "N/A"]
    for score in ("A", "B 17 / 20 pts", "0 / 20", "95%"):
        published = read("", row(101, label(score)))
        assert published.tasks[0].graded and not published.tasks[0].grade_unpublished
    print("PASS independent sites, localized labels, empty cells, timeout, duplicate titles, numeric grades")


def check_history(root):
    def course(mark):
        return read("", row(101, mark) + row(102, "D 6 / 10 pts", name="Other"))

    before, inactive, returned = course("B 17 / 20 pts"), course(label("N/A")), course("A 19 / 20 pts")

    def observe(cr):
        return today_new.update({"tasks": [t.to_dict() for t in cr.tasks], "complete_courses": {cr.name}})

    def snapshot(cr):
        return digest._make_snapshot({"tasks": [t.to_dict() for t in cr.tasks]})

    def row_state():
        with closing(connect(config.DB_FILE)) as db:
            return db.execute("SELECT recalled, percent, gpa FROM grades WHERE name='Exercise'").fetchone()

    with (patch.object(config, "DATA_DIR", root), patch.object(config, "DB_FILE", root / "history.db"),
          patch.object(config, "ensure_dirs"), patch.object(today_new, "TODAY_FILE", root / "today.json")):
        observe(before)
        assert store.record_grades([before], complete_courses=[before.name]) == 2
        assert row_state()[:2] == (0, 85.0)
        for _ in range(2):
            assert not observe(inactive)["grades"]
            assert store.record_grades([inactive], complete_courses=[inactive.name]) == 1
            assert row_state() == (1, None, None)
        with closing(connect(config.DB_FILE)) as db:
            assert db.execute("SELECT count(*) FROM grade_history WHERE name='Exercise'").fetchone()[0] == 1
        assert not digest._diff(snapshot(course("")), snapshot(inactive))["new_grades"]
        assert [g["title"] for g in digest._diff(snapshot(inactive), snapshot(returned))["new_grades"]] == ["Exercise"]
        assert [t["title"] for t in observe(returned)["grades"].values()] == ["Exercise"]
        assert store.record_grades([returned], complete_courses=[returned.name]) == 2
        assert row_state()[:2] == (0, 95.0)
        assert not pipeline._retain_cached_tasks(returned, inactive.tasks)
    print("PASS repeated refresh, daily discoveries, digest, historical change and republication")
    return before, inactive, returned


def check_same_title(root):
    def items(first, second):
        course = read("", row(101, first) + row(102, second))
        return [t.to_dict() for t in course.tasks]

    def update(tasks, previous=None):
        return today_new.update({"tasks": tasks, "previous_tasks": previous, "complete_courses": {"Studio"}})

    ledger = root / "same-title.json"
    with (patch.object(config, "ensure_dirs"), patch.object(today_new, "TODAY_FILE", ledger)):
        old = items("A 7 / 7 pts", "B 6 / 7 pts")
        old_key = "t:Studio|Exercise"
        renamed = {**old[1], "title": "Earlier title", "score": "", "graded": False}
        for reverse in (False, True):
            rows = [("t:Studio|Earlier title", renamed), (old_key, old[1])]
            if reverse:
                rows.reverse()
            ledger.write_text(json.dumps({"date": today_new.today_str(), "base": dict(rows),
                                          "grades": {}, "tasks": {}}), encoding="utf-8")
            same = update(old, previous=old)
            assert set(same["base"]) == {"tid:101", "tid:102"}
            assert not same["grades"] and not same["tasks"]
        ledger.write_text(json.dumps({"date": today_new.today_str(), "base": {old_key: old[1]},
                                     "grades": {old_key: old[1]}, "tasks": {}}), encoding="utf-8")
        migrated = update(old, previous=old)
        assert set(migrated["base"]) == {"tid:101", "tid:102"}
        assert list(migrated["grades"]) == ["tid:102"] and not migrated["tasks"]
        changed = update(items("A 8 / 8 pts", "B 6 / 7 pts"))
        assert set(changed["grades"]) == {"tid:101", "tid:102"}
        withdrawn = items(label("N/A"), "B 6 / 7 pts")
        assert today_new.drop_recalled([("Studio", "Exercise")], active_urls=[old[1]["url"]]) == 1
        assert list(update(withdrawn)["grades"]) == ["tid:102"]
        assert set(update(old)["grades"]) == {"tid:101", "tid:102"}
    print("PASS existing ledger upgrade, same-title IDs and independent grade withdrawal")


def check_ui(browser, before, inactive, returned):
    page = browser.new_page(viewport={"width": 390, "height": 710})
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script("localStorage.setItem('mb.tour.done','1')")
    mock_app(page)

    def update(cr, partial=False):
        course = cr.to_dict()
        payload = {"status": "partial" if partial else "ok", "tasks": course["tasks"],
                   "courses": [course], "summary": {}, "schedule": {},
                   "coverage": {"courses_partial": [cr.name] if partial else []},
                   "message": pipeline._partial_message([cr.name], [cr]) if partial else "已更新"}
        page.evaluate("data => { window.__mbTest.setData(data); }", payload)
        assert page.evaluate("GradeView.overview(DATA).badge") == 1

    update(before, partial=True)
    expect(page.locator("#msg .tx")).to_contain_text("Studio")
    expect(page.locator("#msg .tx")).to_contain_text("成绩暂未确认")
    expect(page.locator("#msgRetry")).to_be_visible()
    update(inactive)
    expect(page.locator("#msg .tx")).not_to_contain_text("Studio")
    expect(page.locator("#msgRetry")).to_be_hidden()
    key = inactive.tasks[0].url
    card = page.locator(f'.card[data-url="{key}"]').first
    expect(card).to_contain_text("成绩 N/A")
    expect(card).not_to_contain_text("已评分")
    expect(card).not_to_contain_text("17 / 20")
    expect(page.locator(f'tr[data-url="{key}"] .sc').first).to_have_text("N/A")
    assert page.evaluate("GradeView.taskGrades(DATA.tasks).rated") == 1
    cached = {"ok": True, "cached": True, "description": "Instructions",
              "grade": {"level": "B", "text": "B 17 / 20 pts", "score": 17, "max": 20, "percent": 85}}
    result = page.evaluate("([d,url]) => dpPreferListGrade(d,url)", [cached, key])
    assert result["grade"] == {"text": "N/A"} and result["description"] == "Instructions"
    assert "17 / 20" not in page.evaluate("([d,url]) => dpRender(url,d)", [result, key])
    update(returned)
    empty = {"ok": True, "cached": True, "grade": {"unpublished": True, "text": "N/A"}}
    result = page.evaluate("([d,url]) => dpPreferListGrade(d,url)", [empty, key])
    assert result["grade"]["score"] == 19 and result["grade"]["max"] == 20
    assert not result["grade"]["unpublished"] and result["grade"]["percent"] == 95
    fresh = copy.deepcopy(empty)
    fresh["cached"] = False
    assert page.evaluate("([d,url]) => dpPreferListGrade(d,url)", [fresh, key]) == fresh
    assert not errors, errors
    page.close()
    print("PASS course count, task grades, partial warning and recovery, list/detail cache precedence")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="grade-evidence-") as directory:
        check_sites()
        check_same_title(Path(directory))
        records = check_history(Path(directory))
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=sys.argv[1], headless=True,
                                         args=["--disable-background-networking", "--disable-sync"])
            check_ui(browser, *records)
            browser.close()

"""Offline acceptance of course grades, the first-run chooser and desktop settings.

Run with the path to an installed Chromium browser. All school data is synthetic.
"""
import json
import logging
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from check_teams_and_schedule import mock_app
from app import cleanup, config, crashlog, digest, ec_watch, pipeline, store
from app.models import CategoryAverage, Course, Task
from app.scraper import Scraper, summarize_courses


NOTICE = "我们学校不给4.0制GPA，仅供参考观看"


def course(i, mark):
    course = Course(name=f"Subject {i}", class_id=str(i))
    soup = BeautifulSoup(f"""
        <section><h3>Task Category Averages</h3>
          <div class="list-item"><div class="cell">Overall</div>
          <div class="cell">{mark}</div></div>
        </section>
    """, "html.parser")
    assert Scraper(Mock())._apply_gradebook(soup, course)
    return course


def fixture(marks, *, with_tasks=False):
    courses = [course(i, mark) for i, mark in enumerate(marks, 1)]
    if with_tasks:
        for i, raw in enumerate(("A 95 / 100 pts", "B", "A", "A", "100%", "A-")):
            t = Task(title=f"Exercise {i}", course=courses[0].name, url=f"/{i}")
            Scraper._apply_grade(t, raw)
            if i == 2:
                t.graded = False
            if i == 3:
                t.grade_unpublished = True
            t.completed = t.graded
            courses[0].tasks.append(t)
    return {
        "status": "ok", "schedule": {},
        "courses": [c.to_dict() for c in courses],
        "tasks": [t.to_dict() for c in courses for t in c.tasks],
        "summary": summarize_courses(courses),
    }


def check_pipeline(data):
    s = data["summary"]
    assert s["levels"] == ["A", "A", "B"]
    assert s["mean_percent"] == 92.67 and s["graded_count"] == 3
    assert s["gpa_estimated"] == 3.75 and s["gpa_estimated_count"] == 4
    assert s["gpa_by_course"] == [4, 4, 4, 3, None]
    abc = fixture(["a", "B", "C", "D", "-"])["summary"]
    assert abc["gpa_by_course"] == [4, 3, 2, 1, None] and abc["gpa_estimated"] == 2.5
    assert abc["mean_percent"] is None
    assert fixture(["A 92%", "B (82%)", "0%"])["summary"]["gpa_by_course"] == [3.7, 2.7, 0]
    assert fixture(["-", "Not Assessed Yet"])["summary"]["gpa_estimated"] is None
    assert fixture(["A-", "A+", "A*"])["summary"]["levels"] == ["A-", "A+"]
    with patch.object(digest, "_read_json", return_value=None):
        report = digest.build({**data, "status": "partial"})
        assert report["gpa"] == {"gpa": 3.75, "percent": 92.67, "count": 4}
        assert report["course_levels"] == ["A", "A", "B", "", ""] and report["partial"]
        assert digest.build(fixture(["A"]))["gpa"]["percent"] is None

    old = {**data, "summary": {"gpa_estimated": 0.25}, "partial": True}
    with (patch.object(pipeline, "_state", dict(pipeline._state)),
          patch.object(pipeline, "_today_new_safe", return_value={}),
          patch.object(pipeline, "_restore_schedule"),
          patch.object(pipeline.manual_done, "apply"),
          patch.object(store, "load_cache", return_value=old),
          patch.object(store, "save_cache") as saved,
          patch.object(pipeline.httpclient, "cooldown_remaining", return_value=0)):
        assert pipeline.load_from_cache()
        assert pipeline.snapshot()["summary"] == s and pipeline.snapshot()["status"] == "partial"
        assert isinstance(pipeline._state["courses"][0].categories[0], CategoryAverage)

        def fetch(probe):
            probe.categories = [CategoryAverage(name="Overall", level="B", graded=True)]
            Scraper._merge_overall(probe)
            current = pipeline.snapshot()
            assert current["courses"][0]["overall_level"] == "A"
            assert current["summary"] == s

        with (patch.object(pipeline.httpclient, "HttpSession") as session,
              patch.object(pipeline, "Scraper") as reader):
            session.return_value.rate_limited = False
            reader.return_value.fetch_course_detail.side_effect = fetch
            assert pipeline.refresh_courses_only(["Subject 1"])["ok"]
            result = pipeline.snapshot()
            assert result["summary"]["gpa_estimated"] == 3.5
            assert result["courses"][0]["overall_percent"] is None
            assert result["courses"][0]["overall_level"] == "B"
            assert saved.call_args.args[0]["summary"] == result["summary"]
            assert saved.call_args.args[0]["partial"]

            def withdraw(probe):
                probe.categories = [CategoryAverage(name="Overall")]
                Scraper._merge_overall(probe)

            reader.return_value.fetch_course_detail.side_effect = withdraw
            assert pipeline.refresh_courses_only(["Subject 1"])["ok"]
            assert pipeline.snapshot()["summary"]["gpa_by_course"][0] is None
            assert pipeline.snapshot()["courses"][0]["overall_level"] == ""

        def concurrent(courses, **_kwargs):
            courses[0].overall_level = "A"
            current = list(pipeline._state["courses"])
            current[0] = course(1, "D")
            pipeline._set(courses=current, message="Newer refresh")

        with patch.object(pipeline, "_fetch_courses_parallel", side_effect=concurrent):
            pipeline.refresh_courses_only(["Subject 1"])
            assert pipeline.snapshot()["summary"]["gpa_by_course"][0] == 1
            assert pipeline.snapshot()["message"] == "Newer refresh"
    return report


def check_browser(browser, api, data, report, pref):
    errors = []
    page = browser.new_page(viewport={"width": 470, "height": 755})
    page.set_default_timeout(5000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda m: errors.append(m.text) if "数据解析失败" in m.text else None)

    def status():
        st = api.setup_status()
        return {k: st[k] for k in ("grade_mode", "need_setup")}

    page.expose_function("readChoice", status)
    page.expose_function("saveChoice", api.save_grade_mode)
    page.add_init_script("""
        localStorage.setItem('mb.tour.done', '1');
        localStorage.setItem('mb.tab', '0');
        window.payload = """ + json.dumps(data) + """;
        window.pywebview = {api: {
            get_data: async () => window.payload,
            setup_status: async () => window.readChoice(),
            save_grade_mode: async choice => window.saveChoice(choice),
            history_series: () => new Promise(resolve => { window.finishHistory = resolve; })
        }};
    """)

    def press(selector):
        el = page.locator(selector)
        expect(el).to_be_visible()
        el.evaluate("el => el.click()")

    def update(d):
        page.evaluate("d => {window.payload = d; window.updateData(d)}", d)

    def text_at(selector):
        return page.locator(selector).inner_text().strip()

    def fits(selector):
        boxes = page.locator(selector)
        assert boxes.count()
        overflow = boxes.evaluate_all("""els => els.flatMap(el => {
            const b = el.getBoundingClientRect();
            return b.left >= -1 && b.right <= innerWidth + 1 &&
                el.scrollWidth <= el.clientWidth + 1 ? [] :
                [[el.className, b.left, b.right, el.clientWidth, el.scrollWidth]];
        })""")
        assert not overflow, (page.viewport_size, overflow)

    # A new user sees the two options first, then the normal account form.
    with patch.object(config, "has_credentials", return_value=False):
        mock_app(page)
        dialog = page.locator("#gradeModeDialog")
        expect(dialog).to_be_visible()
        expect(page.locator("#setup")).not_to_have_class("open")
        assert text_at("#gradeModeNote") == NOTICE
        expect(page.locator("input[value=letters]")).to_be_checked()
        assert page.locator(".grade-option").count() == 2
        for w, h in [(320, 445), (470, 755), (1120, 720)]:
            page.set_viewport_size({"width": w, "height": h})
            fits("#gradeModeDialog, .grade-option, #gradeModeNote, #gradeModeConfirm")
        press("#gradeModeConfirm")
        expect(dialog).to_be_hidden()
        expect(page.locator("#setup.open #suUser")).to_be_visible()
        assert status()["grade_mode"] == "letters"

    # Existing user with no saved choice, followed by a restart with one.
    pref.unlink()
    page.reload()
    expect(dialog).to_be_visible()
    press("#gradeModeConfirm")
    expect(dialog).to_be_hidden()
    expect(page.locator("#setup")).to_be_hidden()
    expect(page.locator("#stats button.stat")).to_contain_text("2/5")
    assert "40%" in text_at("#stats button.stat")
    press("#stats button.stat")
    expect(page.locator(".grade-hero.letters")).to_be_visible()
    page.wait_for_function("Math.abs(document.getElementById('page-gpa').getBoundingClientRect().left) < 2")
    assert text_at("#gradeTabLabel") == "A 统计"
    assert text_at("#badge-gpa") == "2"
    assert text_at(".grade-number strong") == "2"
    assert text_at(".grade-share b") == "40%"
    assert page.locator(".grade-metric strong").all_text_contents() == ["66.7%", "33.3%"]
    assert page.locator("[data-grade-group=missing]").count() == 2
    assert "2/5" in page.evaluate("r => GradeView.digest(r)", report)
    assert "未记录" in page.evaluate("() => GradeView.digest({gpa:{gpa:4}})")
    assert page.evaluate("() => ['A*','A+','A-'].every(x=>GradeView.group(x)==='other')")
    for w, h in [(320, 480), (470, 755), (760, 700), (1120, 720)]:
        page.set_viewport_size({"width": w, "height": h})
        fits(".grade-hero, .grade-filters, .grade-course, .grade-head, .grade-a-grid, .grade-share")
    press("[data-grade-filter=A]")
    assert page.locator(".grade-course:not([hidden])").count() == 2
    press("[data-grow='1']")
    assert "1 项获 A" in text_at("[data-gdet='1'] .grade-detail-summary")
    # Same flat list, only the nested grade was recalled.
    page.evaluate("""() => {
        payload.courses[0].tasks[0].grade_unpublished = true;
        window.updateData(payload);
    }""")
    assert page.locator(".grade-metric strong").last.inner_text() == "0%"
    assert page.locator("[data-grade-filter=A]").get_attribute("aria-pressed") == "true"
    update(fixture(["B", "B", "C", "D"]))
    assert text_at(".grade-share b") == "0%"
    assert page.locator(".grade-course:not([hidden])").count() == 4
    update(fixture(["98%", "—"]))
    assert text_at(".grade-number strong") == "—" and text_at(".grade-share b") == "—"
    assert text_at("#badge-gpa") == "—"
    update(fixture([]))
    assert text_at(".grade-empty") == "暂无课程总评"
    update({**fixture(["A", "A (90%)", "A 100%", "B 99%"]), "status": "partial"})
    assert text_at(".grade-share b") == "75%"
    assert "95.0%" in text_at(".grade-metric:first-child")
    assert "沿用" in text_at(".grade-warning")
    update(data)

    press("#btnSettings")
    press("#setpanel [data-grade-choice]")
    press("input[value=gpa]")
    press("#gradeModeCancel")
    assert status()["grade_mode"] == "letters" and text_at("#gradeModeStatus") == "A 统计"
    press("#setpanel [data-grade-choice]")
    press("input[value=gpa]")
    with patch.object(store, "write_json_atomic", return_value=False):
        press("#gradeModeConfirm")
        expect(page.locator("#gradeModeError")).to_be_visible()
        expect(dialog).to_be_visible()
        assert status()["grade_mode"] == "letters" and text_at("#gradeTabLabel") == "A 统计"
    press("#gradeModeConfirm")
    expect(dialog).to_be_hidden()
    expect(page.locator("#gradeModeStatus")).to_have_text("4.0 制换算")
    assert status()["grade_mode"] == "gpa"
    page.evaluate("localStorage.clear()")
    page.reload()
    expect(page.locator("#gradeTabLabel")).to_have_text("GPA")
    expect(dialog).to_be_hidden()
    press("#stats button.stat")
    assert text_at(".grade-number strong") == "3.75" and text_at(".grade-warning") == NOTICE
    assert text_at("#badge-gpa") == "4"
    assert "换算 3.00" in text_at("[data-grow='4']")
    assert "未参与换算" in text_at("[data-grow='5']")
    assert page.evaluate("() => GradeView.digest({})") is None
    press(".gnote-head")
    assert "A = 4.0" in text_at(".gnote-body")
    for low, value in data["summary"]["gpa_bands"]:
        if low > 0:
            assert f"{low}%+ → {value:.1f}" in text_at(".gnote-body")
    assert "<65% → 0" in text_at(".gnote-body")
    assert page.locator(".histsec").count() == 1
    page.wait_for_function("typeof window.finishHistory === 'function'")
    press(".grade-head [data-grade-choice]")
    expect(page.locator("input[value=gpa]")).to_be_checked()
    press("input[value=letters]")
    press("#gradeModeConfirm")
    expect(page.locator(".grade-hero.letters")).to_be_visible()
    page.evaluate("window.finishHistory({points:[],course_names:[]})")
    assert page.locator(".histsec").count() == 0
    assert text_at(".grade-number strong") == "2"
    assert status()["grade_mode"] == "letters"
    assert not errors, errors
    page.close()


def main(executable):
    with (tempfile.TemporaryDirectory(prefix="mbpk-grade-") as td,
          patch.object(config, "DATA_DIR", Path(td)),
          patch.object(config, "LOG_DIR", Path(td)),
          patch.object(config, "CREDENTIALS", {}),
          patch.object(config, "has_credentials", return_value=True),
          patch.object(ec_watch, "load_names", return_value=[]),
          patch.object(cleanup, "prune_temp_extract"),
          patch.object(crashlog, "install")):
        try:
            import widget
            api = widget.Api()
            pref = Path(td) / "grade_mode.json"
            assert widget._grade_mode() is None
            assert not api.save_grade_mode("invalid")["ok"] and not pref.exists()
            data = fixture(["A (94%)", "A", "B (99%)", "85%", "—"], with_tasks=True)
            report = check_pipeline(data)
            print("PASS gradebook, equal-weight calculation, digest, partial cache and refresh")
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=executable)
                check_browser(browser, api, data, report, pref)
                browser.close()
            pref.write_text("{", encoding="utf-8")
            assert widget._grade_mode() == "gpa"  # last good backup
            print("PASS first run, update, choice, persistence, layouts, filters, empty and recalled grades")
        finally:
            logging.shutdown()


if __name__ == "__main__":
    main(sys.argv[1])

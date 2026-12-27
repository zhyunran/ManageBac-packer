"""Regression for timetable outages through the desktop bridge and rendered UI."""

import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_teams_and_schedule import mock_app
from app import pipeline
from widget import Api


DAY = "2026-11-27"


def check_bridge():
    cached = {"ready": True, "stale": True, "error": "课表网络暂时不可用"}
    fresh = {"ready": True, "stale": False}
    with (
        patch.object(pipeline, "retry_schedule_sync", side_effect=[cached, fresh]) as retry,
        patch.object(pipeline, "refresh_async") as grades,
    ):
        api = Api()
        assert api.schedule_relogin() == {"ok": False, "schedule": cached, "message": cached["error"]}
        assert api.schedule_relogin() == {"ok": True, "schedule": fresh, "message": "课表已更新"}
        assert retry.call_count == 2
        grades.assert_not_called()


def check_ui(page):
    at = datetime(2026, 11, 27, 10, 20, tzinfo=timezone(timedelta(hours=8)))
    page.clock.set_fixed_time(at)
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)

    source = {"status": "ok", "updated": DAY + " 10:20:00", "courses": [], "tasks": [
        {"title": "合成待办", "course": "合成课程"}
    ], "schedule": {"ready": False, "error": "接口 HTTP 0"}}
    assert page.evaluate("data => window.__mbTest.setData(data)", source) is None
    page.evaluate("switchTab(1, false)")
    schedule = page.locator("#page-sch")
    expect(schedule).to_contain_text("课表暂时无法更新")
    expect(schedule).to_contain_text("暂时无法连接课表服务")
    expect(schedule).not_to_contain_text("HTTP 0")
    assert schedule.locator("[data-relogin]").count() == 0

    page.evaluate("""window.retryCount = 0;
        window.pywebview = {api:{schedule_relogin:()=>new Promise(done=>{
            window.retryCount++;
            window.finishScheduleRetry = done;
        })}};
    """)
    prior = {"ready": True, "updated": DAY + " 10:10:00", "stale": False, "lessons": [
        {"subject": "原有合成课程", "start": DAY + "T10:30:00", "end": DAY + "T11:00:00", "day": DAY}
    ]}
    page.evaluate("data => { DATA.schedule = data; render(); }", prior)
    expect(schedule).to_contain_text("原有合成课程")
    old = {**prior, "stale": True, "error_kind": "network", "error": "课表网络暂时不可用"}
    page.evaluate("data => { DATA.schedule = data; render(); }", old)
    expect(schedule.locator(".sch-cache-status")).to_contain_text("更新于 " + prior["updated"])
    expect(schedule).to_contain_text("正在显示上次保存的课表")
    expect(schedule).to_contain_text("原有合成课程")

    button = schedule.locator("#schRetry")
    button.evaluate("el => el.click()")
    expect(button).to_be_disabled()
    page.evaluate("DATA.updated += ' '; render()")
    expect(button).to_be_disabled()
    button.evaluate("el => el.click()")
    assert page.evaluate("window.retryCount") == 1
    page.evaluate("sch => window.finishScheduleRetry({ok:false,schedule:sch,message:sch.error})", old)
    expect(button).to_be_enabled()
    expect(schedule).to_contain_text("原有合成课程")

    button.evaluate("el => el.click()")
    fresh = {**prior, "updated": DAY + " 10:21:00",
             "lessons": [{**prior["lessons"][0], "subject": "新读到的合成课程"}]}
    page.evaluate("sch => window.finishScheduleRetry({ok:true,schedule:sch})", fresh)
    expect(schedule).to_contain_text("新读到的合成课程")
    expect(schedule.locator(".sch-cache-status")).to_have_count(0)

    assert page.evaluate("data => window.__mbTest.setData(data)", {**source, "tasks": []}) is None
    expect(schedule.locator("#schRetry")).to_have_text("立即重试课表")
    expect(schedule).to_contain_text("暂时无法连接课表服务")


if __name__ == "__main__":
    check_bridge()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=sys.argv[1])
        try:
            check_ui(browser.new_page(timezone_id="Asia/Shanghai", viewport={"width": 1200, "height": 850}))
        finally:
            browser.close()
    print("[OK] 课表网络故障、缓存显示、独立重试与恢复后的界面")

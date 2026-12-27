"""Check task-card layout through the rendered grade page."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_teams_and_schedule import mock_app
from app.models import Task


def check_card_layout(page, width):
    page.clock.set_fixed_time(datetime(2026, 12, 1, 10, tzinfo=timezone(timedelta(hours=8))))
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    course = "English Language Arts I (Grade 10)"
    grades = [Task(title=f"Sample grade {i}", course=course, graded=True, completed=True,
                   score="A 90 / 100 pts").to_dict() for i in range(5)]
    manual = Task(title="Locally marked assignment", course="LongUnbrokenCourseName" * 4,
                  url="https://example.test/core_tasks/123", class_id="sample",
                  completed=True, manual=True, has_attachment=True).to_dict()
    pending = Task(title="Pending assignment with attachment", course=course, due_date="2026-12-02",
                   url="https://example.test/core_tasks/456", class_id="sample",
                   pending=True, has_attachment=True).to_dict()
    tasks = [*grades, manual, pending]
    payload = {"status": "ok", "courses": [], "tasks": tasks, "schedule": {},
               "today_new": {"grades": grades}}
    assert page.evaluate("data => window.__mbTest.setData(data)", payload) is None
    page.add_style_tag(content=".sec, .card { animation:none !important; transition:none !important; }")

    discoveries = page.locator('[data-anchor="sec-todaynew"]')
    expect(discoveries.locator(".card .st")).to_have_count(5)
    if width == 1280:
        first_row = discoveries.locator(".card").evaluate_all("cards => cards.map(c => c.offsetTop)")
        assert len(set(first_row)) == 1, first_row

    observed = page.locator("#page-grade .card").evaluate_all("""cards => {
        const intersects = (a, b) => a.left < b.right && a.right > b.left
            && a.top < b.bottom && a.bottom > b.top;
        return cards.map(card => {
            const course = card.querySelector('.cname');
            const heading = card.querySelector('.h');
            const content = [heading.getBoundingClientRect()];
            for (const node of course.childNodes) {
                const range = new Range();
                range.selectNode(node);
                content.push(...range.getClientRects());
            }
            const controls = [...card.querySelectorAll('.cardacts > *')]
                .filter(el => el.getClientRects().length);
            const bounds = card.getBoundingClientRect();
            return {title: heading.textContent, controlCount: controls.length,
                contentsFit: content.every(r => r.left >= bounds.left && r.right <= bounds.right),
                controlsFit: controls.every((el, i) => {
                    const box = el.getBoundingClientRect();
                    return box.left >= bounds.left && box.right <= bounds.right
                        && content.every(r => !intersects(r, box))
                        && controls.slice(0, i).every(c => !intersects(c.getBoundingClientRect(), box));
                })};
        });
    }""")
    assert observed and all(c["contentsFit"] and c["controlsFit"] for c in observed), (width, observed)
    for label, count in [(manual["title"], 1 if width <= 340 else 3),
                         (pending["title"], 0 if width <= 340 else 2)]:
        matches = [card for card in observed if card["title"] == label]
        assert matches and all(card["controlCount"] == count for card in matches), (width, matches)


def check_completion_state(page):
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    page.evaluate("""() => {
        window.manualCalls = [];
        window.pywebview = {api: {
          get_data: async () => null,
          mark_done: (url) => new Promise(resolve => {
            window.manualCalls.push(['mark', url]);
            window.finishMark = resolve;
          }),
          unmark_done: async url => {
            window.manualCalls.push(['unmark', url]);
            return {ok:true};
          },
        }};
    }""")

    graded = Task(title="Previously marked quiz", url="https://example.test/core_tasks/301",
                  course="English", completed=True, manual=True).to_dict()
    submitted = Task(title="Previously marked homework", url="https://example.test/core_tasks/302",
                     course="Math", completed=True, manual=True).to_dict()
    manual = Task(title="Local paper submission", url="https://example.test/core_tasks/303",
                  course="Math", completed=True, manual=True).to_dict()
    pending = Task(title="New assignment", url="https://example.test/core_tasks/304",
                   course="Math", due_date=datetime.now().date().isoformat(), days_left=0).to_dict()
    tasks = [graded, submitted, manual, pending]
    payload = {"status": "ok", "courses": [], "tasks": tasks, "schedule": {}}
    page.evaluate("data => window.updateData(data)", payload)

    def card(task, section):
        return page.locator(f'[data-anchor="sec-{section}"] .card[data-url="{task["url"]}"]')

    def expect_official(task, badge, section="done"):
        state = card(task, section)
        expect(state.locator(".st")).to_have_text(badge)
        expect(state.locator("[data-mk], [data-unmk]")).to_have_count(0)
        assert state.evaluate("el => el.classList.contains('isdone') && !el.classList.contains('manual-marked')")

    expect(card(graded, "done").locator("[data-unmk]")).to_have_text("撤销")
    expect(card(submitted, "done").locator("[data-unmk]")).to_have_text("撤销")
    graded.update(graded=True, score="F 0 / 100 pts", score_num=0)
    submitted.update(submitted=True, completed=False)
    payload["today_new"] = {"grades": [graded]}
    page.evaluate("data => window.updateData(data)", payload)
    expect_official(graded, "已评分")
    expect_official(graded, "已评分", "todaynew")
    expect(card(graded, "done").locator(".tag.grade")).to_have_text("F 0 / 100 pts")
    expect_official(submitted, "已提交")

    expect(card(manual, "done").locator(".st")).to_have_text("我已完成")
    card(manual, "done").locator("[data-unmk]").evaluate("el => el.click()")
    expect(card(manual, "tasks")).to_have_count(1)
    assert page.evaluate("window.manualCalls") == [["unmark", manual["url"]]]
    manual.update(completed=False, manual=False)

    card(pending, "tasks").locator("[data-mk]").evaluate("el => el.click()")
    page.wait_for_function("typeof window.finishMark === 'function'")
    pending.update(graded=True, score="A 96 / 100 pts", completed=True)
    page.evaluate("data => window.updateData(data)", payload)
    page.evaluate("window.finishMark({ok:true})")
    expect_official(pending, "已评分")
    assert page.evaluate("url => DATA.tasks.find(t => t.url === url).manual", pending["url"]) is False
    assert page.evaluate("window.manualCalls") == [["unmark", manual["url"]], ["mark", pending["url"]]]


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=sys.argv[1])
        try:
            for width in (1280, 760, 470, 320):
                page = browser.new_page(viewport={"width": width, "height": 850}, device_scale_factor=2)
                try:
                    check_card_layout(page, width)
                finally:
                    page.close()
            check_completion_state(browser.new_page(viewport={"width": 1280, "height": 850}))
        finally:
            browser.close()
    print("[OK] 1280/760/470/320px：任务卡课程名、标题、徽章及操作键没有重叠或裁切")
    print("[OK] 已评分和已提交优先于旧手动标记，正常撤销及标记中的刷新")

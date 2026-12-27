"""Verify task instructions and assessment comments through the task-card UI."""

import sys

from playwright.sync_api import expect, sync_playwright

from app.models import Task
from app.taskdetail import parse_detail
from check_teams_and_schedule import mock_app


COMMENT = "A clear explanation and good use of evidence."
AUTHOR = "Fixture Teacher left a comment on Dec 1, 2026"
INSTRUCTIONS = "Read the source and write one paragraph. Check the course outline"
FILE_NAME = "Reading.pdf"
ATTACHMENT_ONLY_NAME = "Worksheet.doc"


def fixture_page(title, description):
    return f"""
    <div class="core-task-show">
      <div class="fusion-card-item short-assignment">
        <div class="h4 title">{title}</div>
      </div>
      <div class="assessment-cell">A 90 / 100 pts</div>
      <div class="assessment-comments">
        <div class="author" data-bs-title="{AUTHOR}"></div>
        <div class="redactor-styles fr-view">{COMMENT}</div>
      </div>
      {description}
    </div>
    """


def check_task_detail(page):
    with_instructions = f"""
    <div class="core-task-details">
      <div class="h4">Description</div>
      <div class="show-more">
        <div class="redactor-styles fr-view">
          <p>Read the source and write one paragraph. Check the
             <a href="https://example.test/course-outline">course outline</a></p>
          <a class="fr-file" href="https://example.test/attachments/reading"
             data-name="{FILE_NAME}"><span class="fr-file-size">120 KB</span></a>
        </div>
      </div>
    </div>
    """
    attachment_only = f"""
    <div class="core-task-details">
      <div class="h4">Description</div>
      <div class="show-more">
        <div class="redactor-styles fr-view">
          <p><a class="fr-file" href="https://example.test/attachments/worksheet"
             data-name="{ATTACHMENT_ONLY_NAME}">{ATTACHMENT_ONLY_NAME}</a></p>
          <p><a href="https://example.test/attachments/worksheet">{ATTACHMENT_ONLY_NAME}</a></p>
        </div>
      </div>
    </div>
    """
    empty_instructions = """
    <div class="core-task-details">
      <div class="h4">Description</div>
      <div class="show-more"><div class="redactor-styles fr-view"><p><br></p></div></div>
    </div>
    """
    cases = [
        ("Assigned reading", with_instructions, INSTRUCTIONS, FILE_NAME),
        ("Graded with no instructions", "", "", ""),
        ("Graded with blank instructions", empty_instructions, "", ""),
        ("Attachment only", attachment_only, "", ATTACHMENT_ONLY_NAME),
    ]
    tasks = []
    details = {}
    for task_id, (title, description, _, _) in enumerate(cases, start=100):
        task = Task(title=title, course="Fixture English", class_id="1",
                    url=f"https://example.test/student/classes/1/core_tasks/{task_id}",
                    graded=True, completed=True, score="A 90 / 100 pts")
        tasks.append(task.to_dict())
        details[task.url] = {"ok": True, **parse_detail(fixture_page(title, description), task.url)}

    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    payload = {"status": "ok", "courses": [], "tasks": tasks, "schedule": {},
               "today_new": {"grades": tasks}}
    assert page.evaluate("""({payload, details}) => {
        window.mbpkDetailRequests = [];
        window.pywebview = {api: {
          get_data: async () => payload,
          task_detail: async (url) => {
            window.mbpkDetailRequests.push(url);
            return details[url];
          },
        }};
        return window.__mbTest.setData(payload);
    }""", {"payload": payload, "details": details}) is None

    for task, (_, _, instructions, file_name) in zip(tasks, cases, strict=True):
        card = page.locator('[data-anchor="sec-todaynew"] .card').filter(has_text=task["title"])
        card.evaluate("element => element.click()")
        panel = page.locator(".dpanel").filter(has_text=task["title"])
        expect(panel.locator(".dp-comment .dp-label")).to_have_text("教师评语")
        expect(panel.locator(".dp-cmt")).to_have_text(COMMENT)
        expect(panel.locator(".dp-cmtby")).to_have_text(AUTHOR)
        expect(panel.locator(".dp-grade")).to_contain_text("90 / 100")
        expect(panel.get_by_role("button", name="打开 ManageBac 原网页")).to_be_visible()
        expect(panel.locator(".dp-desc")).to_have_text(instructions or "老师没有写补充说明。")
        if file_name:
            expect(panel.locator(".dp-file .fname")).to_have_text(file_name)
        else:
            expect(panel.locator(".dp-file")).to_have_count(0)
        assert COMMENT not in " ".join(panel.locator(".dp-desc").all_text_contents())
    assert page.evaluate("window.mbpkDetailRequests") == [task["url"] for task in tasks]


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=sys.argv[1])
        try:
            check_task_detail(browser.new_page())
        finally:
            browser.close()
    print("[OK] 任务卡详情分开显示教师评语与作业要求，保留成绩、附件和原网页入口")

"""Offline Edge regression for virtualized Teams post history."""

import json
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import teams_crawl, teams_scroll


class BrowserPage:
    def __init__(self, page):
        self.page = page

    def eval(self, js, **_kwargs):
        return self.page.evaluate("(js) => (0, eval)('(' + js + ')')()", js)

    def call(self, js, arg, **_kwargs):
        return self.page.evaluate(js, arg)


def fixture(newest_on_top, *, overscan=0, fully_loaded=False):
    return """
    <style>
      [data-tid="channel-pane-viewport"] { height: 210px; width: 500px; overflow-y: auto; overflow-anchor: none; }
      [data-tid="channel-pane-runway"] { position: relative; }
      article { overflow: hidden; height: 70px; }
      article h2, article p { margin: 0; }
    </style>
    <a aria-selected="true"><span data-tid="channel-list-item-text-fixture">History</span></a>
    <div data-tid="message-pane-body">
      <div data-tid="channel-pane-viewport"><div data-tid="channel-pane-runway"></div></div>
    </div>
    <script>(() => {
      const newestFirst = """ + json.dumps(newest_on_top) + """;
      const overscan = """ + str(overscan) + """;
      const viewport = document.querySelector('[data-tid="channel-pane-viewport"]');
      const runway = viewport.firstElementChild;
      let minId = """ + str(0 if fully_loaded else 12) + """;
      let loading = false;
      let armed = newestFirst;
      function layout() {
        const ids = Array.from({length: 18 - minId}, (_, i) => minId + i);
        if (newestFirst) ids.reverse();
        runway.style.height = (ids.length * 70) + 'px';
        const from = Math.max(0, Math.floor(viewport.scrollTop / 70) - overscan);
        runway.replaceChildren();
        ids.slice(from, from + 4 + 2 * overscan).forEach((id, offset) => {
          const row = document.createElement('div');
          row.style.cssText = 'position:absolute;top:' + ((from + offset) * 70) + 'px';
          row.innerHTML =
            '<article data-tid="channel-pane-message" data-mid="' + (1764000000000 + id * 1000) + '">' +
            '<h2>Post ' + id + '</h2><p>Body ' + id + '</p></article>';
          runway.append(row);
        });
      }
      viewport.addEventListener('scroll', () => {
        const extent = viewport.scrollHeight - viewport.clientHeight;
        const current = viewport.scrollTop;
        if (!newestFirst && current >= extent - 2) armed = true;
        const oldestEdge = newestFirst ? current >= extent - 2 : current <= 2;
        layout();
        if (armed && oldestEdge && minId && !loading) {
          loading = true;
          viewport.setAttribute('aria-busy', 'true');
          setTimeout(() => {
            minId = 0;
            layout();
            if (!newestFirst) viewport.scrollTop = current + 12 * 70;
            viewport.removeAttribute('aria-busy');
            loading = false;
            layout();
          }, 1600);
        }
      });
      layout();
    })();
    </script>
    """


def run_channel(page, *, deep, known=None, rounds=50, budget=32, checkpoint=None):
    with (
        patch.object(teams_crawl, "_open_channel_in_sidebar", return_value=True),
        patch.object(teams_crawl, "_wait_for_channel", return_value={"selectedId": "fixture", "msgs": 4}),
    ):
        return teams_crawl.read_channel(BrowserPage(page), "fixture", scroll_rounds=rounds,
                                        budget_sec=budget, known=known, deep=deep,
                                        checkpoint=checkpoint)


def check_history(browser):
    page = browser.new_page()
    page.route("**/*", lambda route: route.abort())
    try:
        for newest_on_top in (False, True):
            page.set_content(fixture(newest_on_top))
            checkpoints = []
            result = run_channel(page, deep=True, checkpoint=lambda posts: checkpoints.append(len(posts)))
            assert result["historyComplete"], result["historyStop"]
            assert result["historyStop"] == "start"
            assert [post["title"] for post in result["posts"]] == [f"Post {i}" for i in range(17, -1, -1)]
            assert checkpoints == sorted(set(checkpoints)) and 0 < checkpoints[0] < checkpoints[-1] <= 18
            known = {teams_crawl._msg_key(post) for post in result["posts"]}
            # The viewport still sits at the oldest edge. Incremental read must reset to latest.
            updated = run_channel(page, deep=False, known=known)
            assert updated["historyStop"] == "overlap", updated
            assert updated["posts"][0]["title"] == "Post 17", updated

        page.set_content(fixture(False))
        with patch.object(teams_scroll, "toward_older", return_value=True):
            stalled = run_channel(page, deep=True, rounds=15, budget=8)
        assert stalled["historyLimited"] and not stalled["historyComplete"], stalled
        assert stalled["historyStop"] == "scroll-blocked", stalled
        page.set_content(fixture(False))
        page.evaluate("Object.defineProperty(document, 'visibilityState', {value:'hidden', configurable:true})")
        background = run_channel(page, deep=True)
        assert not background["historyComplete"] and "后台" in background["reason"], background
        print("[OK] Teams 虚拟列表两个方向、延迟加载、增量回到最新和滚动卡住状态")
    finally:
        page.close()


def check_adaptive_history(browser):
    page = browser.new_page()
    page.route("**/*", lambda route: route.abort())
    try:
        page.set_content(fixture(True, overscan=12, fully_loaded=True))
        # 已挂载但未收取的相邻条目不能跨过去。
        browsable = BrowserPage(page)
        newest = [str(1764000000000 + index * 1000) for index in (17, 16, 15)]
        step = teams_scroll.toward_older(browsable, time.monotonic() + 2,
                                        newest_on_top=True, sampled_ids=newest)
        assert step["distance"] <= 210 * .72 and not step["jumped"], step

        page.set_content(fixture(True, overscan=12, fully_loaded=True))
        page.locator('[data-mid="1764000014000"]').evaluate("(post) => post.parentElement.remove()")
        before = [str(1764000000000 + index * 1000) for index in range(18)]
        step = teams_scroll.toward_older(browsable, time.monotonic() + 2,
                                        newest_on_top=True, sampled_ids=before)
        assert step["distance"] <= 210 * .72 and not step["jumped"], step

        page.set_content(fixture(False, overscan=12, fully_loaded=True))
        movements = []
        scroll = teams_scroll.toward_older

        def record(*args, **kwargs):
            outcome = scroll(*args, **kwargs)
            movements.append(outcome)
            return outcome

        with patch.object(teams_scroll, "toward_older", side_effect=record):
            adaptive = run_channel(page, deep=True)
        assert adaptive["historyComplete"] and adaptive["nPosts"] == 18, adaptive
        jumps = [step for step in movements if step and step.get("jumped")]
        assert jumps and all(step["anchor"] and step["distance"] <= 6 * 210 + 2 for step in jumps), movements

        page.set_content(fixture(True, fully_loaded=True))
        samples = []

        def lose_overlap(*args, **kwargs):
            samples.append(tuple(kwargs["sampled_ids"]))
            if len(samples) == 1:
                page.locator('[data-tid="channel-pane-viewport"]').evaluate("(vp) => { vp.scrollTop = 660; }")
                return {"moved": True, "jumped": True}
            return scroll(*args, **kwargs)

        with patch.object(teams_scroll, "toward_older", side_effect=lose_overlap):
            recovered = run_channel(page, deep=True)
        assert recovered["historyComplete"] and recovered["nPosts"] == 18, recovered
        assert samples[0] and not any(samples[1:]), samples

        page.set_content(fixture(True))
        page.locator('[data-tid="channel-pane-viewport"]').evaluate("(vp) => vp.setAttribute('aria-busy','true')")
        with patch.object(teams_crawl, "_HISTORY_BUSY_LIMIT_SEC", 1):
            stalled = run_channel(page, deep=True, budget=10)
        assert stalled["historyStop"] == "loading-stalled", stalled
        assert stalled["historyLimited"] and stalled["nPosts"] > 0, stalled
        print("[OK] Teams 已读条目内跳步、缺失重叠从头小步重试、加载卡住保留局部")
    finally:
        page.close()


def check_loader_visibility(browser):
    page = browser.new_page()
    page.route("**/*", lambda route: route.abort())
    try:
        page.set_content(fixture(False, overscan=12, fully_loaded=True))
        viewport = page.locator('[data-tid="channel-pane-viewport"]')
        newest_position = viewport.evaluate("""vp => {
            vp.style.position = 'relative';
            vp.style.overflowX = 'hidden';
            const spinner = document.createElement('span');
            spinner.setAttribute('role', 'progressbar');
            spinner.style.cssText = 'position:absolute;left:8px;top:0;width:32px;height:32px';
            vp.append(spinner);
            vp.scrollTop = vp.scrollHeight;
            return vp.scrollTop;
        }""")
        browsable = BrowserPage(page)
        assert newest_position > 0
        assert not browsable.eval(teams_crawl.JS_READ)["timeline"]["busy"]
        with patch.object(teams_crawl, "_HISTORY_BUSY_LIMIT_SEC", 1):
            stalled = run_channel(page, deep=True)
        assert viewport.evaluate("vp => vp.scrollTop") < newest_position
        assert stalled["nPosts"] == 18 and stalled["historyStop"] == "loading-stalled", stalled
        assert stalled["historyLimited"] and not stalled["historyComplete"], stalled

        # 水平不可见同样不算，面板的明确 busy 标记仍然有效。
        viewport.evaluate("""vp => {
            vp.scrollTop = 0;
            vp.querySelector('[role="progressbar"]').style.left = '100%';
        }""")
        assert not browsable.eval(teams_crawl.JS_READ)["timeline"]["busy"]
        viewport.evaluate("vp => vp.parentElement.setAttribute('aria-busy', 'true')")
        assert browsable.eval(teams_crawl.JS_READ)["timeline"]["busy"]
        print("[OK] Teams 视口外进度条允许滚动，视口内加载未结束时保留未完成状态")
    finally:
        page.close()


def check_stable_ids():
    page = Mock(sid="fixture")
    page.eval.return_value = "hidden"
    with patch.object(teams_crawl, "_read_channel", side_effect=RuntimeError("fixture")):
        try:
            teams_crawl.read_channel(page, "fixture")
        except RuntimeError:
            pass
    assert [call.args for call in page.cdp.send.call_args_list] == [
        ("Emulation.setFocusEmulationEnabled", {"enabled": True}),
        ("Emulation.setFocusEmulationEnabled", {"enabled": False}),
    ]

    legacy = {"title": "Synthetic", "text": "Same content", "time": "11/23 14:00", "author": "Author"}
    first = dict(legacy, messageId="1764000000000", timestampMs=1764000000000)
    changed = dict(first, time="2025/11/23 14:00", text="Edited")
    second = dict(legacy, messageId="1764000000123", timestampMs=1764000000123)
    assert len(teams_crawl.merge_posts([first], [legacy])) == 1
    assert teams_crawl.merge_posts([changed], [first])[0]["text"] == "Edited"
    assert len(teams_crawl.merge_posts([first, second], [])) == 2
    newer_at = int(datetime(2026, 1, 2, 8).timestamp() * 1000)
    older_at = int(datetime(2025, 12, 30, 16).timestamp() * 1000)
    data = {"teams": [{"channels": [{"posts": [
        dict(legacy, title="Older", time="昨天 16:00", timestampMs=older_at),
        dict(legacy, title="Newer", time="星期五 8:00", timestampMs=newer_at),
    ]}]}]}
    visible = teams_crawl.all_messages(data=data)
    assert [(post["title"], post["date"]) for post in visible] == [
        ("Newer", "2026-01-02"), ("Older", "2025-12-30"),
    ]
    assert [post["title"] for post in teams_crawl.all_messages(date="2025-12-30", data=data)] == ["Older"]
    print("[OK] Teams 稳定帖子 ID 保留同文不同帖并合并相同帖子")


def check_checkpoint_union():
    earlier = {"messageId": "saved", "title": "Saved", "replies": [{"text": "reply"}]}
    incoming = {"messageId": "pending", "title": "Pending", "replies": [{"text": "one"}, {"text": "two"}]}
    other_channel = {"id": "other", "name": "Other", "posts": [{"messageId": "unrelated", "text": "keep"}]}
    team = {"id": "fixture-team", "name": "Fixture", "channels": [
        {"id": "fixture-channel", "name": "Channel", "posts": [earlier], "nPosts": 1, "nReplies": 1},
        other_channel,
    ]}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "teams_crawl.json"
        path.write_text(json.dumps({"teams": [team]}), encoding="utf-8")
        with patch.object(teams_crawl, "CRAWL_FILE", path):
            for frame in ([incoming], []):
                assert teams_crawl.save_channel_checkpoint(team, {
                    "id": "fixture-channel", "posts": frame, "nPosts": len(frame), "nReplies": 0,
                })
                persisted = json.loads(path.read_text(encoding="utf-8"))
                current, untouched = persisted["teams"][0]["channels"]
                assert {post["messageId"] for post in current["posts"]} == {"saved", "pending"}, current
                assert (current["nPosts"], current["nReplies"]) == (2, 3), current
                assert untouched == other_channel
    print("[OK] Teams 较小或空的检查点保留磁盘中的帖子并重算回复数")


def check_history_budget():
    crawl = teams_crawl
    base_sec = crawl.DEEP_CHANNEL_BUDGET_SEC
    base_steps = crawl.DEEP_SCROLL_ROUNDS
    legacy = {"historyStop": "deadline"}
    assert crawl._history_limits(legacy, 8) == (base_sec, base_steps)
    retained = [{"messageId": str(i)} for i in range(655)]
    assert crawl._history_limits({"historyStop": "in-progress", "posts": retained}, 8) == (1310, base_steps)
    fixed = {"historyBudgetSec": base_sec, "historyBudgetRounds": base_steps}
    assert crawl._history_limits({**fixed, "historyBudgetHit": True}, 8) == (base_sec * 2, base_steps * 2)
    assert crawl._history_limits(dict(fixed, historyBudgetSec=10**8, historyBudgetRounds=10**8),
                                 10**8) == (crawl.DEEP_TOTAL_BUDGET_SEC, base_steps * 16)

    def report(stop):
        return {"ok": True, "posts": [{"messageId": "test", "title": "Synthetic"}],
                "historyComplete": stop == "start", "historyStop": stop}

    def run_attempt(stop, elapsed, job_length, *, deep=True):
        channel = {"id": "channel"}
        with (
            patch.object(crawl.time, "monotonic", side_effect=[0, elapsed]),
            patch.object(crawl, "read_channel", return_value=report(stop)) as read,
        ):
            result = crawl._attempt_channel(None, {"id": "team"}, channel, {}, 8, deep,
                                            job_length, False)
        return result, channel, read.call_args.kwargs

    result, channel, used = run_attempt("read-error", base_sec, base_sec * 2)
    assert result["historyStop"] == "deadline" and result["historyBudgetHit"]
    assert used["budget_sec"] == base_sec and used["scroll_rounds"] == base_steps
    assert crawl._history_limits(channel, 8) == (base_sec * 2, base_steps * 2)
    result, _, _ = run_attempt("read-error", elapsed=2, job_length=base_sec * 2)
    assert result["historyStop"] == "read-error" and not result["historyBudgetHit"]
    result, _, used = run_attempt("read-error", elapsed=30, job_length=30)
    assert result["historyStop"] == "deadline" and not result["historyBudgetHit"]
    assert used["budget_sec"] == used["deadline"] == 30
    result, _, _ = run_attempt("loading-stalled", elapsed=18, job_length=base_sec * 2)
    assert not result["historyBudgetHit"]
    result, _, _ = run_attempt("round-limit", elapsed=18, job_length=base_sec * 2)
    assert result["historyBudgetHit"]
    result, channel, used = run_attempt("deadline", elapsed=8, job_length=45, deep=False)
    assert "historyBudgetHit" not in result and "historyBudgetSec" not in channel
    assert used["budget_sec"] == crawl.CHANNEL_BUDGET_SEC and used["scroll_rounds"] == 8

    team = {"id": "team", "channels": [{"id": "first"}, {"id": "second"}]}
    with (
        patch.object(crawl, "load", return_value={"teams": [team]}),
        patch.object(crawl, "_acquire_crawl_page", return_value=(object(), None)),
        patch.object(crawl, "read_channel",
                     side_effect=[report("deadline"), report("start"), report("start")]) as read,
    ):
        outcome = crawl.crawl_all(deep=True)
        assert outcome["ok"] and not outcome["partial"], outcome
        assert [call.args[1] for call in read.call_args_list] == ["first", "second", "first"]
        assert [call.kwargs["budget_sec"] for call in read.call_args_list] == [base_sec, base_sec, base_sec * 2]

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "teams_crawl.json"
        team["channels"][0].update(fixed, historyBudgetHit=True)
        path.write_text(json.dumps({"teams": [team]}), encoding="utf-8")
        with (
            patch.object(crawl, "CRAWL_FILE", path),
            patch.object(crawl, "_acquire_crawl_page", return_value=(object(), None)),
            patch.object(crawl, "read_channel", return_value=report("deadline")) as read,
        ):
            outcome = crawl.refresh_channel("id:team", "id:first", 8, lambda _: None)
            assert outcome["ok"] and outcome["partial"], outcome
            assert 2 * base_sec - .1 < read.call_args.kwargs["budget_sec"] <= 2 * base_sec
            saved = json.loads(path.read_text(encoding="utf-8"))["teams"][0]["channels"][0]
            assert saved["historyBudgetHit"] and saved["historyBudgetSec"] == 2 * base_sec
    print("[OK] Teams 单频道用完预算后扩大重试额度，保留整轮截止时间及常规更新额度")


if __name__ == "__main__":
    check_stable_ids()
    check_checkpoint_union()
    check_history_budget()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            args=["--disable-background-networking", "--disable-sync"],
        )
        try:
            check_history(browser)
            check_adaptive_history(browser)
            check_loader_visibility(browser)
        finally:
            browser.close()

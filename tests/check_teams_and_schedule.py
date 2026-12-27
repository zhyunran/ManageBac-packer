"""Offline regression through the desktop bridge and the actual Web frontend."""

import argparse
import json
import logging
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import browser as readers, cleanup, config, crashlog, download, teams, teams_crawl, teams_files, teams_reader

TEAMS_ORIGIN = "http://127.0.0.1:38954"
APP_ORIGIN = "http://127.0.0.1:38955"
FILES_ORIGIN = "http://127.0.0.1:38956"
FILE_ALPHA = "https://synthetic.sharepoint.com/a/report.pdf"
FILE_BETA = "https://synthetic.sharepoint.com/b/report.pdf"
CHINA = timezone(timedelta(hours=8))
TODAY = "2026-11-23"


class BrowserPage:
    def __init__(self, page):
        self.page = page

    def eval(self, js, **_kwargs):
        return self.page.evaluate("""js => {
            const result = (0, eval)('(' + js + ')');
            return typeof result === 'function' ? result() : result;
        }""", js.strip())

    def call(self, js, argument, **_kwargs):
        return self.page.evaluate(js, argument)

    def goto(self, url, wait_until=None, timeout=45000):
        self.page.goto(url, wait_until="commit" if wait_until == "none" else "load",
                       timeout=timeout)


def team_list():
    return """
    <div data-tid="app-bar">Teams</div>
    <button data-tid="alpha-team-card" onclick="location.href='/team/alpha'">
      <h2>科学 &quot;实验&quot;</h2>
    </button>
    <button data-tid="beta-team-card" onclick="location.href='/team/beta'"></button>
    """


def team_page(team_id):
    channels = [("alpha-general", "常规")] if team_id == "alpha" else [
        ("beta-general", "常规"), ("beta-blocked", "待读取")
    ]
    rows = "".join(
        f'<div data-tid="channel-list-item"><span data-tid="channel-list-item-text-{cid}">{name}</span></div>'
        for cid, name in channels)
    catalog = """
    <button onclick="setTimeout(openCatalog, 400)">查看所有频道</button>
    <div data-tid="app-layout-area--main" hidden>
      <div data-tid="all-channels-list" style="overflow-y:auto;height:80px">
        <div style="height:240px;position:relative"></div>
      </div>
    </div>
    <script>
    const catalog = document.querySelector('[data-tid="all-channels-list"]');
    const entries = [
      ['alpha-general', '常规', 'alpha', 0],
      ['alpha-empty', '空频道', 'alpha', 85],
      ['outside', '别的团队', 'beta', 120],
      ['alpha-last', '仅在目录底部', 'alpha', 200],
    ];
    function render() {
      const top = catalog.scrollTop;
      catalog.firstElementChild.innerHTML = entries.filter(
        ([id, name, group, y]) => y + 40 > top && y < top + 80
      ).map(([id, name, group, y]) =>
        `<div style="position:absolute;top:${y}px;height:40px">
          <a href="/l/channel/${id}?groupId=${group}">${name}</a>
          <button onclick="location.href='/visibility-change'">显示</button>
        </div>`
      ).join('');
    }
    function openCatalog() {
      catalog.parentElement.hidden = false;
      render();
    }
    catalog.addEventListener('scroll', render);
    </script>
    """ if team_id == "alpha" else ""
    return f"""
    <div data-tid="app-bar">Teams</div>
    <div data-tid="channel-list-pane-header"><h2>科学 &quot;实验&quot;</h2></div>
    <div data-tid="channel-list">{rows}</div>
    {catalog}
    """


def post_markup(title, source=""):
    replies = "".join(
        f'<div><div data-tid="reply-message-header">同学 11/23 12:30</div>'
        f'<span>紫色样本第{i}条</span></div>' for i in range(1, 6))
    href = f'<div data-tid="file-attachment-grid"><a href="{source}">报告.pdf</a></div>' if source else ""
    return f"""
    <div><div data-tid="channel-pane-message"><div data-tid="post-message-subheader">教师 11/23 12:00</div>
    <h2>{title}</h2><p>合成正文</p>{href}<div data-tid="response-surface">{replies}</div></div></div>
    """


def channel_page(channel_id, attempt):
    selected = channel_id
    if channel_id == "beta-blocked" or (channel_id == "beta-general" and attempt == 1):
        selected = "unrelated"
    if channel_id in {"alpha-empty", "alpha-last"}:
        posts = '<div data-tid="channel-empty-state">暂无帖子</div>'
    elif selected == "unrelated":
        posts = post_markup("其他频道的帖子")
    elif channel_id == "alpha-general":
        posts = post_markup("Alpha 近期记录", FILE_ALPHA)
    else:
        title = "Beta 更新记录" if attempt > 2 else "Beta 近期记录"
        posts = post_markup(title, FILE_BETA)
    return f"""
    <div data-tid="app-bar">Teams</div>
    <div data-tid="channel-list-item" aria-selected="true">
      <span data-tid="channel-list-item-text-{selected}">常规</span>
    </div>
    <div data-tid="message-pane-body"><div data-tid="channel-pane-runway">{posts}</div></div>
    """


def mock_teams_page(page, visits, directory_visits):
    def reply(route):
        url = urlsplit(route.request.url)
        path = url.path
        if route.request.url.startswith(TEAMS_ORIGIN + "/"):
            if path.startswith("/team/"):
                directory_visits[path] += 1
                body = team_page(path.rsplit("/", 1)[-1])
            elif path.startswith("/channel/"):
                cid = path.rsplit("/", 1)[-1]
                visits[cid] += 1
                body = channel_page(cid, visits[cid])
            elif path == "/visibility-change":
                visits[path] += 1
                body = "<p>Unexpected change to channel visibility</p>"
            else:
                directory_visits["/"] += 1
                body = team_list()
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)
        else:
            route.abort()

    page.route("**/*", reply)


def check_teams_bridge(browser, scratch):
    with (
        patch.object(crashlog, "install"),
        patch.object(crashlog, "begin_run"),
        patch.object(cleanup, "prune_temp_extract"),
    ):
        from widget import Api

    api = Api()
    visits = Counter()
    directory_visits = Counter()
    page = browser.new_page()
    mock_teams_page(page, visits, directory_visits)
    adapter = BrowserPage(page)
    legacy = scratch / "teams.json"
    legacy.write_text(json.dumps({"updated": TODAY, "posts": [
        {"title": "旧单页独有", "text": "旧单页独有", "channel": "常规", "date": TODAY}
    ]}), encoding="utf-8")
    with (
        patch.object(teams, "TEAMS_FILE", legacy),
        patch.object(teams_crawl, "CRAWL_FILE", scratch / "teams_crawl.json"),
        patch.object(teams_crawl, "HOME_URL", TEAMS_ORIGIN + "/"),
        patch.object(teams_crawl, "CHANNEL_URL", TEAMS_ORIGIN + "/channel/"),
        patch.object(teams_crawl, "_guard"),
        patch.object(teams_crawl.teams_scroll, "wheel_page", return_value=False),
        patch.object(teams_reader, "_get_page", return_value=adapter),
        patch.object(teams_reader, "_connect", side_effect=AssertionError("fixture must stay offline")),
        patch.object(teams_reader, "open_teams", side_effect=AssertionError("unexpected browser launch")),
    ):
        page.goto(TEAMS_ORIGIN + "/")
        assert api.tm_snapshot()["source"] == "single"
        baseline = {"at": "2026-11-19", "teams": [
            {"id": "alpha", "name": "科学 \"实验\"", "channels": [
                {"id": "alpha-general", "name": "常规",
                 "posts": [{"title": "可搜索的旧帖", "text": "合成历史", "time": "2026-11-19",
                            "file_text": "归档名单文字", "attachments": [{"name": "旧文件.pdf", "url": FILE_ALPHA}]}]},
            ]},
        ]}
        assert teams_crawl.save(baseline)
        directory = api.tm_crawl(10, False, "", "", True)
        assert directory["ok"] and directory["nChannels"] == 5 and directory["catalogPartial"], directory
        assert not visits, visits
        directory_snapshot = api.tm_snapshot()
        assert directory_snapshot["stats"]["at"] == baseline["at"]
        assert directory_snapshot["stats"]["catalogAt"]
        with patch.object(teams_crawl, "all_messages", side_effect=AssertionError("directory read parsed posts")):
            metadata = api.tm_snapshot(False)
            assert metadata["stats"]["nChannels"] == 5 and metadata["items"] == []
        assert [t["catalog"] for t in directory_snapshot["stats"]["teams"]] == ["all", "shown"]
        assert not directory_snapshot["stats"]["teams"][0]["channels"][-1]["checkedAt"]
        assert {p["title"] for p in directory_snapshot["items"]} == {"可搜索的旧帖"}
        visits_after_catalog = directory_visits.copy()
        result = api.tm_crawl()
        assert result["ok"] and result["partial"], result
        assert directory_visits == visits_after_catalog, directory_visits
        snapshot = api.tm_snapshot()
        assert [(t["id"], t["name"]) for t in snapshot["stats"]["teams"]] == [
            ("alpha", '科学 "实验"'), ("beta", '科学 "实验"')
        ]
        assert [c["id"] for c in snapshot["stats"]["teams"][0]["channels"]] == [
            "alpha-general", "alpha-empty", "alpha-last"
        ]
        assert snapshot["stats"]["teams"][0]["channels"][1]["empty"]
        assert snapshot["stats"]["teams"][1]["channels"][1]["error"]
        assert snapshot["stats"]["catalogAt"] == directory_snapshot["stats"]["catalogAt"]
        assert visits == {"alpha-general": 1, "alpha-empty": 1, "alpha-last": 1,
                          "beta-general": 2, "beta-blocked": 2}
        assert {item["title"] for item in snapshot["items"]} == {
            "Alpha 近期记录", "Beta 近期记录", "可搜索的旧帖"
        }
        recent = next(i for i in snapshot["items"] if i["title"] == "Beta 近期记录")
        assert recent["attachments"] == [{"name": "报告.pdf", "url": FILE_BETA}]
        assert len(recent["replies"]) == 5
        assert api.tm_all("旧单页独有")["items"] == []
        assert teams_crawl.all_messages("归档名单文字")[0]["teamId"] == "alpha"

        result = api.tm_crawl(10, False, "id:beta", "id:beta-general")
        assert result["ok"] and visits["beta-general"] == 3, result
        assert "Beta 更新记录" in {item["title"] for item in api.tm_snapshot()["items"]}
        unchanged = teams_crawl.CRAWL_FILE.read_bytes()
        with patch.object(teams_reader, "_get_page", return_value=None):
            assert not api.tm_crawl()["ok"]
        assert teams_crawl.CRAWL_FILE.read_bytes() == unchanged

        with patch.object(teams_crawl.store, "write_json_atomic", return_value=False):
            assert api.tm_crawl()["reason"] == "未能保存 Teams 缓存"
        assert teams_crawl.CRAWL_FILE.read_bytes() == unchanged

        with patch.object(teams_crawl, "CRAWL_FILE", scratch / "teams_cold.json"):
            read_channel = teams_crawl.read_channel
            first_checkpoint = []

            def observe_channel(*args, **kwargs):
                if not first_checkpoint:
                    state = api.tm_crawl_status()
                    assert state["phase"] == "posts" and state["remainingSeconds"] > 0
                    assert state["catalogRevision"] == 2
                    assert api.tm_snapshot(False)["stats"]["nChannels"] == 5
                    first_checkpoint.append(state["phase"])
                return read_channel(*args, **kwargs)

            with patch.object(teams_crawl, "read_channel", side_effect=observe_channel):
                assert api.tm_crawl()["ok"]
            assert first_checkpoint == ["posts"]
    page.close()
    print("[OK] Teams 冷启动先持久化目录，热更新跳过目录，频道重试及归档保护")
    return snapshot


def check_teams_catalog_on_current_markup(browser):
    """Replay the current Teams team cards and in-page channel navigation."""
    page = browser.new_page()
    teams_fixture = {
        "alpha": ("合成课一", "19:course-alpha@thread.tacv2"),
        "beta": ("合成课二", "19:course-beta@thread.tacv2"),
    }
    deep_link_attempts = []

    def channel_tree_row(channel_id, label, selected=False):
        return f"""
        <div role="none">
          <a role="treeitem" aria-level="2" aria-selected="{str(selected).lower()}" href="#"
             onclick="event.preventDefault();selectFixtureChannel(this)">
            <span data-tid="channel-list-item-text-{channel_id}">{label}</span>
          </a>
        </div>
        """

    def reply(route):
        url = urlsplit(route.request.url)
        if not route.request.url.startswith(TEAMS_ORIGIN + "/"):
            route.abort()
            return
        if url.path == "/":
            cards = "".join(f"""
            <div role="group" aria-describedby="team-card-aria-description"
                 aria-label="{name} 5 的团队 {index}"
                 data-tid="{team_id}{'-team-card' if slug == 'alpha' else ''}">
              <div><button data-testid="team-name" onclick="location.href='/v2/current/{slug}'">
                  <span>{name}</span></button><span aria-hidden="true">5 的团队 {index}</span></div>
            </div>
            """ for index, (slug, (name, team_id)) in enumerate(teams_fixture.items(), 1))
            body = f"""
            <main data-tid="app-layout-area--main">
              <section data-tid="teams-grid-view"><div>课堂</div>{cards}</section>
            </main>
            """
        elif url.path.startswith("/v2/current/"):
            slug = url.path.rsplit("/", 1)[-1]
            shown_id = f"19:general-{slug}@thread.tacv2"
            hidden_id = f"19:hidden-{slug}@thread.tacv2"
            shown = channel_tree_row(shown_id, "常规", selected=True)
            hidden = channel_tree_row(hidden_id, "隐藏频道")
            posts = {shown_id: post_markup(f"{slug} 常规帖子"),
                     hidden_id: post_markup(f"{slug} 隐藏帖子")}
            body = f"""
            <button onclick="location.href='/'">所有团队</button>
            <button data-tid="team-context-menu-more-button-{teams_fixture[slug][1]}">团队选项</button>
            <div role="tree">
              <div id="single-team-shown-channels" role="treeitem" aria-expanded="true">已显示的频道</div>
              {shown}
              <div id="single-team-hidden-channels" role="treeitem" aria-expanded="false"
                   onclick="this.setAttribute('aria-expanded','true');
                            setTimeout(() => this.after(document.getElementById('fixture-hidden-row')
                                  .content.cloneNode(true)), 140)">
                隐藏的频道
              </div>
              <template id="fixture-hidden-row">{hidden}</template>
            </div>
            <div data-tid="message-pane-body">
              <div data-tid="channel-pane-runway">{posts[shown_id]}</div>
            </div>
            <script>
            const posts = {json.dumps(posts)};
            function selectFixtureChannel(row) {{
              const tid = row.querySelector('[data-tid^="channel-list-item-text-"]').dataset.tid;
              setTimeout(() => {{
                document.querySelector('a[aria-selected="true"]')?.setAttribute('aria-selected','false');
                row.setAttribute('aria-selected','true');
                document.querySelector('[data-tid="channel-pane-runway"]').innerHTML =
                  posts[tid.slice('channel-list-item-text-'.length)];
              }}, 140);
            }}
            </script>
            """
        else:
            if url.path.startswith("/unexpected-channel-link/"):
                deep_link_attempts.append(url.path)
            route.abort()
            return
        route.fulfill(status=200, content_type="text/html; charset=utf-8",
                      body='<div data-tid="app-bar">Teams</div>' + body)

    page.route("**/*", reply)
    page.goto(TEAMS_ORIGIN + "/")
    adapter = BrowserPage(page)
    with (
        patch.object(teams_crawl, "HOME_URL", TEAMS_ORIGIN + "/"),
        patch.object(teams_crawl, "CHANNEL_URL", TEAMS_ORIGIN + "/unexpected-channel-link/"),
        patch.object(teams_crawl, "CHANNEL_URL_FALLBACK", TEAMS_ORIGIN + "/unexpected-channel-link/"),
    ):
        teams_crawl.clear_cancel()
        directory = teams_crawl.enum_teams_and_channels(
            adapter, lambda _message: None, time.monotonic() + 12, []
        )
        assert [(team["name"], team["id"]) for team in directory] == list(teams_fixture.values()), directory
        for slug, team in zip(teams_fixture, directory):
            assert [(c["id"], c["name"]) for c in team["channels"]] == [
                (f"19:general-{slug}@thread.tacv2", "常规"),
                (f"19:hidden-{slug}@thread.tacv2", "隐藏频道"),
            ], team

        # Enter another team's tree with its own hidden group still collapsed.
        page.goto(TEAMS_ORIGIN + "/v2/current/beta")
        alpha = teams_fixture["alpha"][1]
        hidden_result = teams_crawl.read_channel(
            adapter, "19:hidden-alpha@thread.tacv2", scroll_rounds=1, team_id=alpha
        )
        assert hidden_result["ok"], hidden_result
        assert [post["title"] for post in hidden_result["posts"]] == ["alpha 隐藏帖子"], hidden_result
        assert page.url == TEAMS_ORIGIN + "/v2/current/alpha"

        shown_result = teams_crawl.read_channel(
            adapter, "19:general-alpha@thread.tacv2", scroll_rounds=1, team_id=alpha
        )
        assert shown_result["ok"], shown_result
        assert [post["title"] for post in shown_result["posts"]] == ["alpha 常规帖子"], shown_result
        assert page.url == TEAMS_ORIGIN + "/v2/current/alpha"
        assert not deep_link_attempts, deep_link_attempts

    page.close()
    print("[OK] Teams 当前网页结构的真实团队身份、隐藏频道及侧栏正确读取帖子")


def mock_app(page):
    def reply(route):
        url = urlsplit(route.request.url)
        path = url.path.removeprefix("/")
        if route.request.url.startswith(APP_ORIGIN + "/") and path in {
            "index.html", "app.js", "grade_view.js", "app.css", "vendor/klinecharts.min.js"
        }:
            route.fulfill(status=200, path=ROOT / "web" / path)
        else:
            route.abort()
    page.route("**/*", reply)
    page.goto(APP_ORIGIN + "/index.html")


def check_teams_ui(browser, snapshot):
    page = browser.new_page(viewport={"width": 1240, "height": 800})
    page.set_default_timeout(7000)
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    page.evaluate("""snapshot => {
        for(const team of snapshot.stats.teams){
          for(const channel of team.channels){
            channel.historyComplete = true;
            if(!channel.error) channel.checkedAt = new Date().toISOString();
          }
        }
        TM_AUTO_UPDATE_STARTED = true;  // This fixture covers the manual controls.
        window.mbpkFixtureActions = [];
        window.mbpkLegacySyncCount = 0;
        window.mbpkSnapshotCalls = [];
        window.mbpkSnapshot = snapshot;
        window.mbpkTeamsProgress = {running:true,message:'已读到一个频道'};
        window.pywebview = {api:{
          tm_snapshot: async (includeItems = true) => {
            window.mbpkSnapshotCalls.push(includeItems);
            return {...window.mbpkSnapshot, itemsLoaded:includeItems,
                    items:includeItems ? window.mbpkSnapshot.items : []};
          },
          teams_sync: async () => { window.mbpkLegacySyncCount++; return {ok:false}; },
          tm_crawl: (...args) => new Promise(resolve => {
            window.mbpkFixtureActions.push(args);
            window.mbpkFinishCrawl = resolve;
          }),
          tm_crawl_status: async () => window.mbpkTeamsProgress,
          tm_crawl_cancel: async () => {
            window.mbpkFinishCrawl({ok:true,cancelled:true,nPosts:1});
            return {ok:true};
          },
          teams_download: async (url, name) => {
            window.mbpkFixtureActions.push([url, name]);
            return {ok:true,name,path:'fixture.pdf'};
          }
        }};
        switchTab(4, false);
    }""", snapshot)
    # 等首次目录加载完成再验证悬停。加载后侧栏会用正式目录替换初始画面。
    expect(page.locator(".tmx-channel-card")).to_have_count(5)
    chat = page.get_by_role("button", name="聊天", exact=True)
    expect(chat).to_have_attribute("aria-disabled", "true")
    expect(page.locator("#tmChatTip")).to_be_hidden()
    chat.hover()
    expect(page.get_by_role("tooltip")).to_have_text("私聊暂不开发")
    chat.focus()
    page.keyboard.press("Enter")
    expect(page.locator(".tmx-channel-card")).to_have_count(5)
    assert page.evaluate("window.mbpkFixtureActions") == []
    assert page.evaluate("window.mbpkSnapshotCalls") == [False]

    cards = page.locator(".tmx-channel-card")
    expect(cards.filter(has_text="常规")).to_have_count(2)
    expect(cards.filter(has_text="待读取")).to_contain_text("帖子读取失败")
    expect(cards.filter(has_text="仅在目录底部")).to_contain_text("暂无帖子")
    expect(page.locator(".tmx-notice")).to_contain_text("完整频道清单仍待核对")
    page.locator("#tmCatalogSearch").fill("仅在目录")
    expect(cards).to_have_count(1)
    cards.first.click()
    expect(page.locator(".tmx-view-title")).to_have_text("仅在目录底部")
    page.wait_for_function("window.mbpkSnapshotCalls.length === 2")
    assert page.evaluate("window.mbpkSnapshotCalls") == [False, True]
    page.locator("#tmCatalogHome").click()
    expect(cards).to_have_count(5)
    page.locator("#tmSearchPosts").click()
    page.locator("#tpgKw").fill("归档名单文字")
    expect(page.locator("#page-tm .tm-item")).to_have_count(1)
    expect(page.locator("#page-tm .tm-item")).to_contain_text("可搜索的旧帖")

    alpha_team = page.locator(".tmx-team-link[data-tm='id:alpha']")
    expect(alpha_team.locator(".tmx-nm")).to_have_text('科学 "实验"')
    expect(alpha_team.locator("i")).to_have_text("3")
    alpha_team.click()
    expect(cards).to_have_count(3)
    page.locator(".tmx-channel-link[data-ch='id:alpha-empty']").click()
    expect(page.locator("#page-tm .tm-empty")).to_contain_text("此频道目前没有帖子")
    page.locator(".tmx-team-link[data-tm='id:beta']").click()
    page.locator(".tmx-channel-link[data-ch='id:beta-blocked']").click()
    page.wait_for_function("window.mbpkFixtureActions.length === 1")
    assert page.evaluate("window.mbpkFixtureActions[0]") == [
        10, False, "id:beta", "id:beta-blocked", False
    ]
    page.evaluate("window.mbpkFinishCrawl({ok:false,reason:'页面仍停在另一个频道'})")
    expect(page.locator("#tpgStatus")).to_contain_text("页面仍停在另一个频道")
    expect(page.locator("#page-tm .tmx-notice")).to_contain_text("页面仍停在另一个频道")
    page.locator(".tmx-channel-link[data-ch='id:beta-general']").click()
    expect(page.locator("#page-tm .tm-item")).to_have_count(1)
    expect(page.locator("#page-tm .tm-item")).to_contain_text("Beta 近期记录")
    expect(page.locator("#page-tm .tm-rep.more").first).to_be_hidden()
    page.locator("#page-tm .tm-rmore").click()
    expect(page.locator("#page-tm .tm-rep.more").first).to_be_visible()
    page.locator("#page-tm .tm-detail").click()
    expect(page.locator("#tmDetail")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#tmDetail")).to_be_hidden()
    expect(page.locator("#winmenu.open")).to_have_count(0)

    page.locator("#tpgKw").fill("紫色样本 报告")
    expect(page.locator("#page-tm .tm-item")).to_have_count(1)
    expect(page.locator("#page-tm .tm-item")).to_contain_text("Beta 近期记录")
    expect(page.locator("#page-tm .tm-item mark").first).to_have_text("紫色样本")
    page.locator("#page-tm .tmx-tab[data-view='files']").click()
    expect(page.locator("#page-tm .tmx-frow:not(.tmx-fhead)")).to_have_count(1)
    page.locator("#page-tm .tmx-fdl").click()
    expect(page.locator("#tmDownloadStatus")).to_contain_text("已下载")
    assert page.evaluate("window.mbpkFixtureActions[1]") == [FILE_BETA, "报告.pdf"]

    page.locator("#tpgSync").click()
    expect(page.locator("#tpgStatus")).to_contain_text("已读到一个频道")
    assert page.evaluate("window.mbpkFixtureActions[2]") == [10, False, "id:beta", "id:beta-general", False]
    page.locator("#tmStop").click()
    expect(page.locator("#tpgStatus")).to_contain_text("频道更新已停止")
    expect(page.locator("#tmStop")).to_have_count(0)

    page.set_viewport_size({"width": 520, "height": 760})
    page.locator("#tmCatalogHome").click()
    page.locator("#tpgCatalog").click()
    assert page.evaluate("window.mbpkFixtureActions[3]") == [10, False, "", "", True]
    catalog_filter = page.locator("#tmCatalogSearch")
    catalog_filter.fill("目录")
    catalog_filter.evaluate("(input) => input.setSelectionRange(0,1)")
    page.evaluate("""() => {
        const stats = window.mbpkSnapshot.stats;
        stats.teams[0].channels.push({key:'fixture-late',name:'后台新增目录',nPosts:0});
        stats.nChannels++;
        window.mbpkTeamsProgress = {running:true,phase:'posts',catalogRevision:1,
                                    remainingSeconds:7,message:'正在读取帖子'};
    }""")
    expect(cards.filter(has_text="后台新增目录")).to_be_visible()
    expect(page.locator("#tpgStatus")).to_contain_text("本阶段剩余约 7 秒")
    expect(catalog_filter).to_be_focused()
    assert catalog_filter.evaluate("(input) => [input.selectionStart,input.selectionEnd]") == [0, 1]
    page.evaluate("window.mbpkFinishCrawl({ok:true,nChannels:6,catalogPartial:true})")
    expect(page.locator("#tpgStatus")).to_contain_text("已读到 6 个频道")
    cards.filter(has_text="仅在目录底部").click()
    expect(page.locator(".tmx-view-title")).to_have_text("仅在目录底部")
    expect(page.locator("#tmSelectTeam")).to_be_visible()
    page.locator("#tmSelectTeam").select_option("id:alpha")
    page.locator("#tmSelectChannel").select_option("id:alpha-general")
    expect(page.locator("#page-tm .tmx-crumb")).to_contain_text("常规")
    assert page.evaluate("window.mbpkLegacySyncCount") == 0
    page.close()
    print("[OK] Teams 界面状态、回复、搜索、文件、收取进度、停止及窄窗口")


def check_teams_click_ready(browser):
    page = browser.new_page(viewport={"width": 1240, "height": 800})
    page.set_default_timeout(7000)
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    page.evaluate("""() => {
        const team = {id:'click-team',key:'id:click-team',name:'合成课程',channels:[],
                      error:'未能确认频道清单'};
        const snapshot = {ok:true,source:'crawl',items:[],
            stats:{nTeams:1,nChannels:0,nPosts:0,catalogPartial:true,
                   catalogAt:'2026-11-23 20:00:00',teams:[team]}};
        window.clickReadyActions = [];
        window.pywebview = {api:{
            tm_snapshot: async (includeItems = true) => ({
                ...snapshot, itemsLoaded:includeItems, items:includeItems ? snapshot.items : []
            }),
            tm_crawl: (...args) => new Promise(resolve => {
                window.clickReadyActions.push(args);
                window.clickReadyFinish = resolve;
            }),
            tm_crawl_status: async () => ({running:true,phase:'catalog',message:'正在读目录'})
        }};
        window.clickReadyCatalog = () => {
            team.error = '';
            team.channels = [
                {id:'click-channel', key:'id:click-channel', name:'第一条未归档频道', nPosts:0},
                {id:'empty-channel', key:'id:empty-channel', name:'已确认空频道',
                 nPosts:0, empty:true, historyComplete:true, checkedAt:new Date().toISOString()}
            ];
            snapshot.stats.nChannels = 2;
            window.clickReadyFinish({ok:true,nChannels:2,catalogPartial:true});
        };
        window.clickReadyPosts = () => {
            team.channels[0].nPosts = 1;
            team.channels[0].checkedAt = new Date().toISOString();
            team.channels[0].historyComplete = true;
            snapshot.stats.nPosts = 1;
            snapshot.items = [{teamKey:team.key,channelKey:team.channels[0].key,
                team:team.name,channel:team.channels[0].name,title:'点击卡片后实际呈现的帖子',
                author:'合成教师',text:'合成消息',date:'2026-11-23'}];
            window.clickReadyFinish({ok:true,nPosts:1,historyComplete:true});
        };
    }""")
    tab = page.locator('.tab[data-tab="4"]')
    tab.click()
    page.wait_for_function("window.clickReadyActions.length === 1")
    assert page.evaluate("window.clickReadyActions[0]") == [10, False, "", "", True]
    expect(page.get_by_role("region", name="频道目录")).not_to_contain_text("0 个频道")
    page.evaluate("window.clickReadyCatalog()")

    page.get_by_role("button", name="第一条未归档频道", exact=False).click()
    page.wait_for_function("window.clickReadyActions.length === 2")
    assert page.evaluate("window.clickReadyActions[1]") == [
        30, True, "id:click-team", "id:click-channel", False
    ]
    page.evaluate("window.clickReadyPosts()")
    post = page.locator("#page-tm .tm-item")
    expect(post).to_contain_text("点击卡片后实际呈现的帖子")
    page.locator('.tab[data-tab="0"]').click()
    tab.click()
    expect(post).to_contain_text("点击卡片后实际呈现的帖子")

    page.locator("#tmCatalogHome").click()
    page.get_by_role("button", name="已确认空频道", exact=False).click()
    expect(page.locator("#page-tm .tm-empty")).to_contain_text("此频道目前没有帖子")
    assert page.evaluate("window.clickReadyActions.length") == 2
    page.close()
    print("[OK] Teams 修复空目录、点击频道即加载、重复打开复用归档")


def check_attachment_stream(browser, scratch):
    page = browser.new_page()

    def reply(route):
        url = urlsplit(route.request.url)
        if not route.request.url.startswith(FILES_ORIGIN + "/"):
            route.abort()
        elif url.path == "/":
            route.fulfill(status=200, content_type="text/html", body="<title>Files fixture</title>")
        elif url.path == "/login":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<title>sign in</title>")
        else:
            body = b"alpha" if url.path == "/a" else b"beta!"
            route.fulfill(status=200, content_type="application/pdf",
                          headers={"content-length": str(len(body))}, body=body)
    page.route("**/*", reply)
    page.goto(FILES_ORIGIN + "/")
    adapter = BrowserPage(page)

    class FakeTab:
        def send(self, method, args, **kwargs):
            if method == "Target.createTarget":
                return {"targetId": "fixture-tab"}
            assert method == "Target.closeTarget" and args["targetId"] == "fixture-tab"
            return {}

        def attach(self, target):
            return target

        def close(self):
            pass

    real_safe = teams.safe_url
    with (
        patch.object(teams, "safe_url", side_effect=lambda url, **options:
                     url if url.startswith(FILES_ORIGIN) else real_safe(url, **options)),
        patch.object(readers, "use_embedded", return_value=False),  # 兼容模式独立连接
        patch.object(teams_reader, "_connect", return_value=(None, 1)),
        patch.object(teams_files.cdp, "CDP", return_value=FakeTab()),
        patch.object(teams_files.cdp, "Page", return_value=adapter),
        patch.object(download, "download_root", return_value=scratch),
    ):
        alpha = teams_files.download_attachment(FILES_ORIGIN + "/a", "同名.pdf")
        beta = teams_files.download_attachment(FILES_ORIGIN + "/b", "同名.pdf")
        bad = teams_files.download_attachment(FILES_ORIGIN + "/login", "登录页.pdf")
        assert alpha["ok"] and beta["ok"] and alpha["path"] != beta["path"]
        assert Path(alpha["path"]).read_bytes() == b"alpha"
        assert Path(beta["path"]).read_bytes() == b"beta!"
        assert not bad["ok"] and "登录页面" in bad["error"], bad
        assert not list(scratch.rglob("*.part"))
        assert not teams_files.download_attachment("https://notonedrive.live.com/item", "无效.pdf")["ok"]
    page.close()
    print("[OK] 附件流、同名不同链接、登录页拒绝和临时文件清理")


def check_countdown(browser):
    page = browser.new_page(timezone_id="Asia/Shanghai", viewport={"width": 1240, "height": 800})
    at = datetime(2026, 11, 23, 11, 36, 25, tzinfo=CHINA)
    page.clock.set_fixed_time(at)
    mock_app(page)
    snapshot = {"status": "ok", "tasks": [], "courses": [], "schedule": {
        "ready": True, "updated": TODAY, "periods": [], "lessons": [
            {"subject": "合成化学", "start": TODAY + "T11:40", "end": TODAY + "T12:20", "day": TODAY},
            {"subject": "合成自习", "start": TODAY + "T13:00", "end": TODAY + "T13:40", "day": TODAY},
        ]
    }}
    assert page.evaluate("data => window.__mbTest.setData(data)", snapshot) is None
    page.evaluate("switchTab(1, false)")
    top = page.locator("#page-sch .cdval")
    row = page.locator('#page-sch [data-start$="T11:40"]')
    expect(top).to_have_text("4 分钟后上课")
    expect(row.locator(".sb")).to_have_text("4 分钟后")
    page.clock.set_fixed_time(at + timedelta(seconds=7))
    page.evaluate("tickCountdown()")
    expect(top).to_have_text("3 分钟后上课")
    expect(row.locator(".sb")).to_have_text("3 分钟后")
    page.clock.set_fixed_time(at.replace(minute=39, second=50))
    page.evaluate("tickCountdown()")
    expect(row).to_have_attribute("data-lesson-phase", "soon")
    page.clock.set_fixed_time(at.replace(minute=40, second=0))
    page.evaluate("tickCountdown()")
    expect(page.locator("#page-sch .cbox .ct")).to_have_text("正在上课")
    expect(row.locator(".sb")).to_have_text("进行中")
    page.clock.set_fixed_time(at.replace(hour=12, minute=20, second=0))
    page.evaluate("tickCountdown()")
    expect(row).to_have_attribute("data-lesson-phase", "past")
    expect(page.locator("#page-sch .cbox")).to_contain_text("合成自习")
    page.close()
    print("[OK] 课表两处倒计时同步跨过 4→3 分钟，以及实际开课、下课")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--edge", required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mbpk-teams-") as temp, sync_playwright() as playwright:
        scratch = Path(temp)
        with (
            patch.object(config, "LOG_DIR", scratch / "logs"),
            patch.object(config, "DATA_DIR", scratch),
            patch.object(config, "BROWSER_PROFILE_DIR", scratch / "unused-browser-profile"),
        ):
            try:
                run_browser_checks(playwright, args.edge, scratch)
            finally:
                logging.shutdown()


def run_browser_checks(playwright, edge, scratch):
    browser = playwright.chromium.launch(
        executable_path=edge, args=["--disable-background-networking", "--disable-sync"]
    )
    try:
        snapshot = check_teams_bridge(browser, scratch)
        check_teams_catalog_on_current_markup(browser)
        check_teams_ui(browser, snapshot)
        check_teams_click_ready(browser)
        check_attachment_stream(browser, scratch)
        check_countdown(browser)
    finally:
        browser.close()


if __name__ == "__main__":
    main()

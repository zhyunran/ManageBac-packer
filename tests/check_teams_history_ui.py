"""Isolated Edge regression for automatic history and downloading within a post."""

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_teams_and_schedule import mock_app


def check(page):
    page.set_default_timeout(8000)
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    page.evaluate("""() => {
      const team = {id:'team',key:'id:team',name:'合成团队',catalog:'all',channels:[
        {id:'alpha',key:'id:alpha',name:'第一频道',nPosts:1,historyComplete:false},
        {id:'beta',key:'id:beta',name:'第二频道',nPosts:0,historyComplete:false},
      ]};
      const post = (title, date) => ({
        teamKey:team.key, channelKey:team.channels[0].key, title, date,
        team:team.name, channel:team.channels[0].name, text:title
      });
      const recent = {...post('最近帖子', '2026-11-23'),
        attachments:[{name:'合成讲义.pdf',url:'https://example.invalid/handout.pdf'}]};
      const items = [recent];
      const stats = {nTeams:1,nChannels:2,nPosts:1,teams:[team]};
      const work = {requests:[],priority:[],downloads:[],folderOpens:0,revision:0};
      window.teamsHistoryFixture = work;
      window.pywebview = {api:{
        tm_snapshot: async (includeItems=true) => ({
          ok:true,source:'crawl',itemsLoaded:includeItems,items:includeItems ? items : [],
          stats,archiveRevision:work.revision
        }),
        tm_crawl: (...args) => new Promise(done => {
          work.requests.push(args);
          work.done = done;
        }),
        tm_crawl_status: async () => ({
          running:true,phase:'posts',message:'正在归档',archiveRevision:work.revision
        }),
        tm_crawl_cancel: async () => {
          work.done({ok:true,cancelled:true,nPosts:items.length});
          return {ok:true};
        },
        tm_prioritize: async (...args) => { work.priority.push(args); return {ok:true}; },
        teams_download: (...args) => new Promise(done => {
          work.downloads.push(args);
          work.downloadDone = done;
        }),
        teams_open_attachment_folder: async () => { work.folderOpens++; return {ok:true}; }
      }};
      work.checkpoint = () => {
        items.push(post('早期帖子', '2026-09-08'));
        for(let i=1;i<=120;i++) items.push(post('历史帖子 ' + i, '2026-09-08'));
        items.push(post('学期最早帖子', '2026-09-01'));
        stats.nPosts = team.channels[0].nPosts = items.length;
        work.revision++;
      };
      work.complete = () => {
        team.channels[0].historyComplete = true;
        team.channels[0].checkedAt = new Date().toISOString();
        work.revision++;
        work.done({ok:true,nPosts:items.length,historyComplete:true});
      };
    }""")
    page.locator('.tab[data-tab="4"]').click()
    page.get_by_role("button", name="第一频道", exact=False).click()
    page.wait_for_function("window.teamsHistoryFixture.requests.length === 1")
    assert page.evaluate("window.teamsHistoryFixture.requests[0]") == [30, True, "id:team", "id:alpha", False]
    expect(page.get_by_text("最近帖子", exact=True).first).to_be_visible()
    expect(page.locator(".tmx-notice")).to_contain_text("已归档内容可以继续查看")

    button = page.get_by_role("button", name="下载 合成讲义.pdf", exact=True)
    button.click()
    page.evaluate("window.teamsHistoryFixture.checkpoint()")
    expect(page.get_by_text("早期帖子", exact=True).first).to_be_visible()
    # Automatic loading may remove the button as it scrolls into view.
    for _ in range(2):
        page.locator("#tpgMore").evaluate_all("buttons => buttons[0]?.click()")
    expect(page.get_by_text("学期最早帖子", exact=True).first).to_be_visible()
    expect(page.get_by_role("button", name="正在下载 合成讲义.pdf", exact=True)).to_be_disabled()
    assert page.evaluate("window.teamsHistoryFixture.downloads") == [
        ["https://example.invalid/handout.pdf", "合成讲义.pdf"]
    ]
    page.evaluate("""window.teamsHistoryFixture.downloadDone({
      ok:true,name:'合成讲义.pdf',path:'fixture-attachment.pdf'
    })""")
    expect(page.locator("#tmDownloadStatus")).to_contain_text("已下载")
    page.get_by_role("button", name="打开下载文件夹", exact=True).click()
    assert page.evaluate("window.teamsHistoryFixture.folderOpens") == 1
    assert page.evaluate("window.teamsHistoryFixture.requests.length") == 1

    page.evaluate("window.teamsHistoryFixture.complete()")
    expect(page.locator(".tmx-notice")).to_contain_text("已归档至 Teams 可见历史起点")
    page.wait_for_function("window.teamsHistoryFixture.requests.length === 2")
    assert page.evaluate("window.teamsHistoryFixture.requests[1]") == [30, True, "", "", False]
    page.locator("#tmCatalogHome").click()
    page.get_by_role("button", name="第二频道", exact=False).click()
    page.wait_for_function("window.teamsHistoryFixture.priority.length === 1")
    assert page.evaluate("window.teamsHistoryFixture.priority[0]") == ["id:team", "id:beta"]
    page.locator("#tmStop").click()
    expect(page.locator("#tpgStatus")).to_contain_text("已停止")

    page.locator("#tmCatalogHome").click()
    page.get_by_role("button", name="第一频道", exact=False).click()
    expect(page.get_by_text("早期帖子", exact=True).first).to_be_visible()
    assert page.evaluate("window.teamsHistoryFixture.requests.length") == 2
    expect(page.get_by_role("button", name="聊天", exact=True)).to_have_attribute("aria-disabled", "true")


def check_incremental(page):
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    page.evaluate("""() => {
      const channel = {id:'one',key:'id:one',name:'已归档频道',nPosts:7,
        historyComplete:true,checkedAt:'2000-01-02T09:00:00+08:00'};
      const team = {id:'team',key:'id:team',name:'合成团队',catalog:'all',channels:[channel]};
      const stats = {nTeams:1,nChannels:1,nPosts:7,teams:[team]};
      window.incrementalRequests = [];
      window.pywebview = {api:{
        tm_snapshot: async () => ({ok:true,source:'crawl',items:[],stats}),
        tm_crawl: async (...args) => {
          window.incrementalRequests.push(args);
          return {ok:true,nPosts:7};
        }
      }};
    }""")
    page.locator('.tab[data-tab="4"]').click()
    expect(page.get_by_role("button", name="已归档频道", exact=False)).to_be_visible()
    page.wait_for_function("window.incrementalRequests.length === 1")
    assert page.evaluate("window.incrementalRequests[0]") == [10, False, "", "", False]


def check_connection_retry(page):
    page.clock.install()
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    page.evaluate("""() => {
      const scope = {id:'main', key:'id:main', name:'合成频道', nPosts:1,
        historyComplete:true, checkedAt:new Date().toISOString()};
      const team = {id:'team', key:'id:team', name:'合成团队', catalog:'all', channels:[scope]};
      const fixture = {calls:0, replies:[], aborted:0};
      window.connectionFixture = fixture;
      window.pywebview = {api:{
        tm_snapshot: async (includeItems) => ({ok:true, source:'crawl', itemsLoaded:includeItems,
          stats:{nTeams:1, nChannels:1, nPosts:1, teams:[team]},
          items:includeItems ? [{teamKey:team.key, channelKey:scope.key,
            team:team.name, channel:scope.name, title:'本地归档帖子', date:'2026-11-23'}] : []}),
        tm_crawl: async () => { fixture.calls++; return fixture.replies.shift(); },
        tm_crawl_cancel: async () => { fixture.aborted++; return {ok:true}; },
        tm_crawl_status: async () => ({running:false})
      }};
    }""")
    page.locator('.tab[data-tab="4"]').click()
    page.get_by_role("button", name="合成频道", exact=False).click()
    update = page.locator("#tpgSync")
    status = page.locator("#tpgStatus")
    cached = page.get_by_text("本地归档帖子", exact=True)
    expect(cached).to_be_visible()

    timeout = {"ok": False, "retryable_connect": True, "reason": "Teams 页面未就绪"}
    success = {"ok": True, "nPosts": 1}
    page.evaluate("results => { connectionFixture.replies = results; }", [timeout, success])
    update.click()
    expect(status).to_contain_text("自动重试一次")
    expect(cached).to_be_visible()
    assert page.evaluate("connectionFixture.calls") == 1
    page.clock.fast_forward(2000)
    expect(status).to_contain_text("频道更新完成")
    assert page.evaluate("connectionFixture.calls") == 2

    page.evaluate("results => { connectionFixture.replies = results; }", [timeout, success])
    update.click()
    expect(status).to_contain_text("自动重试一次")
    page.locator("#tmStop").click()
    expect(status).to_contain_text("已停止")
    page.clock.fast_forward(2000)
    assert page.evaluate("[connectionFixture.calls, connectionFixture.aborted]") == [3, 0]

    page.evaluate("results => { connectionFixture.replies = results; }", [timeout, timeout, success])
    update.click()
    expect(status).to_contain_text("自动重试一次")
    page.clock.fast_forward(2000)
    expect(status).to_contain_text("Teams 页面未就绪")
    page.clock.fast_forward(2000)
    assert page.evaluate("connectionFixture.calls") == 5

    page.evaluate("results => { connectionFixture.replies = results; }", [
        {"ok": False, "need_login": True, "reason": "请登录 Teams"}, success,
    ])
    update.click()
    expect(status).to_contain_text("请登录 Teams")
    page.clock.fast_forward(2000)
    assert page.evaluate("connectionFixture.calls") == 6
    expect(cached).to_be_visible()


def check_snapshot_coalescing(page):
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    state = {"revision": 0, "hold": False}
    snapshots = []
    in_flight = []
    channel = {"id": "main", "key": "id:main", "name": "合成频道", "nPosts": 1,
               "checkedAt": datetime.now(timezone.utc).isoformat(), "historyComplete": True}
    team = {"id": "team", "key": "id:team", "name": "合成团队", "channels": [channel]}
    posts = [{"teamKey": team["key"], "channelKey": channel["key"], "title": "已有帖子",
              "date": "2026-11-23"}]

    def fixture(route):
        assert route.request.headers.get("x-mbpk-teams-token") == "fixture-token"
        url = urlsplit(route.request.url)
        if url.path.endswith("/status"):
            route.fulfill(json={"running": True, "phase": "posts", "archiveRevision": state["revision"]})
            return
        include_items = url.query == "items=1"
        revision = state["revision"]
        snapshots.append((revision, include_items))
        snapshot = {"ok": True, "source": "crawl", "itemsLoaded": include_items,
                    "archiveRevision": revision, "catalogRevision": 0,
                    "stats": {"nTeams": 1, "nChannels": 1, "nPosts": len(posts), "teams": [team]},
                    "items": list(posts) if include_items else []}
        if state["hold"] and include_items:
            in_flight.append((route, snapshot))
        else:
            route.fulfill(json=snapshot)

    def await_held_snapshot():
        for _ in range(60):
            if in_flight:
                return
            page.wait_for_timeout(50)
        raise AssertionError(f"No held request: {snapshots}")

    page.route("**/_tm/**", fixture)
    page.evaluate("""() => {
      window.pywebview = {api:{
        tm_read_token:async () => ({ok:true,token:'fixture-token'}),
        tm_crawl:() => new Promise(done => { window.snapshotCrawlDone = done; })
      }};
    }""")
    page.locator('.tab[data-tab="4"]').click()
    page.get_by_role("button", name="合成频道", exact=False).click()
    expect(page.get_by_text("已有帖子", exact=True)).to_be_visible()
    page.evaluate("() => { void tmRun(); }")

    state.update(revision=1, hold=True)
    await_held_snapshot()
    state["revision"] = 2
    page.wait_for_timeout(1250)
    assert len(in_flight) == 1, snapshots
    in_flight.pop()[0].fulfill(status=503, json={})
    page.wait_for_function("TM_ACTIVE_LOAD === null")
    assert page.evaluate("TM_ITEMS_ARCHIVE_REVISION") == 0

    # A failed response keeps the revision pending. Retry holds one full request.
    await_held_snapshot()
    assert len(in_flight) == 1, snapshots
    page.evaluate("() => { void tmLoad(true); void tmLoad(true); switchTab(0, false); }")
    route, snapshot = in_flight.pop()
    route.fulfill(json=snapshot)
    page.wait_for_function("TM_ACTIVE_LOAD === null")
    assert snapshots.count((2, True)) == 1, snapshots
    assert snapshots.count((2, False)) == 1, snapshots

    # Hidden checkpoints load metadata only. Reentering trades stale cache for one full request.
    state.update(revision=3, hold=False)
    posts.append({"teamKey": team["key"], "channelKey": channel["key"],
                  "title": "最新检查点", "date": "2026-11-24"})
    page.wait_for_function("TM_ARCHIVE_REVISION === 3")
    assert (3, True) not in snapshots, snapshots
    page.locator('.tab[data-tab="4"]').click()
    expect(page.get_by_text("最新检查点", exact=True)).to_be_visible()
    assert snapshots.count((3, True)) == 1, snapshots
    page.evaluate("window.snapshotCrawlDone({ok:true,nPosts:2})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--edge", default=r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    args = parser.parse_args()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.edge, headless=True)
        try:
            check(browser.new_page(viewport={"width": 1240, "height": 800}))
            check_incremental(browser.new_page(viewport={"width": 1240, "height": 800}))
            check_connection_retry(browser.new_page(viewport={"width": 1240, "height": 800}))
            check_snapshot_coalescing(browser.new_page(viewport={"width": 1240, "height": 800}))
        finally:
            browser.close()
    print("[OK] Teams 旧帖增量呈现、归档中下载、全量优先级、增量更新、超时重试与取消及快照单飞")

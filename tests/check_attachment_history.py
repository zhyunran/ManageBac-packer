"""Offline regression for files attached to Teams posts."""

import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import browser as readers, cleanup, crashlog, download, opener, teams_crawl, teams_files, teams_reader

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_teams_and_schedule import BrowserPage, mock_app


ORIGIN = "https://fixtures.sharepoint.com"
DIRECT = ORIGIN + "/sites/fixture/reading.pdf"
SHARE = ORIGIN + "/:w:/g/example"
PREVIEW = ORIGIN + "/_layouts/15/onedrive.aspx?id=%2Fsites%2Ffixture%2Ffile.docx"
LANDING = ORIGIN + "/sites/fixture/"
LOGIN = "https://login.microsoftonline.com/fixture"
FILE_BYTES = b"synthetic office attachment"


def post_files(page):
    page.set_content(f"""
      <div data-tid="message-pane-body">
        <div data-tid="channel-pane-runway">
          <div>
            <div data-tid="channel-pane-message">
              <h2>A post with files</h2>
              <p><a href="{DIRECT}">Reading.pdf</a></p>
              <p><a href="{ORIGIN}/faq.aspx">FAQ</a></p>
              <p><a href="{DIRECT}?access_token=synthetic">Sensitive.pdf</a></p>
              <p><a href="{ORIGIN}/:f:/g/folder">A folder</a></p>
              <p><a href="https://example.net/elsewhere.pdf">Third party.pdf</a></p>
              <div data-tid="file-attachment-grid">
                <div aria-label="Handout.docx&#10;{SHARE}"></div>
              </div>
            </div>
            <div data-tid="file-card">
              <button data-file-url="{ORIGIN}/sites/fixture/reply.csv" title="Reply.csv">File</button>
            </div>
            <div data-tid="file-attachment-grid">
              <div data-tid="file-preview-root">
                <div id="native-card" role="button" data-tid="file-chiclet-Rendered 中.pdf"
                     title="Rendered 中.pdf">Rendered 中.pdf</div>
                <div id="ambiguous-card" role="button" data-tid="file-chiclet-Ambiguous.pdf"
                     title="Ambiguous.pdf">Ambiguous.pdf</div>
              </div>
            </div>
          </div>
          <div><div data-tid="channel-pane-message">
            <h2>A different post</h2><p><a href="{ORIGIN}/sites/fixture/other.zip">Other.zip</a></p>
            <div data-tid="file-attachment-grid">
              <div tabindex="0" data-is-focusable="true" style="height:24px"></div>
            </div>
          </div></div>
        </div>
      </div>""")
    page.evaluate("""(origin) => {
      document.getElementById('native-card').__reactProps$fixture = {atpSharepointData: [
        {URL: origin + '/sites/fixture/Rendered%20%E4%B8%AD.pdf', Xsdata: 'ignored'},
        {URL: origin + '/sites/fixture/Unrelated.pdf'},
        {URL: origin + '/sites/fixture/Rendered%20%E4%B8%AD.pdf?access_token=synthetic'},
      ]};
      document.getElementById('ambiguous-card').__reactProps$fixture = {atpSharepointData: [
        {URL: origin + '/sites/alpha/Ambiguous.pdf'},
        {URL: origin + '/sites/beta/Ambiguous.pdf'},
      ]};
    }""", ORIGIN)
    screen = BrowserPage(page).eval(teams_crawl.JS_READ)
    assert screen["ok"] and len(screen["posts"]) == 2, screen
    assert screen["pendingFiles"]
    first, second = [teams_crawl._read_post_attachments(post["attachments"])
                     for post in screen["posts"]]
    assert {file["name"] for file in first} == {"Reading.pdf", "Handout.docx", "Reply.csv", "Rendered 中.pdf"}
    assert {"name": "Rendered 中.pdf", "url": ORIGIN + "/sites/fixture/Rendered%20%E4%B8%AD.pdf"} in first
    assert [file["name"] for file in second] == ["Other.zip"]


def download_file(page, scratch):
    requests = []

    def route_request(route):
        path = urlsplit(route.request.url)
        if path.netloc != "fixtures.sharepoint.com":
            route.abort()
            return
        requests.append((path.path, route.request.is_navigation_request()))
        if path.path == "/:w:/g/example" and route.request.is_navigation_request():
            route.fulfill(body=f"<script>location.replace({json.dumps(PREVIEW)})</script>",
                          content_type="text/html")
        elif path.path == "/_layouts/15/download.aspx" and parse_qs(path.query).get("id"):
            route.fulfill(body=FILE_BYTES, content_type="application/octet-stream")
        else:
            route.fulfill(body="<title>SharePoint preview</title>", content_type="text/html")

    page.route("**/*", route_request)
    adapter = BrowserPage(page)

    class FixtureBrowser:
        def __init__(self):
            self.closed = False
            self.closed_tab = False

        def send(self, method, args, **kwargs):
            if method == "Target.createTarget":
                assert args == {"url": "about:blank", "background": True}
                return {"targetId": "test-attachment"}
            assert method == "Target.closeTarget" and args == {"targetId": "test-attachment"}
            self.closed_tab = True
            return {}

        def attach(self, target):
            return target

        def close(self):
            self.closed = True

    browser = FixtureBrowser()
    with (
        patch.object(readers, "use_embedded", return_value=False),  # 兼容模式独立连接
        patch.object(teams_files.edge, "read_devtools_port", return_value=2345),
        patch.object(teams_files.cdp, "CDP", return_value=browser) as connect,
        patch.object(teams_files.cdp, "Page", return_value=adapter),
        patch.object(teams_reader, "_connect", side_effect=AssertionError("Crawler socket was touched")),
        patch.object(download, "download_root", return_value=scratch),
    ):
        result = teams_files.download_attachment(SHARE, "Handout.docx")
    assert result["ok"], result
    assert connect.call_args.args == (2345,)
    assert browser.closed_tab and browser.closed
    file = Path(result["path"])
    assert file.parent == scratch / "Teams 附件" and file.suffix == ".docx"
    assert Path(result["folder"]) == file.parent
    assert file.read_bytes() == FILE_BYTES and result["size"] == len(FILE_BYTES)
    assert not list(scratch.rglob("*.part"))
    assert ("/:w:/g/example", True) in requests
    assert ("/_layouts/15/download.aspx", False) in requests


def login_gate(browser):
    page = browser.new_page()

    def route_request(route):
        host = urlsplit(route.request.url).hostname
        if host in {"login.microsoftonline.com", "example.net"}:
            route.fulfill(body='<input type="email" aria-label="Email">', content_type="text/html")
        else:
            route.abort()

    page.route("**/*", route_request)
    page.goto(LOGIN)
    adapter = BrowserPage(page)
    result = teams_files._sharepoint_auth_gate(adapter, DIRECT)
    assert result["login_url"] == LANDING and not result["ok"], result
    assert LOGIN not in str(result)
    page.locator("input").evaluate("(input) => { input.hidden = true; }")
    assert teams_files._sharepoint_auth_gate(adapter, DIRECT) is None
    page.goto("https://example.net/fixture")
    assert teams_files._sharepoint_auth_gate(adapter, DIRECT) is None
    page.close()

    with (
        patch.object(crashlog, "install"),
        patch.object(crashlog, "begin_run"),
        patch.object(cleanup, "prune_temp_extract"),
    ):
        from widget import Api
    api = Api.__new__(Api)
    with patch.object(opener, "open_in_own_profile", return_value={"ok": True}) as launch:
        assert not api.teams_open_attachment_site(LOGIN)["ok"]
        assert not api.teams_open_attachment_site(DIRECT)["ok"]
        assert not api.teams_open_attachment_site(LANDING + "?access_token=synthetic")["ok"]
        assert api.teams_open_attachment_site(LANDING)["ok"]
        launch.assert_called_once_with(LANDING, reuse=True)
    return result


def login_action(browser, confirmed_gate):
    page = browser.new_page()
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    page.evaluate("""({gate, file}) => {
        const c = {id:'channel', key:'id:channel', name:'有附件的频道',
                   nPosts:1, historyComplete:true, checkedAt:new Date().toISOString()};
        const t = {id:'team', key:'id:team', name:'合成团队',channels:[c]};
        const items = [{teamKey:t.key, channelKey:c.key, title:'合成帖子',
                        date:'2026-11-23', attachments:[{name:'Reading.pdf', url:file}]}];
        window.loginActions = [];
        window.pywebview = {api:{
          tm_snapshot: async (withItems=true) => ({ok:true, source:'crawl',
            stats:{nTeams:1, nChannels:1, nPosts:1, teams:[t]},
            itemsLoaded:withItems, items:withItems ? items : []}),
          teams_download: async () => window.confirmedGate ? gate : {ok:false,error:'HTTP 403'},
          teams_open_attachment_site: async (site) => {
            window.loginActions.push(site);
            return {ok:true};
          }
        }};
        TM_AUTO_UPDATE_STARTED = true;
        switchTab(4, false);
    }""", {"gate": confirmed_gate, "file": DIRECT})
    page.get_by_role("button", name="有附件的频道", exact=False).click()
    download_button = page.get_by_role("button", name="下载 Reading.pdf", exact=True)
    login_button = page.get_by_role("button", name="在组件浏览器登录附件站点")
    download_button.click()
    expect(page.locator("#tmDownloadStatus")).to_contain_text("HTTP 403")
    expect(login_button).to_have_count(0)
    page.evaluate("window.confirmedGate = true")
    download_button.click()
    expect(login_button).to_be_visible()
    assert page.evaluate("window.loginActions") == []
    login_button.click()
    expect(page.locator("#tmDownloadStatus")).to_contain_text("登录后再次点击下载")
    assert page.evaluate("window.loginActions") == [LANDING]
    page.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--edge", required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="mbpk-teams-attachment-") as directory, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.edge, args=["--disable-background-networking"])
        page = browser.new_page()
        post_files(page)
        download_file(page, Path(directory))
        login_action(browser, login_gate(browser))
        browser.close()
    print("[OK] Teams 帖子附件识别、预览落盘、浏览器会话隔离及手动 SharePoint 登录入口")


if __name__ == "__main__":
    main()

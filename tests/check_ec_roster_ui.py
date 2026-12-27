"""Isolated Teams EC search, coverage, and attachment actions."""

import argparse
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_teams_and_schedule import mock_app


def activate(locator):
    locator.evaluate("button => button.click()")


def check(page):
    page.set_default_timeout(8000)
    page.add_init_script("localStorage.setItem('mb.tour.done', '1')")
    mock_app(page)
    page.evaluate("""() => {
      const channel = (id, name) => ({id, name, key:'id:'+id, nPosts:1,
        historyComplete:true, checkedAt:new Date().toISOString()});
      const roster = channel('roster', 'ENGLISH CORNER ROSTER');
      const general = channel('general', 'English Corner Discussion');
      const stats = {nTeams:1,nChannels:2,nPosts:2,
        teams:[{id:'team',key:'id:team',name:'合成团队',catalog:'all',channels:[roster,general]}]};
      const hit = {name:'Roster.pdf',url:'https://fixture.sharepoint.com/sites/roster/match.pdf',
        date:'2021-09-25',page:2,snippet:'Roster: Ava Stone'};
      const login = 'https://fixture.sharepoint.com/sites/roster/';
      const other = {name:'Roster.pdf',url:'https://fixture.sharepoint.com/sites/roster/unmatched.pdf'};
      const posts = [{teamKey:'id:team',channelKey:roster.key,title:'名册归档贴',
        date:'2021-09-25', attachments:[hit, other]},
        {teamKey:'id:team',channelKey:general.key,title:'普通频道帖子',date:'2021-09-25'}];
      const work = {statusCalls:0, starts:[], cancels:[], searches:[], opens:[], downloads:[], logins:[]};
      let current = {total:4,indexed:0,partial:0,failed:0,blocked:0,pending:4,running:false,processed:0};
      window.ecFixture = work;
      work.finish = next => {
        current = {...current,...next,running:false};
        work.finishIndex({ok:true});
      };
      window.pywebview = {api:{
        tm_snapshot: async items => ({ok:true,source:'crawl',stats,itemsLoaded:items,items:items ? posts : []}),
        ec_pdf_status: async (team, channel) => {
          if(team!=='id:team' || channel!==roster.key) throw Error('Wrong EC scope');
          work.statusCalls++;
          return {ok:true,...current};
        },
        ec_pdf_index: (...args) => new Promise(resolve=>{
          work.starts.push(args);
          current = {...current,running:true};
          work.finishIndex=resolve;
        }),
        ec_pdf_cancel: async (...args) => {work.cancels.push(args);return {ok:true};},
        ec_pdf_search: async (team, channel, query)=>{
          work.searches.push([team,channel,query]);
          return {ok:true,results:query.toLowerCase()==='ava stone' && current.indexed ? [hit] : []};
        },
        open_url: async url=>{work.opens.push(url);return {ok:true};},
        teams_download: async (...args)=>{work.downloads.push(args);return {ok:true};},
        teams_open_attachment_site: async url=>{work.logins.push(url);return {ok:true};}
      }};
      work.login = login;
      work.hit = hit;
    }""")
    activate(page.locator('.tab[data-tab="4"]'))
    roster_card = page.get_by_role("button", name="ENGLISH CORNER ROSTER", exact=False)
    activate(roster_card)
    activate(page.get_by_role("button", name="名单搜索", exact=True))
    expect(page.locator("#tmEcCoverage")).to_contain_text("正在索引")
    page.wait_for_function("window.ecFixture.statusCalls > 1")
    assert page.evaluate("window.ecFixture.starts") == [["id:team", "id:roster"]]

    activate(page.get_by_role("button", name="停止索引", exact=True))
    assert page.evaluate("window.ecFixture.cancels") == [["id:team", "id:roster"]]
    page.evaluate("""window.ecFixture.finish({indexed:1,partial:1,failed:1,blocked:1,pending:0,
      processed:4,login_url:window.ecFixture.login})""")
    coverage = page.locator("#tmEcCoverage")
    expect(coverage).to_contain_text("已完整索引 1/4 份 PDF")
    for status in ("1 份部分可搜", "1 份读取失败", "1 份访问受限"):
        expect(coverage).to_contain_text(status)

    query = page.get_by_role("textbox", name="搜索 PDF 名单中的名字")
    hits = page.locator("#tmEcResults")
    for name in ("ava stone", "AvA StOnE"):
        query.fill(name)
        expect(hits).to_contain_text("找到 1 条匹配")
        expect(hits).to_contain_text("第 2 页")
        expect(hits.locator("article")).to_have_count(1)
        expect(hits.locator("[data-ec-original]")).to_have_attribute(
            "data-ec-original", "https://fixture.sharepoint.com/sites/roster/match.pdf"
        )
    assert page.evaluate("window.ecFixture.searches.slice(-2)") == [
        ["id:team", "id:roster", "ava stone"], ["id:team", "id:roster", "AvA StOnE"]
    ]
    activate(page.get_by_role("button", name="打开原 PDF", exact=True))
    activate(page.get_by_role("button", name="下载 Roster.pdf", exact=True))
    assert page.evaluate("window.ecFixture.opens") == [
        "https://fixture.sharepoint.com/sites/roster/match.pdf"
    ]
    assert page.evaluate("window.ecFixture.downloads") == [
        ["https://fixture.sharepoint.com/sites/roster/match.pdf", "Roster.pdf"]
    ]
    activate(page.get_by_role("button", name="在组件浏览器登录附件站点", exact=True))
    assert page.evaluate("window.ecFixture.logins") == ["https://fixture.sharepoint.com/sites/roster/"]

    query.fill("Unknown name")
    expect(hits).to_contain_text("仍有 PDF 未完整索引")
    activate(page.get_by_role("button", name="更新 PDF 索引", exact=True))
    page.evaluate("""window.ecFixture.finish({indexed:4,partial:0,failed:0,blocked:0,pending:0,
      login_url:''})""")
    expect(coverage).to_contain_text("已完整索引 4/4 份 PDF")
    expect(hits).to_have_text("已索引的 PDF 中未找到这个名字。")

    activate(page.locator("#tmCatalogHome"))
    activate(page.get_by_role("button", name="English Corner Discussion", exact=False))
    expect(page.get_by_role("button", name="名单搜索", exact=True)).to_have_count(0)
    expect(page.get_by_text("普通频道帖子", exact=True).first).to_be_visible()
    assert len(page.evaluate("window.ecFixture.starts")) == 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--edge", default=r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.edge, headless=True)
        try:
            check(browser.new_page(viewport={"width": 1240, "height": 800}))
        finally:
            browser.close()
    print("[OK] EC 名单搜索范围、索引覆盖、大小写、原 PDF 与授权入口")

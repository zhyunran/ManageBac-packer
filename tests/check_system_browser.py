"""Verify system dispatch, compatibility settings and the desktop UI without changing defaults."""
import argparse
import os
import sys
import threading
from pathlib import Path
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from playwright.sync_api import sync_playwright, expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import browser, config, system_browser, opener, cdp, edge, crashlog, cleanup, teams_reader
from check_teams_and_schedule import mock_app

with (patch.object(crashlog, "install"), patch.object(crashlog, "begin_run"),
      patch.object(cleanup, "prune_temp_extract")):
    import widget


SCHOOL = "https://example.managebac.com/student/classes/42/core_tasks/"
TEAMS = "https://teams.cloud.microsoft/"
SHARE = "https://files.sharepoint.com/sites/a/Unit%201/handout.pdf"


def check_external():
    api = widget.Api.__new__(widget.Api)
    sent = []
    allowed = [
        SCHOOL+"1", "https://example.managebac.cn/student/classes/22/files/folder/3",
        "https://www.seiue.com/", TEAMS, SHARE, "https://teams.microsoft.com/l/message/19:example/30",
        "https://github.com/zhyunran/ManageBac-packer/issues",
        "https://github.com/zhyunran/ManageBac-packer/releases",
        "https://campus.sharepoint.cn/sites/sample/EC/名字.pdf", widget.WEBVIEW2_URL,
    ]
    blocked = [
        "file:///example.txt", "javascript:void(0)", "microsoft-edge:https://example.managebac.com/",
        "https://files.sharepoint.com.example.net/sample.pdf",
        "https://u:p@files.sharepoint.com/sites/test/", "https://teams.microsoft.com:9443/x",
        SHARE+"?sig=sample", SHARE+"#access_token=example", TEAMS+"?code=sample",
        "https://github.com/zhyunran/ManageBac-packer/issues/new",
        "https://github.com/another/product/releases", SCHOOL+"1/delete", SCHOOL+"1/submit",
        "https://", "http:/missing-host", "https://example.managebac.com\\invalid", "https://example.managebac.com/\n",
    ]
    # An unknown default browser, stale setting, empty inventory, or a running headless
    # instance must have zero influence on which program Windows chooses.
    with (patch.object(os, "startfile", side_effect=lambda uri, verb: sent.append((uri,verb))),
          patch.object(browser, "installed", side_effect=AssertionError("inventory read for a link")),
          patch.object(browser, "find", side_effect=AssertionError("program chosen by MBPK")),
          patch.object(opener, "open_in_own_profile", side_effect=AssertionError("login profile used")),
          patch.object(edge, "launch_edge", side_effect=AssertionError("compatibility browser started")),
          patch.object(cdp, "launch", side_effect=AssertionError("reader started")),
          patch.object(system_browser, "_association", side_effect=AssertionError("label needed to launch"))):
        for i,url in enumerate(allowed):
            with patch.object(config, "BROWSER", ["edge","chrome","brave","auto","unavailable"][i%5]):
                result=api.open_url(url)
                assert result["ok"] and result["how"]=="system" and not result.get("fallback"), result
        for url in blocked:
            result=api.open_url(url)
            assert not result["ok"] and result.get("blocked"), result
        assert sent==[(url,"open") for url in allowed], sent
    print(f"PASS {len(allowed)} system routes, {len(blocked)} refused, independent of all reader choices")

    with patch.object(os, "startfile", return_value=None) as launch:
        responses = [api.open_url(SCHOOL+"11") for _ in range(15)]
        assert launch.call_count==1 and sum(bool(x.get("duplicate")) for x in responses)==14
        assert api.open_url(SCHOOL+"12")["ok"] and launch.call_count==2
    with patch.object(os,"startfile",side_effect=[OSError("association unavailable"),None]) as launch:
        failed=api.open_url(SCHOOL+"13")
        assert not failed["ok"] and "默认浏览器" in failed["error"]
        assert api.open_url(SCHOOL+"13")["ok"] and launch.call_count==2
    entered, release=threading.Event(),threading.Event()

    def wait(*_):
        entered.set()
        release.wait(3)

    with patch.object(os,"startfile",side_effect=wait) as launch, ThreadPoolExecutor(10) as pool:
        first=pool.submit(api.open_url,SCHOOL+"14")
        try:
            assert entered.wait(3)
            assert api.open_progress()["running"]
            other=list(pool.map(api.open_url,[SCHOOL+"14"]*10))
            assert all(r.get("busy") for r in other) and launch.call_count==1
        finally:
            release.set()
        assert first.result()["ok"] and not api.open_progress()["running"]
    print("PASS immediate and simultaneous clicks, different links, failed dispatch and retry")


def check_associations():
    api=widget.Api.__new__(widget.Api)
    state={"https":"Firefox","http":"Firefox"}
    with (patch.object(system_browser,"_association",side_effect=lambda scheme,_:state.get(scheme,"")),
          patch.object(browser,"installed",return_value=[]),
          patch.object(config,"BROWSER","auto"),
          patch.object(config,"LEGACY_BROWSER","edge")):
        assert api.browser_get()["system"]==state
        state.update(https="Third party browser",http="Firefox")
        assert api.browser_get()["system"]==state
        state.clear()
        assert api.browser_get()["system"]=={"https":"","http":""}
        assert api.browser_get()["active"]=="内置窗口"
    with (patch.object(browser,"installed",side_effect=AssertionError("browser inventory")),
          patch.object(browser,"_candidates_for",side_effect=AssertionError("brand selection")),
          patch.object(system_browser,"_association",side_effect=AssertionError("association for reader"))):
        for option in ("auto", "default", "embedded"):
            with patch.object(config,"BROWSER",option):
                assert browser.find() is None and browser.use_embedded()
                assert edge.find_edge() is None and cdp.find_edge() is None
    print("PASS live per-protocol labels, no brand fallback, no installed external browser")


def check_frontend(exe):
    with sync_playwright() as pw:
        engine=pw.chromium.launch(executable_path=str(exe), headless=True,
                                  args=["--disable-background-networking", "--disable-sync"])
        page=engine.new_page(viewport={"width":450,"height":750})
        page.set_default_timeout(6000)
        errors=[]
        page.on("pageerror",lambda exc:errors.append(str(exc)))
        page.add_init_script("localStorage.setItem('mb.tour.done','1')")
        mock_app(page)
        page.evaluate("""()=>{
          const work=window.proof={urls:[],logins:0,system:{http:'Firefox',https:'Firefox'},reader:'auto'};
          window.pywebview={api:{
            browser_get:async()=>({ok:true,system:work.system,installed:[{name:'Legacy',key:'compat'}],
              active:work.reader==='auto'?'内置窗口':'Legacy',browser:work.reader,legacy:'compat'}),
            browser_set:async key=>{work.reader=key;return {ok:true}},
            open_url:async url=>{work.urls.push(url); return work.fail?{ok:false,error:'请检查默认浏览器'}:
              {ok:true,how:'system',elapsed:0.1}},
            teams_open:async()=>{work.logins++;return {ok:true}},
            autostart_status:async()=>({supported:true,installed:false})
          }};
          openSettings();
        }""")
        expect(page.locator("#setBrowserVal")).to_contain_text("Firefox")
        assert "Legacy" not in page.locator("#setBrowserVal").inner_text()
        page.evaluate("""()=>{
          proof.system={http:"Custom Browser",https:"Firefox"};
          window.dispatchEvent(new Event('focus'));
        }""")
        expect(page.locator("#setBrowserDesc")).to_contain_text("Custom Browser")
        expect(page.locator("#setBrowserDesc")).to_contain_text("Firefox")
        page.evaluate("document.querySelector('#setReaderOptions').open = true")
        page.locator('[data-bk="compat"]').evaluate("(el)=>el.click()")
        expect(page.locator("#setReaderVal")).to_have_text("Legacy")
        assert page.evaluate("proof.reader")== "compat"
        page.evaluate("""()=>{
          proof.system={http:"New default",https:"New default"};
          window.dispatchEvent(new Event("focus"));
        }""")
        expect(page.locator("#setBrowserVal")).to_contain_text("New default")
        for width,height in [(340,510),(450,755),(1200,750)]:
            page.set_viewport_size({"width":width,"height":height})
            assert page.locator("#setBrowserRow").evaluate("el=>el.scrollWidth<=el.clientWidth+1")
        page.evaluate("""()=>{
          closeSettings();
          document.querySelector('#hpIssue').click();
        }""")
        page.wait_for_function("!OPEN_BUSY")
        assert page.evaluate("proof.urls.at(-1)").endswith("/issues")
        page.evaluate("""()=>{
          document.querySelector('#hpRel').click();
        }""")
        page.wait_for_function("!OPEN_BUSY")
        assert page.evaluate("proof.urls.at(-1)").endswith("/releases")
        page.evaluate("tmRenderPage()")
        page.locator("#tpgOpen").evaluate("(el)=>el.click()")
        page.wait_for_function("!OPEN_BUSY")
        assert page.evaluate("proof.urls.at(-1)")==TEAMS and page.evaluate("proof.logins")==0
        page.locator("#tpgLogin").evaluate("(el)=>el.click()")
        page.wait_for_function("proof.logins===1 && !tmPageAction._busy")
        assert page.evaluate("proof.urls.length")==3
        assert "私聊暂不开发" in page.locator("#tmChatTip").text_content()
        page.evaluate("proof.fail=true;openURL('https://teams.cloud.microsoft/')")
        expect(page.locator("#opendlg")).to_contain_text("请检查默认浏览器")
        page.evaluate("proof.fail=false;document.querySelector('#odRetry').click()")
        page.wait_for_function("proof.urls.length===5 && !OPEN_BUSY")
        assert not page.locator("#opendlg").is_visible()
        assert not errors,errors
        # The public Microsoft sign-in page can suspend its input animation in hidden windows.
        gate=engine.new_page()
        gate.route("**/*",lambda route:route.fulfill(
            content_type="text/html",body='<form><input type="hidden" name="state">'
            '<div role="heading" id="loginHeader">Sign in</div></form>'))
        gate.goto("https://login.microsoftonline.com/fixture")
        status=teams_reader._JS_SESSION_STATE
        assert gate.evaluate(status)=="auth-loading"
        gate.wait_for_function("()=>("+status+")()==='sign-in'",timeout=5000)
        gate.evaluate("document.querySelector('#loginHeader').hidden=true")
        assert gate.evaluate(status)=="auth-loading"
        gate.evaluate("document.querySelector('form').innerHTML='<input autocomplete=username>'")
        assert gate.evaluate(status)=="sign-in"
        gate.evaluate("document.querySelector('form').innerHTML='<input name=loginfmt>'")
        assert gate.evaluate(status)=="sign-in"
        gate.evaluate("document.querySelector('form').innerHTML='<input type=hidden>'")
        assert gate.evaluate(status)=="auth-loading"
        print("PASS sign-in heading with delayed fields, interactive prompts and passive redirect")
        engine.close()
    print("PASS browser settings, switching defaults, split protocols, Teams login separation, help and retry")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("browser",nargs="?",type=Path)
    opts=parser.parse_args()
    check_external()
    check_associations()
    if opts.browser:
        check_frontend(opts.browser)

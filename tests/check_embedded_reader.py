"""Exercise real WebView2 with a loopback fixture and no external browser available."""
import argparse
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import browser, cdp, config, edge, embedded_reader, opener, teams, teams_files, teams_reader

PAYLOAD=b"test-only report" * 8192


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/static/sample.doc"):
            body,kind=PAYLOAD,"application/octet-stream"
        else:
            page = "Channel" if self.path.startswith("/teams") else "Fixture"
            body=(f'<!doctype html><title>{page}</title>'
                  '<main data-tid="channel-list"><h1>Example team</h1></main>').encode()
            kind="text/html"
        self.send_response(200)
        self.send_header("Content-Type",kind)
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self,*args):
        pass


def check_cold_start():
    """A delayed first caller can expire while the same reader finishes for the next one."""
    channel=embedded_reader._TeamsPage()
    finish=threading.Event()
    host=SimpleNamespace(pages={"one":1},submit=lambda fn,timeout:fn())
    expected=SimpleNamespace(tid="one",cdp=SimpleNamespace(host=host))
    def delay(url,future):
        assert finish.wait(3)
        future.set_result(expected)
    with patch.object(channel,"_open",side_effect=delay) as create:
        try:
            channel.get("about:blank",time.monotonic()+.04)
            raise AssertionError("budget not enforced")
        except TimeoutError:
            pass
        with ThreadPoolExecutor(5) as workers:
            pending=[workers.submit(channel.get,"about:blank",time.monotonic()+2) for _ in range(5)]
            finish.set()
            assert all(item.result() is expected for item in pending)
        assert create.call_count==1
    channel.reset()
    with patch.object(channel,"_open",side_effect=lambda url,f: f.set_exception(ValueError("init"))):
        try:
            channel.get("about:blank",time.monotonic()+1)
            raise AssertionError("failed creation was accepted")
        except ValueError:
            pass
    with patch.object(channel,"_open",side_effect=delay):
        assert channel.get("about:blank",time.monotonic()+1) is expected
    print("PASS timed-out waiter, five concurrent retries, only one initialization and recovery")


def check(origin, scratch, visible):
    def refuse(*args,**kwargs):
        raise AssertionError("Unexpected dependency on an installed browser")

    def fixture_only(url, **kwargs):
        return url if url.startswith(origin+"/") else ""

    with (
        patch.object(config,"DATA_DIR",scratch),
        patch.object(config,"BROWSER","auto"),
        patch.object(config,"BROWSER_PROFILE_DIR",scratch/"browser-profile"),
        patch.object(config,"ensure_dirs"),
        patch.object(teams_reader,"TEAMS_URL",origin+"/teams"),
        patch.object(teams_reader,"TEAMS_HOSTS",("127.0.0.1",)),
        patch.object(teams_reader,"_PAGE_TARGET",None),
        patch.object(teams_reader,"_CDP_CACHE",{"cdp":None,"port":0}),
        patch.object(teams,"safe_url",side_effect=fixture_only),
        patch.object(browser,"installed",return_value=[]),
        patch.object(browser,"find",side_effect=refuse),
        patch.object(cdp,"launch",side_effect=refuse),
        patch.object(cdp,"CDP",side_effect=refuse),
        patch.object(edge,"launch_edge",side_effect=refuse),
        patch.object(edge,"read_devtools_port",side_effect=refuse),
    ):
        assert edge.browser_health()["ok"] and edge.browser_health()["embedded"]
        start=time.monotonic()
        page=teams_reader._get_page(wait_ready_sec=10)
        if page is None:
            # 超时者先返回。同一次启动由后续请求接手。
            page=teams_reader._get_page(wait_ready_sec=30)
        assert page is not None
        end=time.monotonic()+6
        while time.monotonic()<end and teams_reader.session_state(page)!="ready":
            time.sleep(.08)
        assert teams_reader.session_state(page)=="ready" and page.title()=="Channel"
        assert teams_reader.browser_is_headless(page)
        assert page.eval("typeof window.pywebview")=="undefined"
        width,height,ratio=page.eval("[innerWidth,innerHeight,devicePixelRatio]")
        print(f"Viewport {width} x {height}, devicePixelRatio {ratio}")
        assert width>=1100 and height>=720, (width,height,ratio)
        assert teams_reader._get_page() is page
        assert page.eval("Promise.resolve(6*7)")==42
        assert page.eval("localStorage.setItem('proof','channel') || true")
        print(f"PASS hidden Teams reader, isolated page, no external browser ({time.monotonic()-start:.2f}s)")

        dest=scratch/"example.doc"
        with teams_files.AttachmentReader() as reader:
            result=reader.download(origin+"/static/sample.doc",dest)
            assert result["ok"],result
            assert dest.read_bytes()==PAYLOAD
            assert reader._page.eval("localStorage.getItem('proof')")=="channel"
            assert reader._tab!=page.tid
        assert len(page.cdp.targets())==1
        assert page.title()=="Channel" and not page.cdp.visible(page.tid)
        print("PASS complete attachment bytes, shared app login space and separate temporary page")

        with cdp.Session(headless=True) as session:
            other=session.page()
            other.goto(origin+"/course",timeout=7000)
            assert other.eval("localStorage.getItem('proof')") is None
            assert other.eval("document.title")=="Fixture" and not other.cdp.visible(other.tid)
        assert not embedded_reader.active("school")
        schedule=embedded_reader.Connection("schedule")
        tid,sid=schedule.create()
        lesson=cdp.Page(schedule,sid,tid)
        lesson.goto(origin+"/calendar",timeout=7000)
        assert lesson.eval("localStorage.getItem('proof')") is None
        assert not schedule.visible(tid)
        schedule.close()
        assert not embedded_reader.active("schedule")
        print("PASS separate course and timetable sessions, closing temporary pages")

        if visible:
            assert teams_reader.open_teams(headless=False)
            assert page.cdp.visible(page.tid)
            assert page.eval("document.visibilityState")=="visible"
            def fits():
                _, form, view = page.cdp.host._page(page.tid)
                bounds = page.cdp.host.forms.Screen.FromControl(form).WorkingArea
                return (form.Width<=bounds.Width and form.Height<=bounds.Height
                        and abs(view.Width-form.ClientSize.Width)<=1)
            assert page.cdp.host.submit(fits)
            assert teams_reader._get_page().tid==page.tid
            assert teams_reader.open_teams(headless=False)
            assert len(page.cdp.targets())==1
            assert opener.open_in_own_profile(origin+"/")["ok"]
            assert len(page.cdp.targets())==1
            host = page.cdp.host
            host.submit(lambda: host.pages[page.tid][1].Close())
            assert not page.cdp.targets()
            again = teams_reader._get_page(wait_ready_sec=30)
            assert again and again.tid != page.tid and not again.cdp.visible(again.tid)
            end = time.monotonic()+10
            while time.monotonic()<end and teams_reader.session_state(again)!="ready":
                time.sleep(.1)
            assert again.eval("localStorage.getItem('proof')")=="channel"
            assert len(again.cdp.targets())==1
            print("PASS visible login, repeated opening, close, reopen and persistent session")
        assert not list(scratch.rglob("DevToolsActivePort"))
        assert not (scratch/"browser-profile").exists()


def check_in_app(origin, scratch):
    """The pywebview main loop must keep responding while the private reader is active."""
    import webview
    from concurrent.futures import Future
    done = Future()
    storage = scratch/"shell"
    storage.mkdir()
    shell = webview.create_window("MBPK Fixture", html="<p id='shell'>ready</p>", hidden=True)

    def exercise():
        try:
            assert shell.evaluate_js("document.getElementById('shell').textContent")=="ready"
            check(origin,scratch,False)
            assert shell.evaluate_js("6 * 7")==42
            assert embedded_reader.active("teams")
            done.set_result(True)
        except Exception as exc:
            done.set_exception(exc)
        finally:
            shell.destroy()

    webview.start(exercise,debug=False,private_mode=False,storage_path=str(storage))
    assert done.result(timeout=2)
    print("PASS pywebview main window stays responsive, reader uses a separate thread and profile")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--cohost",action="store_true")
    parser.add_argument("--visible",action="store_true")
    args=parser.parse_args()
    check_cold_start()
    with TemporaryDirectory(prefix="mbpk-reader-",ignore_cleanup_errors=True) as root, \
         ThreadingHTTPServer(("127.0.0.1",0),Fixture) as server:
        threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            origin="http://127.0.0.1:"+str(server.server_port)
            if args.cohost:
                check_in_app(origin,Path(root))
            else:
                check(origin,Path(root),args.visible)
        finally:
            embedded_reader.shutdown()
            server.shutdown()
        print("PASS reader shutdown")


if __name__=="__main__":
    main()

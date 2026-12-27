"""组件独立的网页读取会话。复用桌面版已有的 WebView2 Runtime。

WinForms 控件仅由自己的 STA 消息线程访问。外部网站不会获得主界面的
pywebview 接口，不访问日常浏览器的配置，也不开放本机调试端口。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import Future
from urllib.parse import urlsplit
from uuid import uuid4

from . import config
from .cdp import CDPError, Page

log = logging.getLogger(__name__)
_lock = threading.Lock()
_host = None
_LABELS = {"teams": "Teams", "schedule": "课表", "school": "ManageBac"}


class _Host:
    """独立于主窗口。仅有登录请求会显示窗口，后台调用不能抢焦点。"""

    def __init__(self):
        from webview.platforms.edgechromium import (
            Action, CoreWebView2CreationProperties, WebView2, WinForms,
        )
        from System.Threading import ApartmentState, Thread, ThreadStart

        self.forms = WinForms
        self.view = WebView2
        self.props = CoreWebView2CreationProperties
        self.action = Action
        self.pages = {}
        self.ready = Future()
        self.thread = Thread(ThreadStart(self._run))
        self.thread.SetApartmentState(ApartmentState.STA)
        self.thread.IsBackground = True
        self.thread.Start()
        self.ready.result(8)

    def _run(self):
        try:
            self.dispatch = self.forms.Control()
            _ = self.dispatch.Handle
            self.ready.set_result(True)
            self.forms.Application.Run()
        except Exception as exc:
            if not self.ready.done():
                self.ready.set_exception(exc)
            else:
                log.warning("内置网页线程已退出（%s）", type(exc).__name__)
        finally:
            if hasattr(self, "dispatch"):
                self.dispatch.Dispose()

    def submit(self, action, timeout=15, *, wait=True):
        """消息线程只派发异步任务，等待发生在工作线程。"""
        if not self.thread.IsAlive:
            raise CDPError("内置网页服务已关闭")
        if timeout is not None and timeout <= 0:
            raise TimeoutError("内置页面操作已超时")
        future = Future()

        def resolve(value=None, exc=None):
            if not future.done():
                if exc is not None:
                    future.set_exception(exc)
                else:
                    future.set_result(value)

        def begin():
            if future.cancelled():
                return
            try:
                result = action()
                if not hasattr(result, "GetAwaiter"):
                    resolve(result)
                    return
                awaiter = result.GetAwaiter()

                def finish():
                    try:
                        resolve(awaiter.GetResult())
                    except Exception as exc:
                        resolve(exc=exc)

                awaiter.OnCompleted(self.action(finish))
            except Exception as exc:
                resolve(exc=exc)

        self.dispatch.BeginInvoke(self.action(begin))
        if not wait:
            return
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise TimeoutError("内置页面没有在规定时间内响应") from None

    def _page(self, tid):
        if tid not in self.pages:
            raise CDPError("内置页面已关闭")
        return self.pages[tid]

    def _prepare(self, tid, group):
        from System.Drawing import Size

        f = self.forms
        form = f.Form()
        form.Text = "MBPK · " + _LABELS[group] + " 登录"
        form.StartPosition = f.FormStartPosition.CenterScreen
        form.ShowInTaskbar = False
        # 主界面启用每屏 DPI 后，WinForms 仍以物理像素设置窗口尺寸。
        # 以当前窗口实际的 DPI 换算，避免高缩放屏幕把频道页压成移动端布局。
        _ = form.Handle
        graphics = form.CreateGraphics()
        try:
            scale = max(1.0, graphics.DpiX / 96.0)
        finally:
            graphics.Dispose()
        viewport = Size(round(1200 * scale), round(820 * scale))
        form.ClientSize = viewport
        form.MinimumSize = Size(420, 360)
        view = self.view()
        props = self.props()
        props.UserDataFolder = str(config.DATA_DIR / "web-readers" / group)
        view.CreationProperties = props
        # 后台控件不受物理屏幕大小限制，显示时才让它自适应窗口。
        view.Size = viewport
        form.Controls.Add(view)
        self.pages[tid] = group, form, view
        _ = view.Handle
        return view.EnsureCoreWebView2Async(None)

    def _init_page(self, tid, url):
        group, form, view = self._page(tid)
        core = view.CoreWebView2
        core.Settings.AreHostObjectsAllowed = False
        core.Settings.IsWebMessageEnabled = False
        core.Settings.AreDevToolsEnabled = False
        core.Settings.AreDefaultContextMenusEnabled = False
        core.Settings.AreDefaultScriptDialogsEnabled = False

        def navigating(sender, args):
            # 不允许网页自动唤起电脑上的客户端或打开本地文件。
            if not _web_address(args.Uri):
                args.Cancel = True

        def popup(sender, args):
            args.Handled = True
            if form.Visible and args.IsUserInitiated and _web_address(args.Uri):
                # 站内登录保留在同一个隔离会话。
                uri = str(args.Uri)
                self.dispatch.BeginInvoke(self.action(lambda: core.Navigate(uri) if not view.IsDisposed else None))

        def closed(sender, args):
            self.pages.pop(tid, None)

        def location(sender, args):
            host = urlsplit(str(core.Source)).hostname
            form.Text = "MBPK · " + _LABELS[group] + " 登录" + ("  —  " + host if host else "")

        core.NavigationStarting += navigating
        core.NewWindowRequested += popup
        core.SourceChanged += location
        form.FormClosed += closed
        if hasattr(core, "LaunchingExternalUriScheme"):
            def cancel_scheme(sender, args):
                args.Cancel = True
            core.LaunchingExternalUriScheme += cancel_scheme
        if url != "about:blank":
            core.Navigate(url)

    def add(self, group, url, deadline=None):
        if group not in _LABELS or not _web_address(url):
            raise ValueError("内置页面地址无效")
        tid = uuid4().hex
        end = deadline if deadline is not None else time.monotonic() + 20
        try:
            self.submit(lambda: self._prepare(tid, group), end - time.monotonic())
            self.submit(lambda: self._init_page(tid, url), end - time.monotonic())
        except Exception:
            self.submit(lambda: self.drop(tid), wait=False)
            raise
        return tid

    def drop(self, tid):
        page = self.pages.pop(tid, None)
        if page:
            page[1].Dispose()

    def visible(self, tid):
        return bool(self._page(tid)[1].Visible)

    def show(self, tid):
        group, form, view = self._page(tid)
        if not form.Visible:
            # 小屏幕与高 DPI 上不能让登录窗口超出桌面。
            area = self.forms.Screen.FromControl(form).WorkingArea
            form.Width = min(form.Width, area.Width)
            form.Height = min(form.Height, area.Height)
            view.Dock = self.forms.DockStyle.Fill
            form.ShowInTaskbar = True
            form.Show()
        if form.WindowState == self.forms.FormWindowState.Minimized:
            form.WindowState = self.forms.FormWindowState.Normal
        form.Activate()
        view.Focus()
        return bool(form.Visible and not form.IsDisposed)

    def targets(self, group):
        return [{"type": "page", "targetId": tid, "url": str(view.CoreWebView2.Source or "about:blank")}
                for tid, (label, form, view) in self.pages.items()
                if label == group and not form.IsDisposed and view.CoreWebView2 is not None]

    def shutdown(self):
        for tid in list(self.pages):
            self.drop(tid)
        self.forms.Application.ExitThread()


def _web_address(url):
    if url == "about:blank":
        return True
    try:
        parts = urlsplit(str(url))
        return bool(parts.scheme in ("https", "http") and parts.hostname
                    and parts.username is None and parts.password is None)
    except ValueError:
        return False


def _get_host():
    global _host
    with _lock:
        if _host is None or not _host.thread.IsAlive:
            _host = _Host()
        return _host


def shutdown():
    """不启动新控件。仅在主程序结束时释放已有的页面。"""
    global _host
    _teams.reset()
    with _lock:
        host, _host = _host, None
    if host and host.thread.IsAlive:
        try:
            host.submit(host.shutdown, timeout=4)
            host.thread.Join(2500)
        except Exception:
            log.debug("释放内置页面超时")


def active(group):
    host = _host
    return bool(host and host.thread.IsAlive and host.submit(lambda: host.targets(group), 2))


class Connection:
    """沿用现有页面读写接口，调用控件自带的方法。每个临时页独立释放。"""

    embedded = True
    version = {"Browser": "WebView2"}

    def __init__(self, group: str):
        if group not in _LABELS:
            raise ValueError("未知的页面类型")
        self.group = group
        self.host = _get_host()
        self.owned = set()

    def targets(self, *, timeout=None):
        return self.host.submit(lambda: self.host.targets(self.group), timeout or 5)

    def attach(self, target_id, *, timeout=None):
        return target_id

    def create(self, url="about:blank", *, deadline=None):
        tid = self.host.add(self.group, url, deadline)
        self.owned.add(tid)
        return tid, tid

    def show(self, target_id):
        return self.host.submit(lambda: self.host.show(target_id))

    def visible(self, target_id):
        return self.host.submit(lambda: self.host.visible(target_id))

    def send(self, method, params=None, session_id=None, *, timeout=None):
        params = params or {}
        if method == "Target.createTarget":
            deadline = time.monotonic() + timeout if timeout is not None else None
            tid, _ = self.create(params.get("url", "about:blank"), deadline=deadline)
            return {"targetId": tid}
        if method == "Target.closeTarget":
            tid = params["targetId"]
            if tid in self.owned:
                self.host.submit(lambda: self.host.drop(tid))
                self.owned.discard(tid)
                return {"success": True}
            return {"success": False}
        if method in ("Target.activateTarget", "Page.bringToFront"):
            # 页面刷新 / 翻页时不能让后台窗口跑到桌面前台。
            return {}
        return self._call(method, params, session_id, timeout, wait=True)

    def _call(self, method, params, tid, timeout, *, wait):
        payload = json.dumps(params, ensure_ascii=False)
        def invoke():
            group, _, view = self.host._page(tid)
            if group != self.group:
                raise CDPError("页面不属于当前会话")
            return view.CoreWebView2.CallDevToolsProtocolMethodAsync(method, payload)
        try:
            result = self.host.submit(invoke, timeout if timeout is not None else 30, wait=wait)
            return json.loads(result or "{}")
        except TimeoutError:
            raise
        except Exception as exc:
            raise CDPError(f"内置页面未能执行 {method}（{type(exc).__name__}）") from exc

    def fire(self, method, params=None, session_id=None, *, timeout=None):
        self._call(method, params or {}, session_id, timeout, wait=False)

    def close(self, *, timeout=3):
        for tid in list(self.owned):
            def release(tid=tid):
                if tid in self.host.pages and not self.host.visible(tid):
                    self.host.drop(tid)
            self.host.submit(release, timeout)
            self.owned.discard(tid)


class _TeamsPage:
    """频道页共享一次异步冷启动。某次读取超时不会中断其他请求的初始化。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.pending = None

    def reset(self):
        with self.lock:
            self.pending = None

    @staticmethod
    def _open(url, result):
        conn = None
        try:
            conn = Connection("teams")
            # 单次读取的时限由 get 的调用方控制。控件在独立线程中完成初始化。
            end = time.monotonic() + 45
            tid, sid = conn.create(url, deadline=end)
            page = Page(conn, sid, tid, deadline=end)
            result.set_result(page)
        except Exception as exc:
            result.set_exception(exc)
            if conn:
                try:
                    conn.close()
                except Exception:
                    log.debug("未能释放未就绪的频道页")

    def get(self, url, deadline):
        while (remaining := deadline - time.monotonic()) > 0:
            with self.lock:
                result = self.pending
                if result is None or (result.done() and result.exception()):
                    self.pending = result = Future()
                    threading.Thread(target=self._open, args=(url, result), daemon=True,
                                     name="teams-reader-start").start()
            page = result.result(timeout=remaining)
            available = page.cdp.host.submit(
                lambda: page.tid in page.cdp.host.pages, deadline - time.monotonic())
            if available:
                return page
            # 用户关闭了登录窗口。下一次打开时仍复用同一套登录数据。
            with self.lock:
                if self.pending is result:
                    self.pending = None
        raise TimeoutError("组件登录窗口正在准备")


_teams = _TeamsPage()


def teams_page(url: str, deadline: float):
    return _teams.get(url, deadline)


def open_login(group: str, url: str) -> bool:
    """仅用于明确请求的独立登录。相同站点复用已显示的登录页。"""
    conn = Connection(group)
    host = urlsplit(url).hostname
    for page in conn.targets():
        tid = page["targetId"]
        if urlsplit(page["url"]).hostname == host and conn.visible(tid):
            return conn.show(tid)
    tid, _ = conn.create(url)
    return conn.show(tid)

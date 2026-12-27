"""Download an attachment in the existing Teams browser session."""

import base64
import hashlib
import logging
import time
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from . import cdp, config, dlprogress, download, edge, sp_download, teams, teams_reader

log = logging.getLogger(__name__)
_SHAREPOINT = (".sharepoint.com", ".sharepoint.cn", ".sharepoint-df.com")
_ONEDRIVE = ("onedrive.live.com", "1drv.ms")
_MICROSOFT_SIGN_IN = {"login.microsoftonline.com", "login.microsoft.com", "login.live.com"}
_PREPARE_SECONDS = 25

_START = r"""
async ({url, timeoutMs}) => {
  if (new URL(url).origin !== location.origin)
    return {ok:false, error:'请先在组件的登录窗口中登录附件站点'};
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const result = await fetch(url, {mode:'same-origin', credentials:'same-origin',
      signal: controller.signal});
    if (!result.ok) return {ok:false, error:result.status === 401 || result.status === 403
      ? '附件站点需要登录，或当前账号无下载权限' : '附件返回 HTTP ' + result.status};
    const type = result.headers.get('content-type') || '';
    if (!result.body || /^(text\/html|application\/xhtml\+xml)/i.test(type) &&
        !/^attachment\b/i.test(result.headers.get('content-disposition') || ''))
      return {ok:false, error:'附件地址返回的是预览或登录页面'};
    window.mbpkAttachmentReader = result.body.getReader();
    const encoding = result.headers.get('content-encoding') || 'identity';
    return {ok:true, length:encoding === 'identity'
      ? Number(result.headers.get('content-length')) || 0 : 0};
  } catch (_) {
    return {ok:false, error:'附件请求未完成，请检查组件登录状态，或打开原件查看'};
  } finally {
    clearTimeout(timer);
  }
}
"""

_NEXT = """
async () => {
  const {done, value} = await window.mbpkAttachmentReader.read();
  if (done) return {done:true};
  let text = '';
  for (let i = 0; i < value.length; i += 16384)
    text += String.fromCharCode(...value.subarray(i, i + 16384));
  return {data:btoa(text)};
}
"""

_PREVIEW = """
() => ({
  origin: location.origin,
  href: location.href,
  host: location.hostname,
  ready: document.readyState === 'interactive' || document.readyState === 'complete'
})
"""

_SIGN_IN_PROMPT = """
() => ({
  host: location.hostname,
  prompt: [...document.querySelectorAll('input[type=email],input[type=password]')].some(
    input => !input.disabled && input.getClientRects().length &&
      getComputedStyle(input).visibility === 'visible')
})
"""


def _file_host(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host.endswith(_SHAREPOINT) or host in _ONEDRIVE


def _download_urls(url: str) -> tuple[str, ...]:
    parsed = urlsplit(url)
    if not _file_host(url):
        return (url,)
    query = [pair for pair in parse_qsl(parsed.query, keep_blank_values=True)
             if pair[0].casefold() != "download"]
    query.append(("download", "1"))
    direct = urlunsplit(parsed._replace(query=urlencode(query, doseq=True), fragment=""))
    return (direct, url) if direct != url else (url,)


def _landing_url(url: str) -> str:
    """Same-origin page for the specific SharePoint site, without opening the file."""
    parts = urlsplit(url)
    segments = parts.path.split("/")
    path = ""
    if _file_host(url) and len(segments) >= 3 and segments[1] in {"sites", "teams", "personal"}:
        site = unquote(segments[2])
        if site and site not in {".", ".."} and not any(c in site for c in "/\\"):
            path = "/".join(segments[:3]) + "/"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def sharepoint_login_site(url: str) -> str:
    """Return a clean SharePoint site's landing page for a user-opened sign-in tab."""
    safe = teams.safe_url(url, allow_teams=False)
    if safe and (urlsplit(safe).hostname or "").endswith(_SHAREPOINT):
        return _landing_url(safe)
    return ""


def _sharepoint_auth_gate(page, url: str) -> dict | None:
    site = sharepoint_login_site(url)
    if not site:
        return None
    for _ in range(3):
        try:
            state = page.eval(_SIGN_IN_PROMPT, timeout=.6) or {}
        except Exception:
            return None
        if state.get("host") not in _MICROSOFT_SIGN_IN:
            return None
        if state.get("prompt"):
            return {"ok": False, "error": "请在组件的登录窗口中登录 SharePoint 后再下载",
                    "login_url": site}
        time.sleep(.15)
    return None


def _is_preview_url(url: str) -> bool:
    parts = urlsplit(url)
    path = parts.path.casefold()
    return _file_host(url) and (
        path.startswith("/:") or path.endswith(("/onedrive.aspx", "/doc.aspx")) or
        (parts.hostname or "").casefold() == "1drv.ms"
    )


def _open_download(page, sources: tuple[str, ...], deadline: float) -> dict:
    result = {}
    for source in sources:
        remaining = min(8, deadline - time.monotonic())
        if remaining <= .3:
            return {"ok": False, "error": "等待附件站点响应超时"}
        args = {"url": source, "timeoutMs": int((remaining - .2) * 1000)}
        try:
            result = page.call(_START, args, timeout=remaining) or {}
        except TimeoutError:
            result = {"error": "等待附件站点响应超时"}
        if result.get("ok"):
            return result
    return {"ok": False, "error": result.get("error") or "附件取不到文件内容"}


def _read_from_preview(page, url: str, deadline: float) -> dict:
    """Resolve a Microsoft file preview in the same temporary tab, without touching authentication dialogs."""
    timeout_ms = int(min(4, deadline - time.monotonic()) * 1000)
    if timeout_ms < 1:
        return {"ok": False, "error": "等待附件预览超时"}
    try:
        page.goto(url, wait_until="none", timeout=timeout_ms)
    except Exception as exc:
        log.debug("附件预览导航尚未完成（%s）", type(exc).__name__)

    started = time.monotonic()
    preview_deadline = min(deadline, started + 5)
    while (remaining := preview_deadline - time.monotonic()) > 0:
        try:
            state = page.eval(_PREVIEW, timeout=min(1, remaining)) or {}
        except Exception:
            state = {}
        host = state.get("host") or ""
        if sp_download.looks_like_login(host):
            return _sharepoint_auth_gate(page, url) or {
                "ok": False, "error": "请先在组件的登录窗口中登录附件站点"}
        href = teams.safe_url(state.get("href"))
        if (href and _file_host(href) and urlsplit(href).path not in ("", "/") and state.get("ready") and
            (href != url or time.monotonic() - started >= .45)):
            origin = state.get("origin")
            uri = urlsplit(href)
            sources = list(_download_urls(href))
            if (uri.hostname or "").endswith(_SHAREPOINT):
                file_id = dict(parse_qsl(uri.query)).get("id", "")
                if file_id.startswith("/"):
                    sources.append(urlunsplit(uri._replace(
                        path="/_layouts/15/download.aspx", fragment="",
                        query=urlencode({"id": file_id}),
                    )))
            safe_sources = tuple(dict.fromkeys(
                source for source in sources
                if teams.safe_url(source) and
                origin == f"{urlsplit(source).scheme}://{urlsplit(source).netloc}"
            ))
            return _open_download(page, safe_sources, deadline)
        time.sleep(min(.15, remaining))
    return {"ok": False, "error": "附件预览未返回可下载的文件"}


def _write_download(page, result: dict, dest: Path, *, report_progress: bool = False) -> dict:
    size = int(result.get("length") or 0)
    if report_progress:
        dlprogress.file_begin(dest.name, size)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    count = 0
    try:
        with part.open("wb") as stream:
            while True:
                chunk = page.eval(_NEXT, timeout=30)
                if chunk.get("done"):
                    break
                data = base64.b64decode(chunk["data"], validate=True)
                stream.write(data)
                count += len(data)
                if report_progress:
                    dlprogress.add(len(data))
        if not count or (size and count != size):
            return {"ok": False, "error": "附件接收不完整，请重试"}
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)
    return {"ok": True, "path": str(dest), "folder": str(dest.parent),
            "name": dest.name, "size": count}


def _connect_download_browser():
    from . import browser, embedded_reader
    if browser.use_embedded():
        # 与 Teams 共享独立登录配置，另建临时页，绝不导航正在读取的频道。
        return embedded_reader.Connection("teams")
    # 兼容模式下也只复用组件自己的配置目录和端口。
    port = edge.read_devtools_port(config.BROWSER_PROFILE_DIR)
    if port:
        try:
            return cdp.CDP(port, connect_timeout=2)
        except Exception:
            log.debug("现有附件下载调试端口暂不可用")
    _, port = teams_reader._connect()
    return cdp.CDP(port, connect_timeout=2)


def attachment_path(url: str, name: str) -> Path | None:
    """Compute the exact local filename used by a user-initiated download."""
    url = teams.safe_url(url)
    if not url:
        return None
    original = Path(download.safe_name(name or download.guess_name(url), "附件"))
    digest = hashlib.sha256(url.encode()).hexdigest()[:12]
    stem = original.stem[:125].rstrip(" .")
    return download.teams_root() / f"{stem} ({digest}){original.suffix[:16]}"


class AttachmentReader:
    """Reuse a private browser tab across sequential reads of authorized attachments."""

    def __init__(self):
        self._browser = None
        self._tab = None
        self._page = None
        self._landing = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self._browser is not None:
            if self._tab is not None:
                try:
                    self._browser.send("Target.closeTarget", {"targetId": self._tab}, timeout=5)
                except Exception:
                    log.debug("关闭附件标签页失败")
            self._browser.close()
        self._browser = self._tab = self._page = None
        self._landing = ""

    def download(self, url: str, dest: Path, *, report_progress: bool = False) -> dict:
        url = teams.safe_url(url)
        if not url:
            return {"ok": False, "error": "此附件缺少可用的 Teams 或 SharePoint 链接"}
        try:
            if self._page is None:
                self._browser = _connect_download_browser()
                # 首次创建内置窗口可能需要初始化运行时。现成的兼容浏览器沿用短时限。
                startup = _PREPARE_SECONDS if getattr(self._browser, "embedded", False) else 5
                self._tab = self._browser.send("Target.createTarget", {"url": "about:blank", "background": True},
                                               timeout=startup)["targetId"]
                self._page = cdp.Page(self._browser, self._browser.attach(self._tab), self._tab)
            page = self._page
            deadline = time.monotonic() + _PREPARE_SECONDS
            landing = _landing_url(url)
            if landing != self._landing:
                page.goto(landing, timeout=10000)
                gate = _sharepoint_auth_gate(page, url)
                if gate:
                    self._landing = ""
                    return gate
                self._landing = landing
            result = _open_download(page, _download_urls(url), deadline)
            if not result["ok"] and _is_preview_url(url):
                result = _read_from_preview(page, url, deadline)
                self._landing = ""
            if result["ok"]:
                return _write_download(page, result, dest, report_progress=report_progress)
            self._landing = ""
            return result if result.get("login_url") else (_sharepoint_auth_gate(page, url) or result)
        except Exception as exc:
            log.warning("Teams 附件下载失败（%s）", type(exc).__name__)
            result = _sharepoint_auth_gate(self._page, url) if self._page is not None else None
            self.close()
            return result or {"ok": False, "error": "未能完整下载附件，请检查登录状态后重试"}


def download_attachment(url: str, name: str) -> dict:
    dest = attachment_path(url, name)
    if dest is None:
        return {"ok": False, "error": "此附件缺少可用的 Teams 或 SharePoint 链接"}
    if not dlprogress.begin(1):
        return {"ok": False, "error": "另一个下载正在进行，请稍后重试"}

    result = {"ok": False, "error": "未能下载附件"}
    try:
        with AttachmentReader() as reader:
            result = reader.download(url, dest, report_progress=True)
        return result
    finally:
        dlprogress.end(ok=result["ok"], error=result.get("error") or "")

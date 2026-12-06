"""本地静态服务 —— 在建窗**之前**就把端口监听好。

【为什么要自己起一个】

  pywebview 给本地页面用的那套 HTTP 服务是 `webview.start()` 之后
  才在后台线程里 `bind(42001)` 的。可是 WebView2 一拿到 url 就立刻导航，
  两者一先一后：

      WebView2 → GET http://127.0.0.1:42001/index.html   （此刻还没 bind）
      服务端    → 还没起来

  于是启动瞬间窗口里会闪一下浏览器的默认错误页：

      "嗯… 无法访问此页面  127.0.0.1 拒绝连接  ERR_CONNECTION_REFUSED"

  用户看到的就是"一打开就弹这个，过一秒才好"。

【改法】

  自己先 `bind + listen`，确认端口已经在收连接了，再创建窗口。
  这样导航发生时服务一定是活的，错误页不可能出现。

  端口仍然优先用 42001（和历史行为一致，前端缓存键不变）；
  被占用就顺延到 42002、42003…… 都不行就让系统随机分配。
"""
from __future__ import annotations

import hmac
import json
import logging
import socket
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

log = logging.getLogger("localserve")

#  默认端口：跟 pywebview 的老行为保持一致
DEFAULT_PORT = 42001
#  顺延尝试几个端口就放弃（正常情况下第一个就成功）
PORT_TRIES = 10

_server: ThreadingHTTPServer | None = None


class _LoopbackServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR can bind over a live listener. Exclusive binding
    # ensures the WebView receives this process's assets and API.
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class _QuietHandler(SimpleHTTPRequestHandler):
    """不往控制台刷访问日志（一次启动几十条，纯噪音）。"""

    def __init__(self, *args, teams_api=None, teams_token="", assets=None, **kwargs):
        self._teams_api = teams_api
        self._teams_token = teams_token
        self._assets = assets
        super().__init__(*args, **kwargs)

    def do_GET(self) -> None:
        request = urlsplit(self.path)
        if request.path not in {"/_tm/status", "/_tm/snapshot"}:
            super().do_GET()
            return
        supplied = self.headers.get("X-MBPK-Teams-Token", "")
        expected_host = f"127.0.0.1:{self.server.server_address[1]}"
        if (self._teams_api is None or not self._teams_token or
            self.headers.get("Host") != expected_host or
            not hmac.compare_digest(supplied.encode("utf-8"), self._teams_token.encode("ascii"))):
            self.send_error(403)
            return
        try:
            if request.path == "/_tm/status":
                result = self._teams_api.tm_crawl_status()
            else:
                include = parse_qs(request.query).get("items", ["1"])[0] != "0"
                result = self._teams_api.tm_snapshot(include)
            body = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except Exception:
            log.warning("读取 Teams 本地状态失败", exc_info=True)
            self.send_error(500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_head(self):
        if self._assets is None:
            return super().send_head()
        path = unquote(urlsplit(self.path).path)
        filename = "/index.html" if path == "/" else path
        data = self._assets.get(filename)
        if data is None:
            self.send_error(404)
            return None
        self.send_response(200)
        self.send_header("Content-Type", self.guess_type(filename))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        return BytesIO(data)

    def log_message(self, fmt: str, *args) -> None:  # noqa: D102
        if log.isEnabledFor(logging.DEBUG):
            log.debug("%s - %s", self.address_string(), fmt % args)

    def end_headers(self) -> None:
        #  本地文件必须每次校验，否则换版本后 WebView 还拿旧 js/css
        if not self.path.startswith("/_tm/"):
            self.send_header("Cache-Control", "no-cache, must-revalidate")
        super().end_headers()


def _can_connect(host: str, port: int) -> bool:
    """端口是否已经能接受连接 —— 起完服务立刻自检用。"""
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def start(root: Path, preferred: int = DEFAULT_PORT, *,
          teams_api=None, teams_token="") -> tuple[str, ThreadingHTTPServer]:
    """启动静态服务，返回 (base_url, server)。

    base_url 形如 ``http://127.0.0.1:42001``。

    调用方必须**在 create_window 之前**调用它，这正是本模块存在的意义。
    """
    global _server

    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"前端目录不存在：{root}")

    # PyInstaller extracts one-file assets under TEMP. Materializing them before
    # serving keeps reloads working if a disk cleanup removes an extracted file.
    assets = None
    if getattr(sys, "frozen", False):
        assets = {f"/{path.relative_to(root).as_posix()}": path.read_bytes()
                  for path in root.rglob("*") if path.is_file()}
        if "/index.html" not in assets:
            raise FileNotFoundError(f"缺少前端入口：{root / 'index.html'}")
    handler = partial(_QuietHandler, directory=str(root), teams_api=teams_api,
                      teams_token=teams_token, assets=assets)
    last_err: Exception | None = None

    for i in range(PORT_TRIES):
        port = preferred + i if i else preferred
        try:
            srv = _LoopbackServer(("127.0.0.1", port), handler)
        except OSError as e:
            last_err = e
            continue
        port = srv.server_address[1]
        srv.daemon_threads = True
        t = threading.Thread(target=srv.serve_forever, name=f"localserve-{port}",
                             daemon=True)
        t.start()

        #  ★ 自检：真的能连上才算数 ★
        for _ in range(20):
            if _can_connect("127.0.0.1", port):
                _server = srv
                log.info("本地服务已就绪：http://127.0.0.1:%d/（%s）", port, root)
                return f"http://127.0.0.1:{port}", srv
            threading.Event().wait(0.05)

        log.warning("端口 %d 起了服务但连不上，换下一个", port)
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass

    #  所有候选端口都失败 → 让系统随机分配一个
    srv = _LoopbackServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, name="localserve-auto",
                     daemon=True).start()
    _server = srv
    log.warning("固定端口都不可用（%s），改用随机端口 %d", last_err, port)
    return f"http://127.0.0.1:{port}", srv


def stop() -> None:
    """测试用：关掉服务。"""
    global _server
    if _server is None:
        return
    try:
        _server.shutdown()
        _server.server_close()
    except Exception:
        pass
    _server = None

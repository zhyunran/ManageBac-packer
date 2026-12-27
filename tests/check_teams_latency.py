"""Offline checks for Teams CDP transport and sign-in deadlines."""

import base64
import hashlib
import json
import socket
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from websocket import WebSocketTimeoutException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import cdp, localserve, teams_crawl, teams_reader


def check_navigation_timeout():
    """CDP events can arrive steadily while Page.navigate never replies."""
    stop = Event()
    payload = b'{"method":"Page.lifecycleEvent"}'
    frame = bytes([0x81, len(payload)]) + payload

    class CDPFixture(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path == "/json/version":
                body = json.dumps({
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.server.server_port}/cdp",
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            key = self.headers["Sec-WebSocket-Key"]
            accept = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(accept).decode())
            self.end_headers()
            self.close_connection = True
            self.connection.settimeout(2)
            try:
                if not self.connection.recv(4096):
                    return
                until = time.monotonic() + 1.8
                while time.monotonic() < until and not stop.wait(0.04):
                    self.connection.sendall(frame)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), CDPFixture) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        client = None
        try:
            client = cdp.CDP(server.server_port, timeout=2, connect_timeout=1)
            with patch.object(cdp.Page, "_enable"):
                page = cdp.Page(client, "session", "target")
            started = time.monotonic()
            try:
                page.goto("about:blank", wait_until="none", timeout=300)
            except (TimeoutError, WebSocketTimeoutException):
                pass
            else:
                raise AssertionError("The fixture never replied to Page.navigate")
            elapsed = time.monotonic() - started
            assert elapsed < 1, f"300 ms navigation took {elapsed:.3f}s"
            assert len(client.events) > 2, "The timeout did not occur during an event flood"
            assert client.ws.gettimeout() == 2, "The command must restore the socket timeout"
        finally:
            stop.set()
            if client is not None:
                client.close()
            server.shutdown()
            thread.join()
    print(f"[OK] CDP event flood, timed navigation {elapsed:.3f}s")


def check_auth_deadline():
    class LoginPage:
        def __init__(self, state):
            self.state = state

        def eval(self, expression, *, timeout=None):
            assert expression == teams_reader._JS_SESSION_STATE
            assert 0 < timeout < 0.31
            return self.state

    page = LoginPage("sign-in")
    teams_crawl.clear_cancel()
    with (
        patch.object(teams_reader, "_get_page", return_value=page) as get_page,
        patch.object(teams_reader, "activate_page", return_value=True),
        patch.object(teams_reader, "open_teams") as open_teams,
    ):
        started = time.monotonic()
        acquired, failure = teams_crawl._acquire_crawl_page(lambda _message: None, started + 0.3)
        elapsed = time.monotonic() - started
        get_page.assert_called_once()
        open_teams.assert_not_called()
    assert acquired is None and failure.get("need_login"), failure
    assert elapsed < 1, f"Blocked sign-in took {elapsed:.3f}s"

    page.state = "reauth"
    with (
        patch.object(teams_reader, "_get_page", return_value=page),
        patch.object(teams_reader, "activate_page", return_value=True),
    ):
        acquired, failure = teams_crawl._acquire_crawl_page(lambda _message: None, time.monotonic() + 0.3)
        assert acquired is None and failure.get("need_login"), failure
        result = teams_crawl._acquire_crawl_page(
            lambda _message: None, time.monotonic() + 0.3, allow_catalog=True,
        )
        assert result == (page, None), "The visible catalog remains readable while posts require login"

    page.state = "auth-loading"
    started = time.monotonic()
    result = teams_reader.wait_teams_ready(page=page, deadline=started + 0.3)
    loading_elapsed = time.monotonic() - started
    assert not result["ok"] and result["state"] == "auth-loading", result
    assert 0.25 < loading_elapsed < 1, f"Unresolved sign-in took {loading_elapsed:.3f}s"
    print(f"[OK] Sign-in prompt {elapsed:.3f}s, unresolved auth deadline {loading_elapsed:.3f}s")


def check_connect_retry_state():
    page = object()
    teams_crawl.clear_cancel()
    with (
        patch.object(teams_reader, "_get_page", return_value=page),
        patch.object(teams_reader, "wait_teams_ready") as wait_ready,
        patch.object(teams_reader, "activate_page"),
        patch.object(teams_reader, "session_state", return_value="unavailable") as second_probe,
    ):
        for state in ("sign-in", "reauth", "loading", "auth-loading", "unavailable"):
            wait_ready.return_value = {"ok": False, "state": state}
            # Once this deadline passes there is no time to ask the page again.
            acquired, result = teams_crawl._acquire_crawl_page(lambda _: None, time.monotonic())
            assert acquired is None and not result["ok"], result
            if state in {"sign-in", "reauth"}:
                assert result.get("need_login") and not result.get("retryable_connect"), result
            else:
                assert result.get("retryable_connect") and not result.get("need_login"), result
        second_probe.assert_not_called()

    with patch.object(teams_reader, "_get_page", return_value=None):
        acquired, result = teams_crawl._acquire_crawl_page(lambda _: None, time.monotonic())
    assert acquired is None and result.get("retryable_connect"), result
    print("[OK] Teams connect timeout is retriable and the previously observed sign-in state is kept")


def check_local_teams_transport():
    class TeamsFixture:
        def tm_snapshot(self, include_items):
            return {"items": ["cached"] if include_items else []}

        def tm_crawl_status(self):
            return {"running": True}

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    auth = {"X-MBPK-Teams-Token": "fixture-token"}
    with tempfile.TemporaryDirectory() as root:
        base, _ = localserve.start(Path(root), preferred=port,
                                   teams_api=TeamsFixture(), teams_token="fixture-token")
        try:
            for headers in ({}, {"X-MBPK-Teams-Token": "wrong"}, {**auth, "Host": "other.invalid"}):
                try:
                    urlopen(Request(base + "/_tm/snapshot", headers=headers), timeout=2).close()
                except HTTPError as error:
                    assert error.code == 403
                    error.close()
                else:
                    raise AssertionError("Unauthorized Teams request was accepted")
            for path, expected in (
                ("/_tm/snapshot?items=0", {"items": []}),
                ("/_tm/snapshot?items=1", {"items": ["cached"]}),
                ("/_tm/status", {"running": True}),
            ):
                with urlopen(Request(base + path, headers=auth), timeout=2) as response:
                    assert response.headers["Cache-Control"] == "no-store"
                    assert json.load(response) == expected
        finally:
            localserve.stop()
    print("[OK] Teams 回环状态及快照校验令牌、禁止缓存")


def check_occupied_loopback():
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as previous,
        tempfile.TemporaryDirectory() as directory,
    ):
        # A legacy MBPK listener enabled SO_REUSEADDR even on Windows.
        root = Path(directory)
        index = root / "index.html"
        index.write_text("new window assets", encoding="utf-8")
        with patch.object(localserve.sys, "frozen", True, create=True):
            base, server = localserve.start(root, preferred=previous.server_port)
        try:
            assert server.server_port != previous.server_port, "reused an occupied port"
            index.unlink()  # Snapshot must remain available after temporary-file cleanup.
            for path in ("/", "/index.html"):
                with urlopen(base + path, timeout=2) as response:
                    assert response.read() == b"new window assets"
                    assert response.headers["Cache-Control"] == "no-cache, must-revalidate"
            with urlopen(Request(base + "/index.html", method="HEAD"), timeout=2) as response:
                assert int(response.headers["Content-Length"]) == len(b"new window assets")
                assert not response.read()
        finally:
            localserve.stop()
    print("[OK] Port collision and removed temporary assets do not break bundled frontend")


if __name__ == "__main__":
    check_navigation_timeout()
    check_auth_deadline()
    check_connect_retry_state()
    check_local_teams_transport()
    check_occupied_loopback()

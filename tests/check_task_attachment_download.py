"""Exercise streaming task attachment downloads against two loopback servers."""

from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import SHUT_RDWR
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import main, TestCase
from unittest.mock import patch

from app import config, download


OLE_BYTES = bytes.fromhex("d0 cf 11 e0 a1 b1 1a e1") + b"fixture document" * 8192
SESSION_COOKIE = {"_managebac_session": "fixture-only"}
COOKIE_HEADER = "_managebac_session=fixture-only"


@contextmanager
def serve(routes):
    requests = Counter()
    cookies = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests[self.path] += 1
            cookies.setdefault(self.path, []).append(self.headers.get("Cookie"))
            routes[self.path](self, requests[self.path])

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests, cookies
        finally:
            server.shutdown()
            thread.join()


def reply(handler, body, mime="application/msword", *, length=None):
    handler.send_response(200)
    handler.send_header("Content-Type", mime)
    handler.send_header("Content-Length", str(len(body) if length is None else length))
    handler.end_headers()
    handler.wfile.write(body)


def redirect_to(url):
    def respond(handler, _):
        handler.send_response(302)
        handler.send_header("Location", url)
        handler.end_headers()

    return respond


def send_document(handler, _):
    reply(handler, OLE_BYTES)


def truncate(handler, _):
    reply(handler, OLE_BYTES[:65536], length=len(OLE_BYTES))


def reset_once(handler, attempt):
    if attempt == 1:
        handler.connection.shutdown(SHUT_RDWR)
        handler.close_connection = True
        return
    send_document(handler, attempt)


def truncate_once(handler, attempt):
    if attempt == 1:
        truncate(handler, attempt)
        return
    send_document(handler, attempt)


class TaskAttachmentDownloadTest(TestCase):
    def fetch(self, base, path, dest):
        with (
            patch.object(config, "BASE_URL", base),
            patch.object(download.cdp, "Session", side_effect=AssertionError("offline fixture")),
        ):
            return download.download_one(base + path, dest, SESSION_COOKIE, timeout=3)

    def assert_clean(self, dest):
        self.assertEqual(list(dest.parent.glob("*.part*")), [])

    def test_redirect_keeps_cookie_on_school_origin_and_writes_actual_file(self):
        def same_origin(handler, _):
            redirect_to("/attachments/next")(handler, _)

        remote_path = "/objects/test.doc?signature=synthetic"
        with TemporaryDirectory() as directory, serve({remote_path: send_document}) as remote:
            routes = {
                "/attachments/file": same_origin,
                "/attachments/next": redirect_to(remote[0] + remote_path),
            }
            with serve(routes) as (base, calls, cookies):
                dest = Path(directory) / "assignment.doc"
                self.assertTrue(self.fetch(base, "/attachments/file", dest)["ok"])
                self.assertEqual(dest.read_bytes(), OLE_BYTES)
                self.assertEqual(calls, {"/attachments/file": 1, "/attachments/next": 1})
                self.assertEqual(cookies["/attachments/file"], [COOKIE_HEADER])
                self.assertEqual(cookies["/attachments/next"], [COOKIE_HEADER])
                self.assertEqual(remote[2][remote_path], [None])
                self.assert_clean(dest)

    def test_retries_connection_lost_before_headers_and_midstream(self):
        routes = {
            "/attachments/reset": reset_once,
            "/attachments/truncated": truncate_once,
        }
        with TemporaryDirectory() as directory, serve(routes) as (base, calls, _):
            for path in routes:
                with self.subTest(path=path):
                    dest = Path(directory) / (path.rsplit("/", 1)[1] + ".doc")
                    self.assertTrue(self.fetch(base, path, dest)["ok"])
                    self.assertEqual(calls[path], 2)
                    self.assertEqual(dest.read_bytes(), OLE_BYTES)
                    self.assert_clean(dest)

    def test_bad_responses_keep_previous_file_and_leave_no_partial_download(self):
        routes = {
            "/attachments/truncated": truncate,
            "/attachments/login": lambda handler, _: reply(
                handler, b"<html><form>Sign in</form></html>", "text/html; charset=utf-8"),
            "/attachments/empty": lambda handler, _: reply(handler, b""),
        }
        with TemporaryDirectory() as directory, serve(routes) as (base, calls, _):
            dest = Path(directory) / "assignment.doc"
            dest.write_bytes(b"previous known file")
            for path in routes:
                with self.subTest(path=path):
                    self.assertFalse(self.fetch(base, path, dest)["ok"])
                    self.assertEqual(dest.read_bytes(), b"previous known file")
                    self.assert_clean(dest)
            self.assertEqual(calls["/attachments/truncated"], 2)


if __name__ == "__main__":
    main()

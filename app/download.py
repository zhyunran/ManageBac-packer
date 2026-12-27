"""文件下载模块 —— 把 ManageBac 上的附件/资料下载到本地。

【两类下载源】（均由 probe_files2.py 实测确认）
  1. 任务附件
       /attachments/<base64>      ← 加密重定向链接，浏览器访问即下载
       例：Pre-Physics_Homework2.pdf
  2. Files 网盘（课程资料）
       文件夹：/student/classes/{cid}/files/folder/{fid}
       文件：  https://...s3.cn-north-1.amazonaws.com.cn/...   ← 直链
       例：Introduction_Class_-_IDS10.pptx

下载通过 HTTP 进行，站点请求复用已登录的会话。
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
import urllib.error
import urllib.request
from http.client import IncompleteRead
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import cdp, config

log = logging.getLogger(__name__)

DESKTOP_NAME = "ManageBac 资料"

_SAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _progress():
    """延迟导入进度模块（避免循环依赖，也省得没下载时加载）。"""
    from . import dlprogress
    return dlprogress


def _human(n: float) -> str:
    """字节数转人话，只用于日志。"""
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _cleanup(tmp: Path) -> None:
    """删掉没下完的 .part，别让它被当成完整文件。"""
    try:
        if tmp.exists():
            tmp.unlink()
    except OSError as e:
        log.debug("清理未完成文件失败：%s（%s）", tmp, e)


def _origin(url: str) -> tuple:
    parts = urlparse(url)
    return parts.scheme, parts.hostname, parts.port or {"http": 80, "https": 443}.get(parts.scheme)


def is_school_url(url: str) -> bool:
    return _origin(url) == _origin(config.BASE_URL)


class _DownloadRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlparse(newurl).scheme not in {"http", "https"}:
            raise ValueError("下载重定向地址无效")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and _origin(req.full_url) == _origin(newurl):
            cookie = req.get_header("Cookie")
            if cookie:
                redirected.add_unredirected_header("Cookie", cookie)
        return redirected


def _opener() -> urllib.request.OpenerDirector:
    """下载用的 opener：与 httpclient 一致，默认不走系统代理。

    ★ 同一个坑：系统代理指向已关闭的本地加速器时，
      urllib 的默认 opener 会把请求送去那个死端口。
    """
    from . import httpclient as _hc
    return urllib.request.build_opener(_hc.no_proxy_handler(), _DownloadRedirect())


def desktop_dir() -> Path:
    """获取桌面路径（优先用 SHGetFolderPath，兼容 OneDrive 重定向）。"""
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(260)
        # CSIDL_DESKTOPDIRECTORY 返回当前用户实际使用的桌面。
        status = ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf)
        d = Path(buf.value)
        if status == 0 and d.is_absolute() and d.is_dir():
            return d
    except Exception:
        pass
    return Path.home() / "Desktop"


def download_root() -> Path:
    return desktop_dir() / DESKTOP_NAME


def materials_root(course: str = "") -> Path:
    # 复用桌面上已有的课程目录，保留原网站的子目录。
    root = download_root()
    return root / safe_name(course) if course else root


def assignment_root(tid: str = "", title: str = "") -> Path:
    root = download_root() / "作业"
    if not str(tid).isdigit():
        return root / safe_name(title)[:60] if title else root
    return root / (f"{safe_name(title)[:60].rstrip(' .')} ({tid})" if title else f"作业 {tid}")


def teams_root() -> Path:
    return download_root() / "Teams 附件"


def ec_download_root() -> Path:
    return teams_root() / "English Corner"


def safe_name(name: str, fallback: str = "file") -> str:
    """把文件名清理成 Windows 合法名称。"""
    n = _SAFE.sub("_", (name or "").strip()).strip(" .")
    n = re.sub(r"\s+", " ", n)
    if not n:
        n = fallback
    # 防止过长
    if len(n) > 150:
        stem, dot, ext = n.rpartition(".")
        n = (stem[:140] + dot + ext) if dot else n[:150]
    return n


def guess_name(url: str, text: str = "") -> str:
    """从链接与显示文本推断文件名。"""
    # 显示文本里常带 "文件名.pdf  137 KB"
    m = re.search(r"([^\s/\\]+\.(?:pdf|docx?|pptx?|xlsx?|zip|rar|7z|txt|csv|"
                  r"jpe?g|png|gif|mp4|mp3|mov|svg))", text or "", re.I)
    if m:
        return safe_name(m.group(1))

    path = unquote(urlparse(url).path)
    cand = Path(path).name
    if cand and "." in cand and len(cand) < 160:
        return safe_name(cand)

    # /attachments/<base64> → 尝试解出里面的文件路径
    if "/attachments/" in url:
        try:
            blob = url.split("/attachments/", 1)[1].split("?")[0]
            pad = "=" * (-len(blob) % 4)
            raw = base64.urlsafe_b64decode(blob + pad).decode("utf-8", "ignore")
            m2 = re.search(r"([^\"'/\\]+\.\w{2,5})", raw)
            if m2:
                return safe_name(m2.group(1))
            m3 = re.search(r'"filename"\s*:\s*"([^"]+)"', raw)
            if m3:
                return safe_name(m3.group(1))
        except Exception:
            pass

    return safe_name(Path(path).name or "download")


def browser_cookies() -> dict[str, str]:
    """取站点 Cookie。

     优先用**已保存的 HTTP 会话**（`data/session_cookies.json`）——
      这样完全不需要启动浏览器，下载瞬间开始。
      没有保存的会话时才退回浏览器方式。
    """
    # ---- 1. 已保存的 HTTP 会话（默认路径，最快）----
    try:
        from . import httpclient

        ck = httpclient.load_cookies()
        if ck:
            d = {c["name"]: c["value"] for c in ck if c.get("value")}
            if "_managebac_session" in d:
                return d
    except Exception as e:
        log.info("读取已保存会话失败，改用浏览器：%s", e)

    # ---- 2. 退回浏览器 ----
    session = cdp.Session(headless=True)
    try:
        session.open()
        page = session.page()
        page.goto(f"{config.BASE_URL}/student/home")
        page.wait_for_timeout(600)
        raw = page.eval("""
          (() => {
            const m = {};
            document.cookie.split(';').forEach(s => {
              const i = s.indexOf('=');
              if (i > 0) m[s.slice(0,i).trim()] = s.slice(i+1).trim();
            });
            return JSON.stringify(m);
          })()
        """)
        import json as _json
        return _json.loads(raw) if raw else {}
    except Exception:
        return {}
    finally:
        session.close()


class _IncompleteDownload(Exception):
    pass


def download_one(url: str, dest: Path, cookies: dict[str, str] | None = None, *,
                 timeout: int = 30) -> dict:
    """跟随附件重定向，核对并完成落盘。临时连接失败时再试一次。"""
    progress = _progress()
    dest = Path(dest)
    owner = progress.begin(1)
    if not progress.claim(dest):
        if owner:
            progress.end(ok=False)
        return {"ok": False, "busy": True, "error": "这个文件正在下载中，请等它完成"}

    tmp = dest.with_name(dest.name + ".part")
    ok = False
    began_file = False
    error = ""
    started = time.monotonic()
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/153.0.0.0 Safari/537.36 Edg/153.0.0.0"),
            "Accept": "*/*",
        })
        if is_school_url(url):
            req.add_header("Referer", f"{config.BASE_URL}/student/home")
            if cookies:
                req.add_unredirected_header("Cookie", "; ".join(f"{key}={value}" for key, value in cookies.items()))
        if req.type not in {"http", "https"}:
            raise ValueError("下载地址无效")

        opener = _opener()
        for attempt in range(2):
            try:
                with opener.open(req, timeout=timeout) as response:
                    content_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    if content_type in {"text/html", "application/xhtml+xml"} and dest.suffix.lower() not in {".html", ".htm"}:
                        error = "文件地址返回了网页，可能需要重新登录 ManageBac"
                        break
                    try:
                        total = int(response.headers.get("Content-Length") or 0)
                    except (TypeError, ValueError):
                        total = 0

                    if total > 0 and dest.is_file() and dest.stat().st_size == total:
                        progress.note_skipped()
                        ok = True
                        return {"ok": True, "path": str(dest), "size": total, "skipped": True}

                    dest.parent.mkdir(parents=True, exist_ok=True)
                    progress.file_begin(dest.name, size=total, advance=not began_file)
                    began_file = True
                    done = 0
                    with tmp.open("wb") as stream:
                        while chunk := response.read(64 * 1024):
                            stream.write(chunk)
                            done += len(chunk)
                            progress.add(len(chunk))
                    if done == 0 or (total > 0 and done != total):
                        raise _IncompleteDownload()

                tmp.replace(dest)
                ok = True
                elapsed = max(0.001, time.monotonic() - started)
                log.info("下载完成：%s（%s，用时 %.1f 秒）", dest.name, _human(done), elapsed)
                return {"ok": True, "path": str(dest), "size": done}
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code in {401, 403}:
                    error = f"附件访问被拒绝（HTTP {exc.code}），请检查 ManageBac 登录状态和文件权限"
                else:
                    error = f"附件服务器返回 HTTP {exc.code}"
                if exc.code not in {502, 503, 504}:
                    break
            except (ConnectionError, TimeoutError, IncompleteRead, _IncompleteDownload):
                error = "与附件服务器的连接中断，文件未下载完整"
            except urllib.error.URLError as exc:
                error = "暂时无法连接附件服务器"
                if not isinstance(exc.reason, (ConnectionError, TimeoutError)):
                    break
            if attempt == 0:
                _cleanup(tmp)
                log.info("附件第一次下载未完成，正在重试：%s", dest.name)
    except Exception as exc:
        error = "下载未完成，请检查下载目录或稍后重试"
        log.warning("下载失败（%s）：%s —— %s", type(exc).__name__, dest.name, exc)
    finally:
        if not ok:
            _cleanup(tmp)
            progress.note_failed()
        progress.release(dest)
        if owner:
            progress.end(ok=ok, error=error if not ok else "")

    log.warning("下载失败：%s（%s）", dest.name, error)
    return {"ok": False, "error": error}


def download_all(items: list[dict], dest_dir: Path) -> list[dict]:
    """批量下载（自动读取 Cookie，复用同一会话）。

    整批共用一个进度会话：界面上会显示「(3/8) 文件名 · 45% · 1.2 MB/s · 剩余 8 秒」。
    """
    progress = _progress()
    todo = [it for it in items if (it.get("url") or "").strip()]
    owner = progress.begin(len(todo))
    results: list[dict] = []
    used: set[str] = set()

    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        cookies = browser_cookies()
        for it in items:
            url = (it.get("url") or "").strip()
            if not url:
                continue
            name = safe_name(it.get("name") or guess_name(url, it.get("text", "")))
            stem, dot, ext = name.rpartition(".")
            base = stem if dot else name
            ext = ("." + ext) if dot else ""
            cand, i = name, 1
            while cand.lower() in used:
                cand = f"{base} ({i}){ext}"
                i += 1
            used.add(cand.lower())

            dest = dest_dir / cand
            results.append({"name": cand, **download_one(url, dest, cookies)})
    finally:
        if owner:
            st = progress.snapshot()
            progress.end(ok=st.get("failed", 0) == 0)
    return results


def list_files(cid: str, folder_id: str | None = None) -> list[dict]:
    """列出课程 Files 里的文件与文件夹。

    folder_id 为空 → 根目录；否则列出该文件夹。
    """
    session = cdp.Session(headless=True)
    try:
        session.open()
        page = session.page()

        if folder_id:
            url = f"{config.BASE_URL}/student/classes/{cid}/files/folder/{folder_id}"
        else:
            url = f"{config.BASE_URL}/student/classes/{cid}/files"
        page.goto(url)
        page.wait_for_timeout(4000)

        js = """
        (() => {
          const out = [];
          const seen = new Set();
          document.querySelectorAll('a').forEach(a => {
            const h = a.getAttribute('href') || '';
            const t = (a.innerText || '').trim();
            if (!h || !t) return;
            const isFolder = /\\/files\\/folder\\/\\d+/.test(h);
            const isFile = /s3[^\\s]*amazonaws\\.com[^\\s]*|\\/files\\/file\\/\\d+|\\.(pdf|docx?|pptx?|xlsx?|zip|jpe?g|png|mp4)$/i.test(h);
            if (!isFolder && !isFile) return;
            const key = h + '|' + t;
            if (seen.has(key)) return;
            seen.add(key);
            let name = t.split('\\n')[0].trim();
            let size = '';
            const m = t.match(/\\d+(?:\\.\\d+)?\\s*(?:B|KB|MB|GB)/i);
            if (m) size = m[0];
            out.push({url: h, name: name, size: size,
                      kind: isFolder ? 'folder' : 'file',
                      folderId: (h.match(/folder\\/(\\d+)/) || [])[1] || ''});
          });
          return JSON.stringify(out);
        })()
        """
        raw = page.eval(js)
        items = json.loads(raw) if raw else []

        for it in items:
            u = it["url"]
            if u.startswith("/"):
                it["url"] = config.BASE_URL + u
        return items
    except Exception as e:
        log.warning("列举文件失败：%s", e)
        return []
    finally:
        session.close()


def list_course_files(cid: str, folder_id: str | None = None) -> list[dict]:
    """list_files 的别名，语义更清晰。"""
    return list_files(cid, folder_id)


# ==================================================================
# 任务附件：按需抓取并下载
# ==================================================================

def task_attachments(cid: str, tid: str) -> list[dict]:
    """读取某个任务的附件列表（不下载）。"""
    session = cdp.Session(headless=True)
    try:
        session.open()
        page = session.page()
        page.goto(f"{config.BASE_URL}/student/classes/{cid}/core_tasks/{tid}")
        page.wait_for_timeout(2600)

        js = """
        (() => {
          const out = [];
          const seen = new Set();
          document.querySelectorAll('a').forEach(a => {
            const h = a.getAttribute('href') || '';
            const t = (a.innerText || '').trim();
            if (!/\\/attachments\\//i.test(h)) return;
            if (seen.has(h)) return;
            seen.add(h);
            let name = t.split('\\n')[0].trim();
            if (!name) name = (h.split('/').pop() || '').slice(0, 60);
            let size = '';
            const m = t.match(/\\d+(?:\\.\\d+)?\\s*(?:B|KB|MB|GB)/i);
            if (m) size = m[0];
            out.push({url: h, name: name, size: size, kind: 'attachment'});
          });
          return JSON.stringify(out);
        })()
        """
        raw = page.eval(js)
        items = json.loads(raw) if raw else []
        for it in items:
            u = it["url"]
            if u.startswith("/"):
                it["url"] = config.BASE_URL + u
        return items
    except Exception as e:
        log.warning("读取任务附件失败：%s", e)
        return []
    finally:
        session.close()


def download_task(cid: str, tid: str, title: str = "") -> dict:
    """下载某个任务的**全部附件**（供 UI 一键调用）。

    保存到桌面「ManageBac 资料」的「作业」。
    """
    items = task_attachments(cid, tid)
    if not items:
        return {"ok": False, "error": "该任务没有附件", "count": 0,
                "files": []}

    folder = assignment_root(tid, title)
    results = download_all(items, dest_dir=folder)
    ok_n = sum(1 for r in results if r["ok"])
    return {
        "ok": ok_n > 0,
        "count": ok_n,
        "total": len(results),
        "folder": str(folder.resolve()),
        "files": [{"name": r["name"], "ok": r["ok"], "size": r.get("size"),
                   "error": r.get("error")} for r in results],
    }


def download_files(cid: str, cid_name: str = "") -> dict:
    """下载某门课程 Files 里的**全部文件**（不含子文件夹）。"""
    items = [x for x in list_files(cid) if x.get("kind") == "file"]
    if not items:
        return {"ok": False, "error": "Files 里没有可下载的文件", "count": 0}
    folder = materials_root(cid_name or f"class_{cid}")
    results = download_all(items, dest_dir=folder)
    ok_n = sum(1 for r in results if r["ok"])
    return {
        "ok": ok_n > 0,
        "count": ok_n,
        "total": len(results),
        "folder": str(folder.resolve()),
        "files": [{"name": r["name"], "ok": r["ok"], "size": r.get("size"),
                   "error": r.get("error")} for r in results],
    }


def open_folder(path: str = "") -> None:
    """常驻入口打开下载根目录，完成提示打开实际保存目录。"""
    import os

    root = download_root()
    if path:
        target = Path(path).resolve()
        if not target.is_relative_to(root.resolve()) or not target.is_dir():
            raise FileNotFoundError("下载文件夹不存在或已经移动")
    else:
        root.mkdir(parents=True, exist_ok=True)
        target = root
    os.startfile(str(target))  # noqa: S606

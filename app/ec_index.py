"""Local, per-PDF full-text index for the archived English Corner roster."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
import json
import logging
import sqlite3
from stat import S_ISREG
import threading
import unicodedata

from . import config, sp_download, teams_crawl, teams_files


DB_FILE = config.DATA_DIR / "ec_pdf_index.sqlite3"
_ROSTER = "english corner roster"
_JOB_LOCK = threading.Lock()
_active_job: tuple[tuple[str, str], threading.Event] | None = None
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Document:
    url: str
    name: str
    date: str


def _normalise(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def _documents(team_key: str, channel_key: str) -> list[_Document]:
    data = teams_crawl.load()
    for team in data.get("teams") or []:
        if teams_crawl._team_key(team) != team_key:
            continue
        for channel in team.get("channels") or []:
            if teams_crawl._channel_key(channel) != channel_key:
                continue
            if _normalise(channel.get("name") or "").casefold() != _ROSTER:
                break
            docs = {}
            for post in channel.get("posts") or []:
                posted = teams_crawl._post_time(post)
                date = posted.date().isoformat() if posted else post.get("time") or ""
                for message in (post, *(post.get("replies") or [])):
                    for attachment in message.get("attachments") or []:
                        url = (attachment.get("url") or "").strip()
                        name = (attachment.get("name") or "").strip()
                        if url and (sp_download.is_pdf_name(name) or sp_download.is_pdf_name(url)):
                            docs.setdefault(url, _Document(url, name or "EC Roster.pdf", date))
            return list(docs.values())
        break
    raise ValueError("未在本地 Teams 归档找到这个 English Corner 名单频道")


@contextmanager
def _database():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_FILE, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS documents (
                team_key TEXT NOT NULL,
                channel_key TEXT NOT NULL,
                url TEXT NOT NULL,
                state TEXT NOT NULL,
                pages TEXT NOT NULL,
                login_url TEXT NOT NULL,
                local_revision TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (team_key, channel_key, url)
            )
        """)
        if not _has_local_revision(db):
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not _has_local_revision(db):
                    db.execute("ALTER TABLE documents ADD COLUMN local_revision TEXT NOT NULL DEFAULT ''")
        yield db
    finally:
        db.close()


def _has_local_revision(db: sqlite3.Connection) -> bool:
    return any(row["name"] == "local_revision" for row in db.execute("PRAGMA table_info(documents)"))


def _entries(db: sqlite3.Connection, scope: tuple[str, str], *, with_pages=False) -> dict:
    columns = "url, state, login_url, local_revision" + (", pages" if with_pages else "")
    rows = db.execute(f"SELECT {columns} FROM documents WHERE team_key=? AND channel_key=?", scope)
    return {row["url"]: row for row in rows}


def _running(scope: tuple[str, str]) -> bool:
    with _JOB_LOCK:
        return _active_job is not None and _active_job[0] == scope


def _snapshot(scope: tuple[str, str], documents: list[_Document]) -> dict:
    with _database() as db:
        entries = _entries(db, scope)
    counts = {"indexed": 0, "partial": 0, "failed": 0, "blocked": 0}
    login_url = ""
    for doc in documents:
        row = entries.get(doc.url)
        if row:
            counts[row["state"]] += 1
            login_url = login_url or row["login_url"]
    processed = sum(counts.values())
    result = {"ok": True, "total": len(documents), **counts,
              "pending": len(documents) - processed, "running": _running(scope),
              "processed": processed}
    if login_url:
        result["login_url"] = login_url
    return result


def status(team_key: str, channel_key: str) -> dict:
    scope = (team_key, channel_key)
    try:
        return _snapshot(scope, _documents(*scope))
    except ValueError as exc:
        error = str(exc)
    except (OSError, sqlite3.Error) as exc:
        log.warning("无法读取 EC PDF 索引（%s）", type(exc).__name__)
        error = "无法读取 EC 名单索引"
    return {"ok": False, "total": 0, "indexed": 0, "partial": 0, "failed": 0,
            "blocked": 0, "pending": 0, "running": _running(scope), "processed": 0, "error": error}


def _source_offset(text: str, folded_offset: int) -> int:
    for i, char in enumerate(text):
        folded_offset -= len(char.casefold())
        if folded_offset < 0:
            return i
    return len(text)


def _snippet(text: str, phrase: str) -> str | None:
    folded = text.casefold()
    offset = folded.find(phrase)
    if offset == -1:
        return None
    end = offset + len(phrase)
    if len(text) != len(folded):
        offset = _source_offset(text, offset)
        end = _source_offset(text, end - 1) + 1
    left, right = max(0, offset - 40), min(len(text), end + 40)
    return ("…" if left else "") + text[left:right] + ("…" if right < len(text) else "")


def search(team_key: str, channel_key: str, query: str) -> dict:
    scope = (team_key, channel_key)
    phrase = _normalise(query).casefold()
    results = []
    try:
        documents = _documents(*scope)
        if phrase:
            with _database() as db:
                entries = _entries(db, scope, with_pages=True)
            for doc in documents:
                row = entries.get(doc.url)
                if not row or row["state"] not in {"indexed", "partial"}:
                    continue
                for i, page in enumerate(json.loads(row["pages"]), 1):
                    snippet = _snippet(page, phrase)
                    if snippet is not None:
                        results.append({"url": doc.url, "name": doc.name, "date": doc.date,
                                        "page": i, "snippet": snippet})
                        break
        return {"ok": True, "results": results}
    except ValueError as exc:
        return {"ok": False, "results": [], "error": str(exc)}
    except (OSError, sqlite3.Error) as exc:
        log.warning("无法搜索 EC PDF 索引（%s）", type(exc).__name__)
        return {"ok": False, "results": [], "error": "无法搜索 EC 名单索引"}


def _checkpoint(db: sqlite3.Connection, scope: tuple[str, str], url: str, state: str,
                pages: list[str] | None = None, login_url: str = "", local_revision: str = "") -> None:
    with db:
        db.execute("""
            INSERT INTO documents(team_key, channel_key, url, state, pages, login_url, local_revision)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(team_key, channel_key, url) DO UPDATE SET
                state = CASE WHEN documents.state = 'partial' AND excluded.state IN ('blocked', 'failed')
                             THEN documents.state ELSE excluded.state END,
                pages = CASE WHEN documents.state = 'partial' AND excluded.state IN ('blocked', 'failed')
                             THEN documents.pages ELSE excluded.pages END,
                local_revision = CASE WHEN documents.state = 'partial' AND excluded.state IN ('blocked', 'failed')
                                      THEN documents.local_revision ELSE excluded.local_revision END,
                login_url = excluded.login_url
        """, (*scope, url, state, json.dumps(pages or [], ensure_ascii=False), login_url, local_revision))


def _read_pdf(path: Path) -> tuple[str, list[str]]:
    from . import ec_pdf_text

    result = ec_pdf_text.extract_pages(path)
    pages = [_normalise(page) for page in result.get("pages") or []]
    if not any(pages):
        return "failed", []
    coverage = "partial" if result.get("unreadable_pages") or result.get("error") else "indexed"
    return coverage, pages


def _download_scope(url: str) -> str:
    return teams_files.sharepoint_login_site(url) or urlsplit(url).netloc.casefold()


def _local_revision(path: Path | None) -> str:
    if path is not None:
        try:
            info = path.stat()
        except OSError:
            return ""
        if S_ISREG(info.st_mode):
            return f"{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"
    return ""


def _index_documents(scope: tuple[str, str], docs: list[_Document], stop: threading.Event) -> None:
    with ExitStack() as stack:
        db = stack.enter_context(_database())
        entries = _entries(db, scope)
        reader = None
        auth_gates = {}
        scratch = None
        for doc in docs:
            if stop.is_set():
                break
            saved = entries.get(doc.url)
            local = teams_files.attachment_path(doc.url, doc.name)
            local_revision = _local_revision(local)
            if saved and saved["state"] == "indexed" and (
                not local_revision or local_revision == saved["local_revision"]
            ):
                continue
            if local_revision and local is not None:
                state, pages = _read_pdf(local)
                if _local_revision(local) != local_revision:
                    continue  # 下载过程中替换的 PDF 会在下一次更新时完整重读。
                if pages:
                    _checkpoint(db, scope, doc.url, state, pages, local_revision=local_revision)
                    continue

            site = _download_scope(doc.url)
            if site in auth_gates:
                _checkpoint(db, scope, doc.url, "blocked", login_url=auth_gates[site])
                continue
            if reader is None:
                reader = stack.enter_context(teams_files.AttachmentReader())
                scratch = Path(stack.enter_context(TemporaryDirectory(prefix="mbpk-ec-"))) / "roster.pdf"
            try:
                fetched = reader.download(doc.url, scratch)
                if fetched.get("ok"):
                    state, pages = _read_pdf(scratch)
                    _checkpoint(db, scope, doc.url, state, pages)
                elif login_url := fetched.get("login_url"):
                    auth_gates[site] = login_url
                    _checkpoint(db, scope, doc.url, "blocked", login_url=login_url)
                else:
                    _checkpoint(db, scope, doc.url, "failed")
            finally:
                scratch.unlink(missing_ok=True)


def run(team_key: str, channel_key: str) -> dict:
    """Index pending PDFs; existing text stays searchable throughout the job."""
    global _active_job
    scope = (team_key, channel_key)
    try:
        documents = _documents(*scope)
    except (ValueError, OSError):
        return status(*scope)
    with _JOB_LOCK:
        busy = _active_job is not None
        if not busy:
            stop = threading.Event()
            _active_job = (scope, stop)
    if busy:
        return {**status(*scope), "ok": False, "error": "正在处理另一个 EC 名单索引任务"}
    try:
        _index_documents(scope, documents, stop)
    except Exception as exc:
        log.warning("EC 名单索引暂停（%s）", type(exc).__name__)
        error = "本次名单索引中断，已经保存的结果仍可搜索"
    else:
        error = ""
    finally:
        with _JOB_LOCK:
            _active_job = None
    result = status(*scope)
    if error:
        result.update(ok=False, error=error)
    return result


def cancel(team_key: str, channel_key: str) -> dict:
    with _JOB_LOCK:
        if _active_job and _active_job[0] == (team_key, channel_key):
            _active_job[1].set()
    return {"ok": True}

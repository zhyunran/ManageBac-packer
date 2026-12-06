"""本地存储：缓存最近一次抓取结果 + SQLite 成绩历史。"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import config

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS grades (id          INTEGER PRIMARY KEY AUTOINCREMENT,
    seen_at     TEXT NOT NULL,
    course      TEXT NOT NULL,
    name        TEXT NOT NULL,
    score       TEXT,
    max_score   TEXT,
    percent     REAL,
    gpa         REAL,
    category    TEXT,
    due_date    TEXT,
    submitted   INTEGER DEFAULT 0,
    overdue     INTEGER DEFAULT 0,
    url         TEXT,
    UNIQUE(course, name, due_date)
);
CREATE INDEX IF NOT EXISTS idx_grades_course ON grades(course);

CREATE TABLE IF NOT EXISTS snapshots (id          INTEGER PRIMARY KEY AUTOINCREMENT,
    taken_at    TEXT NOT NULL,
    overall_gpa REAL,
    payload     TEXT
);

CREATE TABLE IF NOT EXISTS gpa_daily (
    day         TEXT PRIMARY KEY,      -- YYYY-MM-DD，一天一条
    percent     REAL,                  -- 当天界面显示的百分制总评
    value       REAL,                  -- 同一份百分数按档位表换算的 4.0 值
    captured_at TEXT NOT NULL,         -- 最后一次写入时间
    rounds      INTEGER DEFAULT 1);    -- 当天写了多少次（刷新次数）
"""


# ---------- 通用：原子写 JSON ----------

def write_json_atomic(path, payload, *, backup: bool = True,
                      compact: bool = False) -> bool:
    """把 payload 原子地写成 JSON 文件。成功返回 True。

    ★ 为什么要统一走这里：
      `path.write_text(...)` 直接写会在「写一半被杀进程 / 断电 / 盘满」时
      留下**截断的 JSON**。而这类状态文件多数是「读完 → 改 → 写回」，
      下次启动读到截断文件又会被 except 兜成空，然后把这个空写回去 ——
      数据就这么静默没了（teams_crawl.json 的 121KB 历史就是这么暴露的）。

      新内容和备份分别写到同目录临时文件。发布新内容前保留当前文件，
      这样读取者在替换失败时仍能读取上一次保存的内容。

    backup=False 时不留 .bak（用于可重算的临时产物）。
    compact=True 时输出紧凑 JSON（给浏览器 Preferences 这类
    原本就是紧凑格式的文件用，避免把文件撑大）。
    """
    p = Path(path)
    suffix = f"tmp.{os.getpid()}.{threading.get_ident()}"
    tmp = p.parent / f"{p.name}.{suffix}"
    backup_file = p.parent / f"{p.name}.bak"
    backup_tmp = p.parent / f"{backup_file.name}.{suffix}"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if compact:
            text = json.dumps(payload, ensure_ascii=False,
                              separators=(",", ":"))
        else:
            text = json.dumps(payload, ensure_ascii=False, indent=1)
        tmp.write_text(text, encoding="utf-8")
        backup_ready = False
        if backup and p.exists():
            try:
                shutil.copyfile(p, backup_tmp)
                backup_ready = True
            except OSError:
                pass
        os.replace(tmp, p)
        if backup_ready:
            try:
                os.replace(backup_tmp, backup_file)
            except OSError:
                pass
        return True
    except Exception as e:
        log.warning("原子写入失败（%s）：%s", p.name, e)
        return False
    finally:
        for temporary in (tmp, backup_tmp):
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


# ---------- 缓存 ----------

def save_cache(payload: dict) -> None:
    """原子写入缓存，并保留一次备份供启动时恢复。"""
    config.ensure_dirs()
    write_json_atomic(config.CACHE_FILE, payload)


def load_cache() -> dict | None:
    """读取缓存；主文件损坏或缺失时回退到 .bak。"""
    target = config.CACHE_FILE
    for f in (target, target.parent / f"{target.name}.bak"):
        if not f.exists():
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(data, dict) and (data.get("tasks") or data.get("courses")):
                return data
        except Exception:
            continue
    return None


# ---------- 数据库 ----------

#  数据库健康状态：最近一次操作遇到的严重问题（"" = 正常）。
#  用途：成绩历史库是**唯一副本**，坏了必须让界面能如实说出来，
#        而不是只写一条 debug 日志（默认级别根本看不到）。
DB_HEALTH: dict = {"ok": True, "note": "", "checked_at": ""}


def _db_backup_daily() -> None:
    """每天给 grades.db 留一份 .bak（用 sqlite 自己的 backup API，热备安全）。

    为什么不用 copy：数据库可能有未落盘的 WAL/页缓存，直接复制文件
    可能拿到不一致的快照。`sqlite3.Connection.backup()` 是官方热备方式。
    """
    if not config.DB_FILE.exists():
        return
    day = datetime.now().strftime("%Y%m%d")
    marker = config.DB_FILE.with_name(f"grades.db.bak.{day}")
    if marker.exists():
        return                      # 今天已经备过
    try:
        #  先清掉更早的备份，避免 data/ 越攒越多
        for old in config.DB_FILE.parent.glob("grades.db.bak.*"):
            if old.name != marker.name:
                try:
                    old.unlink()
                except Exception:
                    pass
        src = sqlite3.connect(config.DB_FILE)
        try:
            dst = sqlite3.connect(marker)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        log.info("成绩库已备份：%s", marker.name)
    except Exception as e:
        log.warning("成绩库备份失败：%s", e)


def _connect() -> sqlite3.Connection:
    config.ensure_dirs()
    try:
        conn = sqlite3.connect(config.DB_FILE, timeout=5.0)
    except Exception as e:
        DB_HEALTH.update(ok=False, note=f"打不开成绩库：{e}",
                         checked_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        raise
    try:
        #  并发写时不至于立刻 "database is locked"
        conn.execute("PRAGMA busy_timeout = 5000")
    except Exception:
        pass
    try:
        conn.executescript(_SCHEMA)
    except Exception as e:
        #  建表都失败 = 库坏了（截断 / 非 sqlite 文件）。留下证据再抛，
        #  不要静默当成「没有历史」。
        try:
            conn.close()
        except Exception:
            pass
        DB_HEALTH.update(ok=False, note=f"成绩库结构异常：{e}",
                         checked_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        log.warning("成绩库不可用（%s）：%s", config.DB_FILE.name, e)
        raise
    _db_backup_daily()
    return conn


def _ensure_recall_column(conn) -> None:
    """给已有库补上 recalled / recalled_at 两列（幂等）。"""
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(grades)")}
        if "recalled" not in cols:
            conn.execute("ALTER TABLE grades ADD COLUMN "
                         "recalled INTEGER NOT NULL DEFAULT 0")
            log.info("成绩库迁移：已加 recalled 列")
        if "recalled_at" not in cols:
            conn.execute("ALTER TABLE grades ADD COLUMN recalled_at TEXT DEFAULT ''")
            log.info("成绩库迁移：已加 recalled_at 列")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_grades_recalled "
                     "ON grades(recalled)")
        #  变动历史表跟着一起建：即使还没发生改动，表也要存在，
        #  否则「查这条什么时候变过」时连表都查不到。
        conn.execute(
            "CREATE TABLE IF NOT EXISTS grade_history ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " seen_at TEXT, course TEXT, name TEXT, due_date TEXT,"
            " old_score TEXT, new_score TEXT, old_gpa REAL, new_gpa REAL)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_gh_task "
                     "ON grade_history(course, name)")
    except Exception as e:
        log.warning("成绩库迁移 recalled 列失败：%s", e)


#  最近一次抓取里被判定为「收回」的成绩 [(course, name), ...]
LAST_RECALLED: list = []


def _record_grade_history(conn, now, course, name, due, old_score, score, old_gpa, gpa):
    try:
        conn.execute(
            "INSERT INTO grade_history"
            "(seen_at, course, name, due_date, old_score, new_score, old_gpa, new_gpa)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (now, course, name, due, old_score, score, old_gpa, gpa))
    except sqlite3.Error as e:
        log.debug("写成绩变动历史失败：%s", e)


def _mark_recalled(conn, complete_tasks: dict, now: str) -> list:
    """用确认完整的任务列表识别缺失的任务或明确显示为未评分的成绩。"""
    hit: list = []
    for course, tasks in complete_tasks.items():
        by_url = {t.url: t for t in tasks if t.url}
        by_name = {t.title.strip(): t for t in tasks if t.title}
        prior = conn.execute(
            "SELECT id, name, url, due_date, score, gpa FROM grades "
            "WHERE course=? AND recalled=0 AND (gpa IS NOT NULL OR percent IS NOT NULL)",
            (course,)).fetchall()
        for row_id, name, url, due, old_score, old_gpa in prior:
            task = by_url.get(url) or by_name.get(name.strip())
            if task is not None and not getattr(task, "grade_unpublished", False):
                continue
            if task is not None and url and task.url and task.url != url:
                continue
            score = task.score if task is not None else "已收回（曾登记过成绩）"
            conn.execute(
                "UPDATE grades SET recalled=1, recalled_at=?, gpa=NULL, percent=NULL, score=? "
                "WHERE id=?", (now, score, row_id))
            _record_grade_history(conn, now, course, name, due, old_score, score, old_gpa, None)
            hit.append((course, name))
            log.info("成绩已收回：%s / %s（不再计入 GPA）", course[:28], name[:30])
    return hit


def record_grades(courses: list, *, complete_courses=()) -> int:
    """记录当前观测到的成绩，仅用确认完整的课程列表判断收回。"""
    from datetime import date
    from .gpa import parse_score, percent_to_gpa

    now = datetime.now().isoformat(timespec="seconds")
    today = date.today().isoformat()
    rows = 0
    complete_courses = set(complete_courses)
    # 整门课消失或任务列表变空没有成绩收回的证据。
    complete_tasks = {c.name: c.tasks for c in courses if c.name in complete_courses and c.tasks}

    LAST_RECALLED.clear()
    with closing(_connect()) as conn, conn:
        _ensure_recall_column(conn)
        for c in courses:
            for t in c.tasks or []:
                if getattr(t, "grade_unpublished", False):
                    continue

                max_score = str(t.score_max) if t.score_max is not None else ""
                score = t.score or (str(t.score_num) if t.score_num is not None else "")
                parsed = parse_score(score, max_score)
                if not (t.graded or t.score_num is not None or t.percent is not None or parsed.gpa is not None):
                    continue
                percent = t.percent if t.percent is not None else parsed.percent
                gpa_val = parsed.gpa
                if gpa_val is None and percent is not None:
                    gpa_val = percent_to_gpa(percent)

                due = (t.due_date or "")[:10] or today
                overdue = int(t.days_left is not None and t.days_left < 0 and not t.completed)
                try:
                    prev = conn.execute(
                        "SELECT score, gpa FROM grades WHERE course=? AND name=? AND due_date=?",
                        (c.name, t.title, due)).fetchone()
                    conn.execute("""
                        INSERT INTO grades
                            (seen_at, course, name, score, max_score, percent,
                             gpa, category, due_date, submitted, overdue, url)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(course, name, due_date) DO UPDATE SET
                            seen_at=excluded.seen_at,
                            score=excluded.score,
                            max_score=excluded.max_score,
                            percent=excluded.percent,
                            gpa=excluded.gpa,
                            submitted=excluded.submitted,
                            overdue=excluded.overdue,
                            url=COALESCE(NULLIF(excluded.url, ''), grades.url),
                            recalled=0,
                            recalled_at=''
                        """,
                        (now, c.name, t.title, score, max_score, percent, gpa_val,
                         t.category or t.kind or "", due, int(bool(t.submitted)), overdue, t.url or ""))
                    rows += 1
                except sqlite3.Error as e:
                    DB_HEALTH.update(ok=False, note=f"写入成绩失败：{e}",
                                     checked_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                    log.warning("写入成绩历史失败（%s）：%s", t.title, e)
                    continue
                if prev is not None and ((prev[0] or "") != score or prev[1] != gpa_val):
                    _record_grade_history(conn, now, c.name, t.title, due, prev[0], score, prev[1], gpa_val)
                    log.info("成绩变动：%s / %s  %r → %r", c.name[:20], t.title[:20], prev[0], score)

        hit = _mark_recalled(conn, complete_tasks, now)
    LAST_RECALLED.extend(hit)

    if rows:
        log.info("成绩历史：写入/更新 %d 条", rows)
    if hit:
        log.info("成绩历史：%d 条成绩已被收回，不再计入 GPA", len(hit))
    return rows


def record_snapshot(overall: float | None, payload: dict) -> None:
    with _connect() as conn:
        conn.execute("INSERT INTO snapshots (taken_at, overall_gpa, payload) VALUES (?,?,?)",
            (datetime.now().isoformat(timespec="seconds"), overall,
             json.dumps(payload, ensure_ascii=False)),
        )


def record_daily_gpa(percent: float | None = None,
                     value: float | None = None) -> None:
    """把「当天界面显示的数字」记成一条日记录。

    ★ 为什么要有这张表 ★

      以前所有历史数字都由成绩表反推。反推用的聚合方式与界面显示并不相同，
      同一天会出现两个数：界面显示 93.1%（4.00），图表算出 3.74。

      从现在起每天直接记下当天的数字 —— **一天一条，只记不推**。
      历史段仍由成绩推算（那是没有办法的办法），
      但要与记录段分开，各自用各自的数，不混在同一天里。

    同一刷新多次覆盖同一条（保留当天最后一次），并累加 rounds。

    ★★ value 必须由调用方传入「界面上那个 4.0 数字」★★

      曾经这里只收百分数，再内部调 percent_to_gpa() 换算 —— 那是错的：
      界面的 GPA 是「各科先各自换算成 4.0，再加权平均」，
      而 percent_to_gpa(平均百分数) 是「先平均，再按档位换算」。
      顺序不同结果就不同：93.1% 平均分 → 界面 3.71，
      而 percent_to_gpa(93.1) → 4.00。等于凭空把成绩抬高了。

      所以现在：显示的什么数就存什么数，一步换算都不做。
      percent 只作为同一时点的百分制参考一起存下来。
    """
    if percent is None and value is None:
        return
    pct = None
    try:
        if percent is not None:
            pct = float(percent)
    except (TypeError, ValueError):
        pct = None
    val = None
    try:
        if value is not None:
            val = round(float(value), 3)
    except (TypeError, ValueError):
        val = None
    if val is None:
        #  兼容：只有百分数时按档位表换算一次（调用方未提供显示值时）
        from .gpa import percent_to_gpa
        val = round(percent_to_gpa(pct), 3) if pct is not None else None
    if val is None:
        return
    val = max(0.0, min(4.0, val))

    day = datetime.now().strftime("%Y-%m-%d")
    with _connect() as conn:
        conn.execute(
            "INSERT INTO gpa_daily (day, percent, value, captured_at, rounds)"
            " VALUES (?,?,?,?,1)"
            " ON CONFLICT(day) DO UPDATE SET"
            "   percent=excluded.percent,"
            "   value=excluded.value,"
            "   captured_at=excluded.captured_at,"
            "   rounds=gpa_daily.rounds + 1",
            (day, pct, val, datetime.now().isoformat(timespec="seconds")),
        )


def daily_gpa_map() -> dict:
    """{日期: {"percent": .., "value": ..}} —— 每日记录（只读）。"""
    out: dict = {}
    try:
        with _connect() as conn:
            #  ★ 用位置下标：连接没有设置 row_factory，按列名取值会抛 TypeError，
            #    而这里又捕获了异常，表现就是「写进去了却读不出来」。
            for r in conn.execute(
                    "SELECT day, percent, value FROM gpa_daily ORDER BY day").fetchall():
                try:
                    out[str(r[0])] = {"percent": r[1], "value": r[2]}
                except (IndexError, TypeError):
                    continue
    except Exception:
        pass
    return out


def gpa_trend(course: str | None = None, limit: int = 40) -> list[tuple[str, float]]:
    """返回 (时间, 累积平均 GPA) 序列，用于画趋势线。"""
    with _connect() as conn:
        if course:
            cur = conn.execute("SELECT seen_at, gpa FROM grades WHERE course=? AND gpa IS NOT NULL"
                " ORDER BY seen_at ASC LIMIT ?", (course, limit))
        else:
            cur = conn.execute("SELECT seen_at, gpa FROM grades WHERE gpa IS NOT NULL"
                " ORDER BY seen_at ASC LIMIT ?", (limit,))
        rows = cur.fetchall()

    out: list[tuple[str, float]] = []
    acc: list[float] = []
    for seen_at, gpa in rows:
        acc.append(gpa)
        out.append((seen_at, round(sum(acc) / len(acc), 3)))
    return out


def db_path() -> Path:
    return config.DB_FILE


# ══════════ 数据清理（0.5.2）══════════
#
#  这项目从 0.3 一直用到现在，而 grades / snapshots 两张表
#  只增不减 —— 一学期下来会积到几万行。这里给个上限。
#
#  ★ 保留的是「最近」的，不是「最早」的 ——
#    趋势图看的是变化过程，旧到看不见就留着没用。

KEEP_GRADE_DAYS = 90        # 成绩明细留三个月
KEEP_GRADE_PER_COURSE = 200  # 每门课最多留这么多条
KEEP_SNAPSHOTS = 2000       # 总快照条数上限


def prune(verbose: bool = False) -> dict:
    """清掉过期的历史记录。返回 {grades, snapshots} 删掉多少条。

    安全设计：
      · 删之前先数一遍，删完再数一逼（写入失败时不会假报成功）
      · 任何异常都只记日志，不影响主流程
    """
    from datetime import timedelta

    out = {"grades": 0, "snapshots": 0}
    cutoff = (datetime.now() - timedelta(days=KEEP_GRADE_DAYS))
    cut_str = cutoff.isoformat(timespec="seconds")

    try:
        with _connect() as conn:
            # ① 超过保留期的
            cur = conn.execute(
                "DELETE FROM grades WHERE seen_at < ?", (cut_str,))
            out["grades"] += cur.rowcount or 0

            # ② 每门课只留最近 N 条
            cur = conn.execute(
                """DELETE FROM grades WHERE id NOT IN (
                     SELECT id FROM grades g2
                     WHERE g2.course = grades.course
                     ORDER BY g2.seen_at DESC LIMIT ?
                   )""", (KEEP_GRADE_PER_COURSE,))
            out["grades"] += cur.rowcount or 0

            # ③ 快照表同样只留最近 N 条
            cur = conn.execute(
                """DELETE FROM snapshots WHERE id NOT IN (
                     SELECT id FROM snapshots ORDER BY id DESC LIMIT ?
                   )""", (KEEP_SNAPSHOTS,))
            out["snapshots"] = cur.rowcount or 0
    except Exception as e:
        log.warning("清理历史记录失败（不影响使用）：%s", e)
        return out

    if out["grades"] or out["snapshots"]:
        log.info("历史清理：删了 %d 条成绩 / %d 条快照",
                 out["grades"], out["snapshots"])
    elif verbose:
        log.info("历史清理：无需清理")
    return out


def size_info() -> dict:
    """给「数据与备份」面板看：历史库多大、有多少行。

    由 widget.db_stats() 调用（界面启动体检 + 设置面板）。
    """
    out = {"bytes": 0, "grades": 0, "snapshots": 0,
           "oldest": "", "newest": ""}
    try:
        if config.DB_FILE.exists():
            out["bytes"] = config.DB_FILE.stat().st_size
        with _connect() as conn:
            out["grades"] = conn.execute(
                "SELECT COUNT(*) FROM grades").fetchone()[0]
            out["snapshots"] = conn.execute(
                "SELECT COUNT(*) FROM snapshots").fetchone()[0]
            r = conn.execute(
                "SELECT MIN(seen_at), MAX(seen_at) FROM grades").fetchone()
            if r:
                out["oldest"] = r[0] or ""
                out["newest"] = r[1] or ""
    except Exception as e:
        #  以前只写 debug（默认看不到）；读库失败是要能发现的
        DB_HEALTH.update(ok=False, note=f"读历史库统计失败：{e}",
                         checked_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        log.warning("读数据库大小失败：%s", e)
    return out

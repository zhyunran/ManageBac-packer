"""数据管道：抓取 → 计算 → 缓存。

所有抓取在**后台线程**执行；UI 只读内存快照，保证界面秒开。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from . import (cdp, config, digest, httpclient, manual_done,
               store, today_new)
from .lock import scrape_lock_ex
from .models import CategoryAverage, Course, Schedule, Task
from .scraper import Scraper, days_until, summarize_courses

log = logging.getLogger(__name__)

# ==================== 取数方式 ====================
# "http"  —— 纯 HTTP 请求（默认；几秒内、稳定、开机预热无负担）
# "browser" —— 通过独立会话读取页面（仅在 HTTP 失效时的退路）
FETCH_MODE = "http"

_lock = threading.Lock()
_schedule_lock = threading.Lock()
_schedule_last_forced = False

#  状态取值（0.5.2 从五个扩到七个）
#    idle         还没抓过
#    running      正在抓
#    ok           正常，有数据
#    empty        本次读到了成绩册，但还没有作业
#    partial      部分读到（少数课程没抓到，其余已更新）
#    unread       本次**没读到**（限速 / 网络错 / 解析失败），显示的是上次数据
#    need_login   需要重新登录
#
#  ★ 「本次没有内容」与「本次没读到」必须分开。
#    前者是「数据是新的，就是没任务」，后者是「这次白跑了」。
#    显示成同一句话，用户看到「没有待办」时不知道能不能信。
_state: dict = {
    "status": "idle",
    "message": "",
    "updated": "",
    "tasks": [],
    "courses": [],
    "summary": {},
    "schedule": Schedule().to_dict(),
    # ---- 自动刷新状态 ----
    "auto_refresh": True,
    "refreshing": False,
    "last_run_ts": 0.0,        # 上次抓取完成的时刻
    "next_run_ts": 0.0,        # 下次计划抓取的时刻
    # ---- 双时间轴（0.5.2）----
    #  「最近一次尝试」与「最近一次有内容」是两回事。
    #  分开记，界面才能说清楚「什么时候试过、为什么没成、现在看的是什么时候的数据」。
    "last_attempt_ts": 0.0,    # 最近一次尝试（不论成败）
    "last_attempt_ok": True,
    "last_attempt_error": "",
    # ---- 覆盖范围（0.5.2）----
    "coverage": {},
}


def _fmt_ts(ts: float) -> str:
    """时间戳 → 'YYYY-MM-DD HH:MM:SS'（给界面用，空值给空串）。"""
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def snapshot() -> dict:
    """返回当前数据 + 实时计算的倒计时。

    注意：返回值必须是**纯 JSON 可序列化**的（pywebview 传给 JS 时要序列化），
    因此这里把 Task / Course 对象转成 dict。
    """
    now = time.time()
    with _lock:
        auto = _state["auto_refresh"]
        nxt = _state["next_run_ts"]
        if auto and nxt > now:
            remain = int(round(nxt - now))
        else:
            remain = 0

        tasks = [
            t if isinstance(t, dict) else t.to_dict() for t in _state["tasks"]
        ]
        courses = [
            c if isinstance(c, dict) else c.to_dict() for c in _state["courses"]
        ]

        return {
            "status": _state["status"],
            "message": _state["message"],
            "updated": _state["updated"],
            "tasks": tasks,
            "courses": courses,
            "summary": dict(_state["summary"]),
            "schedule": dict(_state["schedule"]),
            "auto_refresh": auto,
            "interval": config.AUTO_REFRESH_SEC,
            "interval_text": config.AUTO_REFRESH_TEXT,
            "next_refresh_in": remain,
            "refreshing": _state["refreshing"],
            "login_error": _state.get("login_error", ""),
            "server_time": datetime.now().isoformat(timespec="seconds"),
            #  今日新增（成绩 / 作业）—— 界面紧随「全部待办」之后用
            "today_new": _today_new_safe(),
            #  给首次运行引导页用：学校网址（默认值）
            #   前端用它预填输入框，用户大多不用改
            "host": _host_of(config.BASE_URL),
            # ── 双时间轴 + 覆盖范围（0.5.2）──
            "last_attempt_at": _fmt_ts(_state["last_attempt_ts"]),
            "last_attempt_ok": bool(_state["last_attempt_ok"]),
            "last_attempt_error": _state["last_attempt_error"],
            "coverage": dict(_state["coverage"]),
        }


def _set(**kw) -> None:
    with _lock:
        _state.update(kw)


def _today_new_safe() -> dict:
    """读今日新增台账，失败时返回空结构。

    ★ 不能让它拖垮 snapshot() ——
      snapshot 每秒被前端调一次，这里出异常就是整个界面白屏。
    """
    empty = {"ok": True, "date": "", "grades": [], "tasks": [],
             "n_grades": 0, "n_tasks": 0}
    try:
        from . import today_new
        return today_new.current()
    except Exception as e:
        log.debug("读今日新增失败：%s", e)
        return empty


def _host_of(url: str) -> str:
    """从完整 URL 里取出域名部分（给引导页预填用）。

    'https://your-school.managebac.cn/student/home'
      → 'your-school.managebac.cn'
    """
    u = (url or "").strip()
    if not u:
        return ""
    u = u.split("://", 1)[-1]          # 去掉协议
    return u.split("/", 1)[0]          # 去掉路径


def _friendly_login_msg(raw: str) -> str:
    """把技术性的登录失败原因，翻译成用户能看懂的话。

     用户要求「集中处理，不要说让我自己跑某个脚本」。
      所以这里绝不再提「请运行 xxx.py」，改成说明现象 + 说明已经自动做了什么。
    """
    raw = raw or ""
    if any(k in raw for k in ("锁定", "锁")):
        return ("账号被学校系统临时锁定（通常是密码输错几次）。\n"
                "稍等一会儿会自动恢复，程序会自动重试。")
    if any(k in raw for k in ("不正确", "密码", "credential")):
        return ("账号或密码不正确。\n"
                "点「填写账号」重新填一次。注意邮箱域名容易写错。")
    if "风控" in raw or "webdriver" in raw:
        return "浏览器指纹被识别，正在换一种方式重试。"
    if "超时" in raw or "timeout" in raw.lower():
        return "登录超时（网络慢或学校网站忙）。稍后会自动重试。"
    if not raw:
        return "登录状态过期，正在自动重新登录……"
    return f"自动重新登录未成功：{raw}\n稍后会自动再试。"


# ------------------------------------------------- 手动完成标记

def apply_manual_marks() -> int:
    """把手动完成标记应用到**当前内存数据**（不重新抓取）。

    用户点「我已完成，不再提示」后立即调用 —— 让任务当场从待办消失，
    不必等下一轮 30 秒刷新。
    """
    with _lock:
        raw = list(_state["tasks"])
    if not raw:
        return 0

    objs = [t if isinstance(t, Task) else Task(**t) for t in raw]
    n = manual_done.apply(objs)

    # 同步到「课程明细」里的同名任务（两处显示必须一致）
    by_key: dict[str, Task] = {}
    for t in objs:
        k = manual_done.key_for(t.url, t.title, t.course)
        if k:
            by_key[k] = t

    with _lock:
        _state["tasks"] = objs
        for c in _state["courses"]:
            if not isinstance(c, Course):
                continue
            for ct in c.tasks:
                k = manual_done.key_for(ct.url, ct.title, ct.course)
                hit = by_key.get(k)
                if hit is not None:
                    ct.manual = hit.manual
                    ct.completed = hit.completed
    return n


def save_cache_now() -> None:
    """把当前内存状态立刻写入缓存（手动标记后持久化）。"""
    with _lock:
        payload = {
            "updated": _state["updated"],
            "partial": bool(_state["coverage"].get("courses_partial")) or _state["status"] == "partial",
            "courses_partial": list(_state["coverage"].get("courses_partial") or []),
            "tasks": [t if isinstance(t, dict) else t.to_dict()
                      for t in _state["tasks"]],
            "courses": [c if isinstance(c, dict) else c.to_dict()
                        for c in _state["courses"]],
            "summary": dict(_state["summary"]),
            "schedule": dict(_state["schedule"]),
        }
    try:
        store.save_cache(payload)
    except Exception as e:
        log.warning("写入手动标记后的缓存失败：%s", e)


# ---------------------------------------------------------------- 缓存

def _partial_message(names: list[str], courses: list[Course]) -> str:
    """使用户能区分整门课的任务列表不全和单个成绩暂时缺失。"""
    if not names:
        return "部分课程未完整读取，显示上次保存的成绩"
    first = names[0]
    label = first if len(first) <= 32 else first[:31] + "…"
    if len(names) > 1:
        return f"「{label}」等 {len(names)} 门课未读完整，缺失项沿用上次数据"
    if any(c.name == first and c.task_list_complete for c in courses):
        return f"「{label}」有成绩暂未确认，沿用上次成绩"
    return f"「{label}」任务列表未读完整，缺失项沿用上次数据"


def load_from_cache() -> bool:
    cached = store.load_cache()
    _restore_schedule(cached.get("schedule") if cached else None)
    if not cached:
        return False
    try:
        tasks = [Task(**t) for t in cached.get("tasks", [])]
        courses: list[Course] = []
        for raw in cached.get("courses", []):
            d = dict(raw)
            task_dicts = d.pop("tasks", [])
            d["categories"] = [CategoryAverage(**cat) for cat in d.get("categories") or []]
            course = Course(**d)
            course.tasks = [Task(**t) for t in task_dicts]
            courses.append(course)
        # 刷新前也要用缓存里已知的提交与成绩状态判定手动标记。
        manual_done.apply(tasks)
        manual_done.apply(t for c in courses for t in c.tasks)
        partial_names = (cached.get("courses_partial") or []) if cached.get("partial") else []
        _set(tasks=tasks, courses=courses,
            updated=cached.get("updated", ""),
            summary=summarize_courses(courses, (cached.get("summary") or {}).get("gpa_official")),
            status="partial" if cached.get("partial") else ("ok" if (tasks or courses) else "idle"),
            coverage={"courses_partial": partial_names},
            message=_partial_message(partial_names, courses) if cached.get("partial") else "",
        )
        return True
    except Exception as e:
        log.warning("缓存解析失败：%s", e)
        return False


# ---------------------------------------------------------------- 抓取

def _retain_cached_tasks(course: Course, previous: list[Task]) -> bool:
    """在任务或成绩未读到时沿用上一份已知数据。只修改用于显示的课程。"""
    retained = False
    old_by_key = {(t.url or t.title): t for t in previous}
    tasks = []
    for task in course.tasks:
        old = old_by_key.pop(task.url or task.title, None)
        explicit = course.task_list_complete and task.grade_unpublished
        if old and old.graded and not task.graded and not explicit:
            task = replace(task, graded=True, score=old.score, level=old.level,
                           percent=old.percent, score_num=old.score_num, score_max=old.score_max,
                           completed=True, grade_unpublished=False)
            retained = True
        tasks.append(task)
    if not course.task_list_complete and old_by_key:
        tasks.extend(replace(t, days_left=days_until(t.due_date)) for t in old_by_key.values())
        retained = True
    course.tasks = tasks
    return retained


def refresh_courses_only(
    names: list[str] | None = None,
    workers: int = 3,
) -> dict:
    """按需强制重抓指定课程的成绩（None = 全部课程）。

    【为什么需要】
      搜索是「我现在要确认这条作业到底多少分」的动作。老师登分之后还会改分，
      拿缓存回答就可能给出一个已经被改掉的旧分数。所以搜索前要把
      相关课程**重新抓一遍**。

      指定科目时只重抓那一门 —— 一门课约 2–3 秒，用户等得起；
      重抓全部则是 10–15 秒，所以没指定科目时才这么做。

    【为什么不另写一条取数路径】
      `_fetch_courses_parallel` 里已经包含了重试、限速冷却、成绩册与任务
      分开判断这些逻辑。搜索若自己再写一遍 HTTP 请求，两条路径迟早会漂移
      —— 到时又是「搜索页的成绩跟成绩页对不上」这种没人能查的 bug。

    【为什么重抓之后要重建 _state["tasks"]】
      课程更新后，首页任务列表仍是另一份数据。不重建的话，
      界面上其他页签仍是旧分数，只有搜索结果新 —— 同一屏里两个数字打架。

    返回：{"ok", "courses": [...], "changed": [...], "cooldown": 秒, "took_ms"}
    """
    with _lock:
        courses = [c for c in _state["courses"] if isinstance(c, Course)]
        if names:
            want = {(n or "").strip().casefold()
                    for n in names if (n or "").strip()}
            targets = [c for c in courses
                       if (c.name or "").strip().casefold() in want]
        else:
            targets = list(courses)

    if not targets:
        try:
            if load_from_cache():
                with _lock:
                    courses = [c for c in _state["courses"]
                               if isinstance(c, Course)]
                    if names:
                        targets = [
                            c for c in courses
                            if (c.name or "").strip().casefold()
                            in {(n or "").strip().casefold()
                                for n in names if (n or "").strip()}
                        ]
                    else:
                        targets = list(courses)
                if targets:
                    log.info("内存里没有课程数据，已从缓存载入 %d 门", len(targets))
        except Exception as e:
            log.debug("按需刷新前载入缓存失败：%s", e)

    if not targets:
        return {
            "ok": False, "courses": [], "changed": [], "cooldown": 0,
            "took_ms": 0,
            "error": "没有匹配的课程可刷新（课程列表可能还没读到）",
        }

    t0 = time.time()
    log.info("按需刷新成绩：%d 门课程（%s）", len(targets),
             "、".join(c.name for c in targets[:4])
             + ("…" if len(targets) > 4 else ""))

    before = {}
    for c in targets:
        before[c.name] = {(t.title or ""): (t.score or "") for t in c.tasks}

    # 读取期间仍可轮询旧快照。等所有目标课程处理完再连同汇总一起发布。
    refreshed = deepcopy(targets)
    try:
        _fetch_courses_parallel(refreshed, workers=workers, retain_cached=True)
    except Exception as e:
        log.warning("按需刷新失败：%s", e)
        return {
            "ok": False, "courses": [], "changed": [], "cooldown": 0,
            "took_ms": int((time.time() - t0) * 1000),
            "error": str(e),
        }

    with _lock:
        # 如果与此同时完成了一次全量更新，保留较新的课程。
        live_ids = {id(c) for c in _state["courses"]}
        replacements = {id(old): new for old, new in zip(targets, refreshed) if id(old) in live_ids}
        current = [replacements.get(id(c), c) for c in _state["courses"]]
        _state["courses"] = current
        _state["tasks"] = [t for c in current if isinstance(c, Course) for t in c.tasks]
        _state["summary"] = summarize_courses(
            [c for c in current if isinstance(c, Course)], _state["summary"].get("gpa_official"))

    apply_manual_marks()
    save_cache_now()

    changed = []
    for c in replacements.values():
        old = before.get(c.name, {})
        for t in c.tasks:
            title = t.title or ""
            new_score = t.score or ""
            if old.get(title, "") == new_score:
                continue
            changed.append({"course": c.name, "title": title,
                            "score": new_score})

    took = int((time.time() - t0) * 1000)
    cooldown = 0
    try:
        cooldown = int(httpclient.cooldown_remaining())
    except Exception:
        pass

    log.info("按需刷新完成：%d 门课程，%d 条分数有变化，%d 毫秒",
             len(targets), len(changed), took)
    return {
        "ok": True, "courses": [c.name for c in targets],
        "changed": changed[:40], "cooldown": cooldown,
        "took_ms": took, "error": "",
    }


#  本进程当前是否正在刷新（用于区分「自己还在跑」和「另一个窗口在跑」）
_refreshing = False


def _run_refresh() -> None:
    """执行一次完整抓取。

    用文件锁保证同一时刻只有一个进程使用独立读取会话
    （桌面小组件与网页版看板可能同时开着）。
    抢不到锁时改为直接读缓存，避免两边互抢导致失败。

    ★ 抢不到锁有两种性质完全不同的原因，必须分开说：
        · 别的进程正在抓 → 正常竞争，读缓存是对的，界面可以说「另一窗口正在抓取」
        · 锁文件本身开不了/写不了（权限、盘满、安全软件）→ **真故障**，
          以前这里也按「另一窗口正在抓取」处理，并且把状态置成 ok，
          于是界面显示一切正常、却永远停在旧数据上 —— 用户和日志都看不到问题。
    """
    global _refreshing
    with scrape_lock_ex(config.DATA_DIR / "scrape.lock") as lk:
        if not lk.acquired:
            if lk.last_error:
                log.warning("抓取锁不可用，本次没抓到数据：%s", lk.last_error)
                load_from_cache()
                _set(
                    status="unread",
                    message="本地锁文件不可用，本次没抓到数据，显示的是上次数据",
                )
                _set(
                    last_attempt_ts=time.time(),
                    last_attempt_ok=False,
                    last_attempt_error=f"抓取锁不可用：{lk.last_error}",
                )
                return
            if _refreshing:
                #  ★ 是本进程自己的刷新还在跑，**不要动状态** ★
                #    否则界面会以为这一轮已经结束（状态变 ok），
                #    实际还在抓，进度就从「刷新中」跳回正常，看着像没反应。
                log.info("本进程正在刷新，忽略这次重复请求")
                return
            log.info("另一个进程正在抓取，本次改为读取缓存")
            load_from_cache()
            _set(status="ok", message="另一窗口正在抓取，已显示最近数据")
            return

        _refreshing = True
        try:
            _run_refresh_locked()
        finally:
            _refreshing = False


def _retry(fn, label: str, tries: int = 3, default=None, delay: float = 1.2):
    """带重试地执行 fn（应对页面偶发未加载完）。

    全部失败时返回 default（默认 None），不抛异常打断整轮抓取。
    """
    import time as _t

    last: Exception | None = None
    for i in range(1, tries + 1):
        # 冷却中就别重试了 —— 重试只会继续 429
        if httpclient.cooldown_remaining() > 0:
            log.info("%s：检测到限速冷却，停止重试", label)
            break
        try:
            r = fn()
            if r:                    # 非空视为成功
                return r
            last = RuntimeError(f"{label} 返回空")
        except Exception as e:
            last = e
        if i < tries:
            log.info("%s 第 %d 次失败（%s），重试……", label, i, last)
            _t.sleep(delay * i)
    if last is not None and httpclient.cooldown_remaining() <= 0:
        log.warning("%s 重试 %d 次仍未成功：%s", label, tries, last)
    return default


def _has_overall(course: Course) -> bool:
    """区分明确的空总评和整个总评栏没读到。"""
    return bool(course.overall_level or course.overall_percent is not None
                or any(cat.name.strip().casefold() == "overall" for cat in course.categories))


def _fetch_courses_parallel(courses: list[Course], workers: int = 3, *,
                            retain_cached: bool = False) -> list[Task]:
    """并行抓取多门课程（仅 HTTP 模式）。

    每门课需要 3 次请求（主页 / core_tasks / units），串行 9 门课要 27 次
    往返。这里用线程池并行，把总耗时从约 60 秒压到约 15 秒。

     workers 保守设为 3 —— 并发太高会触发站点限速（429）。
    每个线程有**自己的** HttpSession（各自的 Cookie jar），
    因此不存在线程安全问题。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    log.info("并行抓取 %d 门课程（%d 线程）……", len(courses), workers)

    def one(course: Course) -> list[Task]:
        course.task_list_complete = False
        """抓一门课。失败重试（网络抖动时很常见）。

         每次重试都用**全新**的 HttpSession 与全新 probe —— 因为 scraper 会把
           结果写进 course 对象，复用可能残留半截数据。

        ★★ 门槛修正（重要）★★
          这里原来写的是：

              sc.fetch_course_detail(probe)
              if probe.tasks:                      # ← 必须拿到任务
                  course.tasks = probe.tasks
                  course.categories = probe.categories or course.categories
                  if probe.overall_level: ...      # ← 分类与总评都在这道门内
                  if probe.overall_percent is not None: ...

          后果：**/units 成功、分类与总评都解出来了，只要任务页没抓到，
          这些成绩就被整段丢掉。** 例如，某门课的 /units 有总评，但主页与 /core_tasks 双双
          SSL 超时 → probe.tasks 为空 → 成绩被丢 → 界面上那门课一直没有
          成绩，GPA 自然算不出来。而失败只往 report["notes"] 里写一行，
          用户完全看不到。

          「有没有任务」和「有没有成绩」是**两件独立的事**：
          一门课可以抓不到任何任务，但成绩册读得到（反之亦然）。
          所以改成分别判断：各自有数据就各自写回。

        注意：部分课程**本来就没有 core task**（例如 Politics、
        IDS Big History）—— 返回 0 属于正常，这里不打 WARNING，
        只记 DEBUG，避免日志里出现误导性的「失败」。
        """
        last: Exception | None = None
        attempts = (1, 2, 3)
        for attempt in attempts:
            # 已经进冷却了就别再开新会话 —— 只会继续 429
            if httpclient.cooldown_remaining() > 0:
                log.debug("%s：限速冷却中，跳过", course.name)
                return []
            s = httpclient.HttpSession(auto_login_on_demand=False)
            try:
                s.open()
                if s.rate_limited:
                    return []
                sc = Scraper(s)
                probe = Course(
                    name=course.name,
                    url=course.url,
                    class_id=course.class_id,
                )
                sc.fetch_course_detail(probe)
                course.task_list_complete = probe.task_list_complete
                #  任务拿到了就并入；成绩册可能同时带回来，所以下面几项单独判
                if probe.tasks:
                    if retain_cached:
                        _retain_cached_tasks(probe, course.tasks)
                    course.tasks = probe.tasks
                    course.teacher = probe.teacher or course.teacher
                if probe.categories:
                    course.categories = probe.categories
                    if (probe.submitted_count or probe.late_count
                            or probe.pending_count):
                        course.submitted_count = probe.submitted_count
                        course.late_count = probe.late_count
                        course.pending_count = probe.pending_count
                # 同一次观测的等级和分数始终一起替换，不能把新 B 与旧 A 的百分数拼起来。
                if _has_overall(probe):
                    course.overall_level = probe.overall_level
                    course.overall_percent = probe.overall_percent
                if probe.tasks:
                    return course.tasks
                #  ★ 没任务但成绩册有数据：不算失败，返回空表 ★
                if probe.categories:
                    log.debug("%s：没抓到任务，但拿到了成绩册", course.name)
                    return []
                last = RuntimeError("任务与成绩册都没拿到")
            except Exception as e:
                last = e
            finally:
                try:
                    s.close()
                except Exception:
                    pass
            if attempt < len(attempts) and httpclient.cooldown_remaining() <= 0:
                log.debug("%s 第 %d 次没拿到数据（%s），重试……",
                          course.name, attempt, last)
                time.sleep(1.5 * attempt)
        if last is not None:
            log.debug("%s 最终没拿到数据：%s", course.name, last)
        return []

    tasks: list[Task] = []
    done = 0
    import time as _t
    t0 = _t.time()
    last_tick = [t0]
    active: dict = {}          # future -> 课程名（正在读的）

    def _progress(final: bool = False) -> None:
        # 按需刷新由搜索面板报告进度，不覆盖同期全量更新的状态栏。
        if retain_cached:
            return
        el = int(_t.time() - t0)
        names = list(active.values())[:3]
        who = ("正在读：" + "、".join(n[:8] for n in names)) if names else ""
        stall = ""
        if done and (_t.time() - last_tick[0]) > 45:
            stall = "　服务器响应较慢，正在重试…"
        hint = "" if final else (f"　{who}" if who else "")
        _set(message=f"已读取 {done}/{len(courses)} 门课程"
                     f"（共 {len(tasks)} 个任务）· 已用 {el} 秒{hint}{stall}")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(one, c): c for c in courses}
        for fut, c in futures.items():
            active[fut] = c.name
        _progress()

        for fut in as_completed(futures):
            c = futures[fut]
            active.pop(fut, None)
            try:
                got = fut.result()
            except Exception as e:
                log.warning("%s 线程异常：%s", c.name, e)
                got = []
            tasks.extend(got)
            done += 1
            last_tick[0] = _t.time()
            _progress()

    _progress(final=True)
    log.info("并行抓取完成：%d 个任务（用时 %.0f 秒）",
             len(tasks), _t.time() - t0)
    return tasks


def detect_attachments(tasks: list[Task], max_probe: int = 40,
                       workers: int = 3) -> int:
    """确认哪些任务有附件（决定是否显示下载键）。

    【策略】三层判断，由便宜到昂贵：
        1. 抓取时卡片里已看出附件 → `has_attachment=True`，直接用
        2. 之前探测过 → 读 `data/attach_probe.json` 缓存（一天有效）
        3. 都没线索 → 抓详情页确认（**只做一次**，之后长期缓存）

     用户要求「只给有附件的任务显示下载键」，
      所以宁可漏判也不能误判 —— 没确认的一律不显示。
    """
    import json as _json
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from . import taskdetail

    cache_file = config.DATA_DIR / "attach_probe.json"
    try:
        cache: dict = _json.loads(cache_file.read_text(encoding="utf-8"))
        if not isinstance(cache, dict):
            cache = {}
    except Exception:
        cache = {}

    # 冷却中不做额外的详情请求
    if httpclient.cooldown_remaining() > 0:
        # 只用已知信息
        for t in tasks:
            key = manual_done.key_for(t.url, t.title, t.course)
            if key in cache:
                t.has_attachment = bool(cache[key])
        return sum(1 for t in tasks if t.has_attachment)

    # 找出需要确认的
    need: list[Task] = []
    for t in tasks:
        if t.has_attachment:
            continue                      # 卡片已确认
        key = manual_done.key_for(t.url, t.title, t.course)
        if key and key in cache:
            t.has_attachment = bool(cache[key])
            continue
        need.append(t)

    if not need:
        return sum(1 for t in tasks if t.has_attachment)

    # 未完成的任务优先（已完成的很少需要下载）
    need.sort(key=lambda x: (x.completed, x.days_left if x.days_left is not None
                             else 9999))
    probe = need[:max_probe]
    log.info("附件探测：需确认 %d 个，本轮抓 %d 个", len(need), len(probe))

    def one(t: Task) -> tuple[str, bool]:
        key = manual_done.key_for(t.url, t.title, t.course)
        try:
            d = taskdetail.fetch(t.url)
            if not d.get("ok"):
                return key, bool(t.has_attachment)
            return key, bool(d.get("attachments"))
        except Exception:
            return key, bool(t.has_attachment)

    changed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(one, t): t for t in probe}
        for fut in as_completed(futs):
            t = futs[fut]
            try:
                key, has = fut.result()
            except Exception:
                continue
            if key:
                cache[key] = has
            if has and not t.has_attachment:
                changed += 1
            t.has_attachment = has

    # 写回缓存
    try:
        config.ensure_dirs()
        tmp = cache_file.with_suffix(".json.tmp")
        tmp.write_text(_json.dumps(cache, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(cache_file)
    except Exception as e:
        log.warning("写附件探测缓存失败：%s", e)

    return sum(1 for t in tasks if t.has_attachment)


def _make_session():
    """按 FETCH_MODE 创建取数会话。

    http    —— 纯 HTTP（默认）。会话过期会**自动重登一次**。
    browser —— 组件独立的网页读取会话。
    """
    if FETCH_MODE == "browser":
        from . import browser
        if browser.use_embedded():
            return cdp.Session(headless=True)
        if not cdp.is_running(config.BROWSER_PROFILE_DIR):
            try:
                cdp.launch(config.BROWSER_PROFILE_DIR, headless=True,
                           url=f"{config.BASE_URL}/student/home")
                cdp.wait_for_port(config.BROWSER_PROFILE_DIR, timeout=45)
            except Exception as e:
                raise RuntimeError(f"浏览器启动失败：{e}") from e
        return cdp.Session(headless=True)

    # 纯 HTTP
    return httpclient.HttpSession(auto_login_on_demand=True)


def _run_refresh_locked() -> None:
    _set(status="running", message="正在抓取数据……")
    config.ensure_dirs()

    #  冷却期内直接跳过 —— 不启动浏览器、不发请求、不重试。
    #   否则会一直 429 → 补抓 → 更久 → 看起来像「卡死」。
    cd = httpclient.cooldown_remaining()
    if cd > 0:
        load_from_cache()
        #  ★ 这是「本次没读到」，不是「有新内容」——
        #    归 unread（不是 ok），并且**不更新 updated**。
        _set(status="unread",
             message=f"站点限速中（还剩 {int(cd)} 秒），显示的是上次数据")
        _set(last_attempt_ts=time.time(), last_attempt_ok=False,
             last_attempt_error=f"限速冷却中（{int(cd)} 秒）")
        _set(next_run_ts=time.time() + min(cd + 5, 300))
        return

    session = None
    try:
        session = _make_session()
        session.open()

        page = session.page()
        page.goto(f"{config.BASE_URL}/student/home")
        page.wait_for_timeout(1500)

        # HTTP 模式用 check_login()；浏览器模式用 looks_logged_in()
        if hasattr(session, "check_login"):
            logged = session.check_login()
        else:
            logged = cdp.looks_logged_in(page)

        if not logged:
            err = getattr(session, "last_error", "") or ""
            limited = getattr(session, "rate_limited", False)
            if limited:
                # 被限速 —— 保留旧数据，等冷却结束再自动重试
                load_from_cache()
                cd = httpclient.cooldown_remaining()
                _set(status="unread",
                     message=f"站点限速中（还剩 {int(cd)} 秒），显示的是上次数据")
                _set(last_attempt_ts=time.time(), last_attempt_ok=False,
                     last_attempt_error=f"限速冷却中（{int(cd)} 秒）")
                _set(next_run_ts=time.time() + min(cd + 5, 300))
                return

            # ══════════════════════════════════════════════════════
            #  会话失效 → **自动重新登录**，不让用户自己跑脚本。
            #   （用户要求：「要么就弹出网页让我登录，最好是你自己解决」）
            #   安全约束：autologin 内部有指数退避 + 锁号识别，
            #   绝不会短时间内反复提交表单。
            # ══════════════════════════════════════════════════════
            _set(status="running", message="登录状态已过期，正在自动重新登录……")
            log.info("检测到未登录，尝试自动重新登录")
            try:
                from . import autologin

                ok, msg = autologin.renew_managebac()
            except Exception as e:
                ok, msg = False, f"{type(e).__name__}: {e}"
                log.warning("自动重新登录异常：%s", e)

            if ok:
                log.info("自动重新登录成功，继续抓取")
                # 关掉旧会话，用新的 Cookie 重开一个
                try:
                    session.close()
                except Exception:
                    pass
                session = _make_session()
                session.open()
                if hasattr(session, "check_login"):
                    logged = session.check_login()
                if logged:
                    _set(message="已自动重新登录，正在读取课程列表……")
                    # 继续往下走（不 return）
                else:
                    _set(status="need_login",
                         message="自动登录后仍然读取不到数据，稍后会再试一次",
                         login_error="自动登录后会话仍无效")
                    return
            else:
                # 自动登录失败 → 给用户一个「点一下就能登」的入口
                friendly = _friendly_login_msg(msg)
                _set(status="need_login", message=friendly, login_error=msg)
                _set(last_attempt_ts=time.time(), last_attempt_ok=False,
                     last_attempt_error=str(msg)[:200])
                return

        if not logged:
            return

        scraper = Scraper(session)
        _set(message="正在读取课程列表……")
        #  ★ _retry 在三次都失败时返回 None ★
        #    以前下一行直接 len(courses) → TypeError: NoneType has no len()
        #    （实测 2026-11-07 08:02 DNS 失败时崩过，整轮抓取直接抛异常）
        courses = list(_retry(lambda: scraper.fetch_courses(),
                              "课程列表", tries=3) or [])
        log.info("课程 %d 门", len(courses))

        if not courses:
            # 抓不到课程通常是页面还没加载完 / 登录态异常 —— 保留旧缓存
            load_from_cache()
            _set(status="unread",
                 message="本次没读到课程列表（可能是页面未加载完），显示的是上次数据。")
            _set(last_attempt_ts=time.time(), last_attempt_ok=False,
                 last_attempt_error="课程列表为空")
            return

        all_tasks: list[Task] = []
        if FETCH_MODE == "http" and len(courses) > 1:
            # ---- 并行抓取（HTTP 模式）：9 门课同时抓，约 8 倍提速 ----
            #  同样防一手：并行抓取若整段失败，这里必须拿到列表而不是 None
            all_tasks = list(_fetch_courses_parallel(courses) or [])
        else:
            for i, c in enumerate(courses, 1):
                _set(message=f"正在读取 {c.name[:28]}（{i}/{len(courses)}）……")
                _retry(lambda cc=c: scraper.fetch_course_detail(cc), c.name, tries=2,
                       default=None)
                all_tasks.extend(c.tasks)

        # 只有课程总评、尚无作业时，成绩册仍是有效的观测。
        if not all_tasks and not any(_has_overall(c) for c in courses):
            # 作业和总评都读不到，保持此前的缓存与重试策略。
            if httpclient.cooldown_remaining() <= 0:
                httpclient.set_cooldown(60, "抓取返回 0 任务")
            load_from_cache()
            _set(status="unread",
                 message="本次没读到任务，显示的是上次数据，稍后会自动重试。")
            _set(last_attempt_ts=time.time(), last_attempt_ok=False,
                 last_attempt_error="任务列表为空")
            return

        #  完整性校验：若某门课这次 0 任务、但上轮有任务，说明是网络抖动
        #   → 补抓。若上轮也是 0，说明这门课本来就没有任务（正常，
        #   例如「Politics」「Big History」这类课确实可能没有 core task）。
        prev_counts: dict[str, int] = {}
        cached = store.load_cache() or {}
        for c in cached.get("courses", []) or []:
            prev_counts[c.get("name", "")] = len(c.get("tasks", []) or [])

        suspect = [c for c in courses
                   if not c.tasks and prev_counts.get(c.name, 0) > 0]

        #  限速导致的「大面积变空」→ 别浪费时间补抓，直接保留旧数据
        cd = httpclient.cooldown_remaining()
        if cd > 0 and len(suspect) * 2 > len(courses):
            log.info("限速冷却中，还剩 %.0f 秒，放弃本轮，保留旧数据", cd)
            load_from_cache()
            _set(status="unread",
                 message=f"站点限速中（还剩 {int(cd)} 秒），显示的是上次数据")
            _set(last_attempt_ts=time.time(), last_attempt_ok=False,
                 last_attempt_error=f"限速冷却中（{int(cd)} 秒）")
            _set(next_run_ts=time.time() + min(cd + 5, 300))
            return

        #  本次「读到了但没读到内容」的课程名（用于覆盖范围说明）
        partial_courses: list[str] = []

        if suspect:
            log.info("%d 门课程上轮有任务、本轮为空，补抓：%s",
                     len(suspect), ", ".join(c.name for c in suspect))
            _set(message=f"补抓 {len(suspect)} 门未完成的课程……")
            for c in suspect:
                _retry(lambda cc=c: scraper.fetch_course_detail(cc), c.name,
                       tries=2, default=None)
                if c.tasks:
                    all_tasks.extend(c.tasks)

            still = [c for c in suspect if not c.tasks]
            if still:
                names = ", ".join(c.name for c in still)
                log.warning("补抓后仍为空：%s", names)
                # 任务大面积缺失，且这些课程连总评也未读到时，保留旧数据。
                if len(still) * 2 > len(courses) and not any(_has_overall(c) for c in still):
                    load_from_cache()
                    _set(status="unread",
                         message=f"{len(still)}/{len(courses)} 门课程未读到，"
                                 f"显示的是上次数据，稍后会自动重试。")
                    _set(last_attempt_ts=time.time(), last_attempt_ok=False,
                         last_attempt_error=f"{len(still)} 门课程未读到")
                    return
                #  少数几门没到 → 本次算「部分读取」，如实报出名字
                _set(message=f"注意：{names} 未取到，其余已更新")
                partial_courses = [c.name for c in still]

        # 拆开本轮观测和显示用缓存，避免把旧分送回历史库或「今日发现」。
        observed_courses = [replace(c) for c in courses]
        observed_tasks = all_tasks
        complete_courses = {c.name for c in observed_courses if c.task_list_complete}
        previous = {(c.get("class_id") or c.get("name")): c for c in (cached.get("courses") or [])}
        for c in courses:
            prior = previous.get(c.class_id or c.name, {})
            retained = _retain_cached_tasks(c, [Task(**t) for t in prior.get("tasks", [])])
            if not c.task_list_complete and (c.tasks or prior.get("tasks")):
                if not _has_overall(c):
                    c.overall_percent = prior.get("overall_percent")
                    c.overall_level = prior.get("overall_level", "")
                if not c.categories:
                    c.categories = [CategoryAverage(**item) for item in prior.get("categories", [])]
                retained = True
            if retained and c.name not in partial_courses:
                partial_courses.append(c.name)
        all_tasks = [t for c in courses for t in c.tasks]

        scraper.save_report()
        summary = summarize_courses(courses,
                                    getattr(scraper, "official_gpa", None))

        #  应用「我已完成，不再提示」的手动标记
        n_manual = manual_done.apply(all_tasks)
        if n_manual:
            log.info("手动标记命中 %d 个任务，已从待办移除", n_manual)

        #  探测哪些任务有附件（决定是否显示下载键）
        #   卡片里若已能看出附件就直接用；看不出的按需抓详情页确认。
        #   为避免请求过多，只对「卡片没标出」且「未完成」的任务抽样探测。
        try:
            n_att = detect_attachments(all_tasks)
            if n_att:
                log.info("%d 个任务确认有附件，显示下载键", n_att)
        except Exception as e:
            log.warning("附件探测失败，不影响主流程：%s", e)

        # 课表：独立抓取（失败不影响成绩数据）
        schedule = _refresh_schedule()
        schedule_ready = schedule.get("ready") and not schedule.get("stale")

        payload = {
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "tasks": [t.to_dict() for t in all_tasks],
            "courses": [c.to_dict() for c in courses],
            "summary": summary,
            "partial": bool(partial_courses),
            "courses_partial": partial_courses,
            "schedule": _schedule_view(),
        }
        store.save_cache(payload)
        try:
            if not partial_courses:
                store.record_snapshot(summary.get("mean_percent"), {
                    "courses": len(courses), "tasks": len(all_tasks)})
        except Exception as e:
            log.warning("写入历史库失败：%s", e)

        try:
            #  ★ 记下「当天界面显示的数字」★
            #    历史段由成绩反推，但反推的聚合方式与界面显示并不相同，
            #    同一天会出现两个数。所以每天额外记一条：一天一条，只记不推。
            if not partial_courses:
                store.record_daily_gpa(
                    percent=summary.get("mean_percent"),
                    value=summary.get("gpa_estimated")
                    if summary.get("gpa_estimated") is not None
                    else summary.get("gpa"),
                )
        except Exception as e:
            log.warning("写入每日记录失败：%s", e)


        #  成绩历史（修复：以前 record_grades 定义了但从未被调用，
        #   所以 grades 表一直是空的）
        try:
            n_g = store.record_grades(observed_courses, complete_courses=complete_courses)
            #  ★ 成绩被学校收回时，把「今日新增」里对应的条目也撤掉，
            #    否则界面会一直挂着一条已经不存在的成绩。
            try:
                _recalled = list(getattr(store, "LAST_RECALLED", []) or [])
                if _recalled:
                    today_new.drop_recalled(
                        _recalled, active_urls=(t.url for t in observed_tasks if not t.grade_unpublished)
                    )
            except Exception as _e:
                log.debug("撤下已收回成绩失败：%s", _e)
            if n_g:
                log.info("成绩历史已更新 %d 条", n_g)
        except Exception as e:
            log.warning("写入成绩历史失败：%s", e)

        #  数据清理（0.5.2）：历史库只增不减，一学期下来会积几万行。
        #   每天清一次就够了 —— 用「上次清理日期」判，不靠定时器。
        try:
            from . import cleanup
            cleanup.maybe_daily()
        except Exception as e:
            log.debug("数据清理跳过：%s", e)

        #  ── 覆盖范围（0.5.2）──
        #    把「到底读到了多少」摆出来。这些数字本来就在手上，
        #    以前只写进日志，界面上看不到。
        #    ★ 口径：只统计**本次成功读到**的量，不拿缓存里的填。
        cov = {
            "courses": len(courses),
            "courses_partial": partial_courses,
            "tasks": len(observed_tasks),
            "graded": sum(1 for t in observed_tasks if t.graded),
            "with_attachment": sum(1 for t in observed_tasks if t.has_attachment),
            "schedule_lessons": len(schedule["lessons"]) if schedule_ready else 0,
            "schedule_ready": bool(schedule_ready),
            "schedule_periods": len(schedule["periods"]) if schedule_ready else 0,
        }

        msg = f"已更新：{len(all_tasks)} 个任务 / {len(courses)} 门课程"
        if partial_courses:
            msg = _partial_message(partial_courses, courses)
        if schedule_ready:
            msg += f" / 课表 {len(schedule['lessons'])} 节"

        #  「本次成功，但确实什么都没有」要单独说 ——
        #   不然用户看到「已更新： 0 个任务」会以为是读取出错了。
        if all_tasks or partial_courses:
            st = "partial" if partial_courses else "ok"
        else:
            st = "empty"
            msg = f"已读取 {len(courses)} 门课程，暂无作业。"

        _set(tasks=all_tasks, courses=courses, summary=summary,
            updated=payload["updated"], status=st, message=msg,
            coverage=cov,
            last_attempt_ts=time.time(), last_attempt_ok=True,
            last_attempt_error="",
        )
        log.info("抓取完成（%s）", st)

        # ── 晚报（用户要求）──
        #  每次抓取完成后：
        #    ① 先试着生成「今天的晚报」（仅工作日 21:00 后、且今天还没生成过）
        #       —— 必须在存新快照**之前**做，否则 diff 会变成空
        #    ② 再把本次数据存为「上次快照」，供下次 diff 用
        snapshot_data = {"tasks": payload["tasks"], "courses": payload["courses"], "status": st}
        try:
            made = digest.ensure_today(snapshot_data)
            if made:
                log.info("晚报已生成：%s", made.get("date"))
            digest.save_snapshot(snapshot_data)
        except Exception as e:
            log.warning("晚报生成失败，不影响主流程：%s", e)

        # ── 今日新增（用户要求「今日新获得成绩作业」）──
        #  台账要**按天累积** —— 不能只看「跟上一轮比」，
        #  否则早上看得到、下午就看不到了（快照被覆盖）。
        #  详细理由见 app/today_new.py 的模块说明。
        try:
            today_new.update({
                "tasks": [t.to_dict() for t in observed_tasks],
                "previous_tasks": cached.get("tasks") or [],
                "complete_courses": complete_courses,
            })
        except Exception as e:
            log.warning("今日新增台账更新失败，不影响主流程：%s", e)

        # ── 详情页预取（用户要求「点开详情要快」）──
        #  在**后台**把待办任务的详情先抓好，用户点开就是读缓存（<5ms）。
        #   用 start_async：不阻塞本轮抓取，且 10 分钟内不重复。
        #   串行 + 间隔，不会因为预取触发站点限速。
        try:
            from . import prefetch

            if prefetch.start_async(all_tasks):
                log.info("已在后台开始预取任务详情")
        except Exception as e:
            log.warning("启动预取失败，不影响主流程：%s", e)

        # ── EC 名单扫描（用户要求「每回出名单自动扫描」）──
        #  用户在引导页填过「可能出现在 EC 名单里的名字」，
        #  这里每次抓取完都扫一遍最近 36 小时的 EC PDF 文字，
        #  命中了就在界面上挂红点（不弹系统通知）。
        #
        #  ★ 放在抓取流程的最后、且包在 try 里：
        #    它只是「附加提醒」，失败了不能影响主数据的呈现。
        #    而且它是**纯本地读文件**，不发网络请求，很快。
        try:
            from . import ec_watch

            r = ec_watch.scan_recent()
            if r.get("found"):
                log.info("★ EC 名单命中：%s，扫了 %d 份",
                         "、".join(r["found"]), r.get("scanned", 0))
                _set(message=(msg + "  ·  EC 名单里有你")
                     if msg else "EC 名单里有你")
        except Exception as e:
            log.warning("EC 名单扫描失败，不影响主流程：%s", e)
    except Exception as e:
        log.exception("抓取失败")
        #  ★ 本次没读到 —— 保留上次数据在界面上，并记下失败原因
        #    （以前这里是 status="error"，界面跟「限速」「空结果」长一样）
        _set(status="unread", message=f"本次没读到：{e}")
        _set(last_attempt_ts=time.time(), last_attempt_ok=False,
             last_attempt_error=str(e)[:200])
    finally:
        try:
            session.close()
        except Exception:
            pass


def refresh_async() -> None:
    if _state["status"] == "running":
        return
    _set(next_run_ts=time.time() + config.AUTO_REFRESH_SEC)   # 手动刷新后重置周期
    threading.Thread(target=_run_refresh, daemon=True).start()


def refresh_sync() -> None:
    _run_refresh()


# ==================== 课表 ====================

def _schedule_view() -> dict:
    with _lock:
        return dict(_state["schedule"])


def _read_schedule_json(path: Path, *, embedded: bool = False) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            value = value.get("schedule") if embedded else value
            return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        pass
    return None


def _usable_schedule(value: dict | None) -> bool:
    return bool(isinstance(value, dict) and value.get("ready") is True
                and isinstance(value.get("updated"), str) and value["updated"]
                and isinstance(value.get("lessons"), list) and isinstance(value.get("periods"), list))


def _schedule_cache_path() -> Path:
    return config.DATA_DIR / "schedule_cache.json"


def _cached_schedule() -> dict | None:
    path = _schedule_cache_path()
    for file in (path, path.with_suffix(".json.bak")):
        candidate = _read_schedule_json(file)
        if _usable_schedule(candidate):
            return candidate
    return None


def _legacy_schedule_error(embedded: dict | None) -> dict:
    if not isinstance(embedded, dict) or embedded.get("ready") or not isinstance(embedded.get("error"), str):
        return {}
    error = embedded["error"]
    if not error:
        return {}
    if error == "接口 HTTP 0":
        return {"error": "暂时无法连接课表服务，可以重试", "error_kind": "network"}
    return {"error": error, "error_kind": embedded.get("error_kind") or "service"}


def _restore_schedule(embedded: dict | None = None) -> None:
    """Hydrate the timetable independently of the grade cache."""
    with _lock:
        current = _state["schedule"]
        cached = _cached_schedule()
        if cached:
            if not _usable_schedule(current) or cached["updated"] > current["updated"]:
                _state["schedule"] = {**Schedule().to_dict(), **cached}
            return
        if _usable_schedule(current):
            return

        error = _legacy_schedule_error(current) or _legacy_schedule_error(embedded)
        legacy = embedded if _usable_schedule(embedded) else _read_schedule_json(
            config.CACHE_FILE.with_suffix(".json.bak"), embedded=True)
        if not _usable_schedule(legacy):
            _state["schedule"] = {**current, **error}
            return

        view = {**Schedule().to_dict(), **legacy}
        if error:
            view.update(stale=True, **error)
        path = _schedule_cache_path()
        # A separate window may complete a refresh while this one migrates.
        with scrape_lock_ex(path.with_suffix(".lock")) as lock:
            if lock.acquired:
                existing = _cached_schedule()
                if existing:
                    view = {**Schedule().to_dict(), **existing}
                else:
                    store.write_json_atomic(path, view)
        _state["schedule"] = view


def _publish_schedule(result: Schedule) -> dict:
    with _lock:
        previous = _state["schedule"]
        view = result.to_dict()
        if not result.ready:
            # Keep the newest usable timetable, including one another window saved.
            cached = _cached_schedule()
            if cached and (not _usable_schedule(previous) or cached["updated"] > previous["updated"]):
                previous = cached
            if _usable_schedule(previous):
                view = {**previous, "stale": True, "error": result.error, "error_kind": result.error_kind}
        if _usable_schedule(view) and (view != _state["schedule"] or not _schedule_cache_path().exists()):
            store.write_json_atomic(_schedule_cache_path(), view)
        _state["schedule"] = view
        return dict(view)


def _fetch_schedule(*, force: bool = False) -> Schedule:
    """Try one read and renew the session only after an authentication error."""
    from .schedule import fetch_schedule

    try:
        sch = fetch_schedule(renew=False)
    except Exception as e:
        log.warning("课表抓取异常：%s", e)
        return Schedule(error="暂时无法读取课表，可以重试", error_kind="service")

    if sch.ready or sch.error_kind != "auth":
        return sch

    log.info("课表登录态无效，尝试续期")
    try:
        from . import autologin

        ok, msg, kind = autologin.renew_schedule_status(force=force)
    except Exception as e:
        log.warning("课表自动续期异常：%s", e)
        return Schedule(error="课表登录暂时无法恢复，可以重试", error_kind="auth")

    if not ok:
        log.warning("课表自动续期未成功：%s", msg)
        return Schedule(error=msg or "课表登录暂时无法恢复，可以重试", error_kind=kind or "auth")

    log.info("课表登录态已自动续期，重新抓取")
    try:
        return fetch_schedule(renew=False)
    except Exception as e:
        log.warning("续期后抓取课表仍失败：%s", e)
        return Schedule(error="登录后暂时无法读取课表，可以重试", error_kind="service")


def _refresh_schedule(*, force: bool = False) -> dict:
    global _schedule_last_forced
    waiting = not _schedule_lock.acquire(blocking=False)
    if waiting:
        _schedule_lock.acquire()
    try:
        if waiting:
            previous = _schedule_view()
            if not force or _schedule_last_forced or previous.get("error_kind") != "auth":
                return previous
        with scrape_lock_ex(_schedule_cache_path().with_suffix(".lock")) as lock:
            if not lock.acquired:
                error = "本地课表缓存暂时不可用" if lock.last_error else "另一窗口正在读取课表"
                view = _schedule_view()
                return {**view, "stale": bool(view.get("ready")), "error": error, "error_kind": "service"}
            view = _publish_schedule(_fetch_schedule(force=force))
            _schedule_last_forced = force
            return view
    finally:
        _schedule_lock.release()


def retry_schedule_sync() -> dict:
    """Refresh only the timetable; ready and fresh means the read succeeded."""
    return _refresh_schedule(force=True)


def refresh_schedule_only() -> None:
    """只刷新课表（后台线程）。"""
    threading.Thread(target=_refresh_schedule, daemon=True).start()


# ==================== 自动刷新 ====================

_auto_started = False
_auto_thread: threading.Thread | None = None
_wake = threading.Event()


def set_auto_refresh(enabled: bool) -> None:
    """开启 / 关闭自动刷新。"""
    enabled = bool(enabled)
    if enabled:
        # 重新开启时，安排一次近期的刷新
        _set(auto_refresh=True, next_run_ts=time.time() + config.AUTO_REFRESH_SEC)
    else:
        _set(auto_refresh=False, next_run_ts=0.0)


def start_auto_refresh() -> None:
    """启动后台自动刷新线程（每 config.AUTO_REFRESH_SEC 秒抓一次）。"""
    global _auto_started, _auto_thread
    if _auto_started:
        return
    _auto_started = True
    _set(next_run_ts=time.time() + config.AUTO_REFRESH_SEC)
    _auto_thread = threading.Thread(target=_auto_loop, daemon=True)
    _auto_thread.start()
    log.info("自动刷新已启动：每 %d 秒一次", config.AUTO_REFRESH_SEC)


def schedule_next(delay: float | None = None) -> None:
    """手动安排下次刷新时刻（例如刚手动刷新完）。"""
    d = config.AUTO_REFRESH_SEC if delay is None else delay
    _set(next_run_ts=time.time() + d)


def auto_status() -> dict:
    s = snapshot()
    return {
        "auto_refresh": s["auto_refresh"],
        "interval": s["interval"],
        "next_refresh_in": s["next_refresh_in"],
        "refreshing": s["refreshing"],
    }


def _auto_loop() -> None:
    """后台循环：按计划时刻触发抓取；失败则指数退避。"""
    backoff = 0

    while True:
        if not _state["auto_refresh"]:
            _set(next_run_ts=0.0)
            time.sleep(1.0)
            continue

        interval = config.AUTO_REFRESH_SEC + backoff
        # 计划下次执行时刻（snapshot() 据此实时算出剩余秒数）
        _set(next_run_ts=time.time() + interval)

        # 到点前每秒醒来一次，便于快速响应开关变化
        while time.time() < _state["next_run_ts"]:
            if not _state["auto_refresh"]:
                break
            time.sleep(0.5)

        if not _state["auto_refresh"]:
            continue

        # 上一轮还在跑 → 直接进入下一轮
        if _state["status"] == "running":
            continue

        try:
            _set(refreshing=True, next_run_ts=0.0)
            _run_refresh()
        except Exception:
            log.exception("自动刷新异常")
        finally:
            _set(refreshing=False)

        status = _state.get("status")
        if status == "ok":
            backoff = 0
        else:
            base = 60 if status == "need_login" else config.AUTO_REFRESH_SEC
            backoff = min(max(backoff * 2, base), config.AUTO_REFRESH_MAX_BACKOFF)
            log.info("上轮状态=%s，下次延迟 %d 秒", status, backoff)

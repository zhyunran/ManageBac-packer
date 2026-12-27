"""课表抓取 —— 直接从 Python 调用 API（带 Bearer Token，绕开 CORS）。

【原理】
    yly.seiue.com 是 React SPA，它请求 api.seiue.com 时带
    ``Authorization: Bearer <JWT>``。该 token 存放在浏览器 localStorage 的
    ``persist:root`` → ``session`` → ``oAuthToken.accessToken``。

    交互式登录在组件自己的登录会话中完成。
    本模块只**读取** token 然后直接从 Python 发 HTTPS 请求，
    因此没有 CORS 问题，也不需要浏览器做中转。

【接口】（由 schedule_probe.py 侦察得出）
    GET api.seiue.com/scms/timetable/structure
        ?date=YYYY-MM-DD&reflection_id=<id>&resolve_most_used_timetable_id_by_week=true
    GET api.seiue.com/scms/schcal/events?semester_id=<id>&paginated=0
"""
from __future__ import annotations

import errno
import json
import logging
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

from . import cdp, config
from .models import Lesson, Schedule

log = logging.getLogger(__name__)

PROFILE = config.reader_profile(config.BROWSER, "schedule-profile")
API = "https://api.seiue.com"
WEB = "https://yly.seiue.com"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36 Edg/153.0.0.0")

# 用户指定的晚自习时段
EVENING_START = "18:30"
EVENING_END = "22:00"
EVENING_NAME = "晚自习"


def _network_error(error: Exception) -> str:
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    code = getattr(reason, "winerror", None) or getattr(reason, "errno", None)
    if isinstance(reason, ConnectionRefusedError) or code in (errno.ECONNREFUSED, 10061):
        detail = "连接被拒绝"
    elif isinstance(reason, TimeoutError) or code in (errno.ETIMEDOUT, 10060):
        detail = "连接超时"
    elif isinstance(reason, socket.gaierror):
        detail = "无法解析服务器地址"
    elif isinstance(reason, ssl.SSLError):
        detail = "安全连接失败"
    elif isinstance(reason, ConnectionResetError) or code in (errno.ECONNRESET, 10054):
        detail = "连接中断"
    else:
        detail = "未收到响应"
    log.warning("课表请求未完成（%s，错误码 %s）", type(reason).__name__,
                code if isinstance(code, int) else "未知")
    return f"无法连接课表服务（{detail}），请稍后重试"


def _request_text(req: urllib.request.Request, timeout: int) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        with error:
            try:
                return error.code, error.read().decode("utf-8", "replace")
            except Exception:
                return error.code, ""
    except Exception as error:
        return 0, _network_error(error)


# ==================================================================
# 会话读取（只读 localStorage，不接触密码）
# ==================================================================

TOKEN_FILE = config.DATA_DIR / "schedule_token.json"


def save_token(sess: dict) -> None:
    """把课表会话存下来 —— 以后无需浏览器即可抓课表。"""
    if not sess.get("access_token"):
        return
    try:
        config.ensure_dirs()
        payload = dict(sess)
        payload["saved_at"] = time.time()
        tmp = TOKEN_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(TOKEN_FILE)
        log.info("已保存课表会话 token")
    except Exception as e:
        log.warning("保存课表 token 失败：%s", e)


_JWT_RE = re.compile(rb"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")


def read_token_from_profile() -> dict:
    """从浏览器 profile 的 Local Storage 里直接读 token（不启动浏览器）。

    ★ 为什么需要这条路径 ★
      自动填表依赖 CDP 驱动页面；浏览器大版本升级后，
      attach/eval 可能被服务端重置（ConnectionReset 10054）。
      但 SPA 登录成功后一定把 JWT 写进 LevelDB，读文件就够，
      这条路径与本机 CDP 是否健康无关。

    Returns:
        {"access_token": str, "reflection_id": str, "user_name": str}
        读不到就返回 {}。
    """
    base = __import__('pathlib').Path(PROFILE)
    dirs = []
    for sub in ("Default", "Profile 1", ""):
        d = base / sub / "Local Storage" / "leveldb"
        if d.is_dir():
            dirs.append(d)
    if not dirs:
        return {}

    best = {"access_token": "", "reflection_id": "", "user_name": ""}
    for d in dirs:
        for f in sorted(d.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:8]:
            if f.suffix not in (".log", ".ldb"):
                continue
            try:
                raw = f.read_bytes()
            except Exception:
                continue
            m = _JWT_RE.search(raw)
            if not m:
                continue
            tok = m.group(0).decode("ascii", "ignore")
            if jwt_expired(tok):
                continue
            rid = ""
            mm = re.search(rb'"reflectionId"\s*:\s*"?([0-9]{3,})', raw)
            if mm:
                rid = mm.group(1).decode()
            name = ""
            mn = re.search(rb'"realName"\s*:\s*"([^"]{1,40})"', raw) or \
                re.search(rb'"name"\s*:\s*"([^"]{1,40})"', raw)
            if mn:
                try:
                    name = mn.group(1).decode("utf-8", "ignore")
                except Exception:
                    name = ""
            if not best["access_token"]:
                best = {"access_token": tok, "reflection_id": rid,
                        "user_name": name}
    return best if best.get("access_token") else {}


def jwt_expired(tok: str) -> bool:
    """JWT 的 exp 是否已过（解析不了就当过期）。"""
    import base64
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        d = json.loads(base64.urlsafe_b64decode(payload))
        exp = float(d.get("exp") or 0)
        return (not exp) or (time.time() > exp - 60)
    except Exception:
        return True


# ══════════════════════════════════════════════════════════════
#  纯 HTTP 登录 / 续期（0.7.0）
#  以前靠浏览器自动填表，Edge 升级后 CDP 会被重置（10054），课表就废了。
#  这两个 client 值来自希悦自己的前端包，是公开的 SPA 客户端凭据。
# ══════════════════════════════════════════════════════════════
CHALK_CLIENT_ID = "bEGAfhMhb2OZ2yARn8TBxg"
CHALK_CLIENT_SECRET = "8TCt6gW9gwvFnc"


def _oauth_post(body: dict, timeout: int = 30) -> tuple[int, str]:
    """POST /chalk/oauth/tokens，返回 (状态码, 响应文本)。"""
    #  注意：OAuth 端点固定在 api.seiue.com/chalk 下，
    #  不能拿 API 常量直接拼（它是 https://api.seiue.com，少了 /chalk）。
    url = "https://api.seiue.com/chalk/oauth/tokens"
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 "User-Agent": "Mozilla/5.0"})
    return _request_text(req, timeout)


def _parse_tokens(text: str) -> dict:
    try:
        d = json.loads(text)
    except Exception:
        return {}
    if not isinstance(d, dict):
        return {}
    d = d.get("data") or d
    if not isinstance(d, dict):
        return {}
    return {
        "access_token": d.get("access_token") or d.get("accessToken") or "",
        "refresh_token": d.get("refresh_token") or d.get("refreshToken") or "",
        "expires_in": d.get("expires_in") or d.get("expiresIn") or 0,
    }


def _token_exchange(body: dict, auth_error: str) -> tuple[dict, str, str]:
    status, text = _oauth_post(body)
    if status == 0:
        return {}, text or "无法连接课表服务，请稍后重试", "network"
    if status in (400, 401, 403):
        return {}, auth_error, "auth"
    if status not in (200, 201):
        return {}, f"课表登录服务暂时不可用（HTTP {status}）", "service"
    token = _parse_tokens(text)
    if not token.get("access_token"):
        return {}, "课表登录服务返回的数据无效，请稍后重试", "service"
    return token, "", ""


def _http_login(login: str, pwd: str) -> tuple[dict, str, str]:
    return _token_exchange({
        "grant_type": "password",
        "username": login,
        "password": pwd,
        "client_id": CHALK_CLIENT_ID,
        "client_secret": CHALK_CLIENT_SECRET,
    }, "课表账号或密码不对")


def http_login(login: str, pwd: str) -> tuple[dict, str]:
    """密码登录。返回 ({token...}, 错误说明)。"""
    token, message, _ = _http_login(login, pwd)
    return token, message


def http_refresh(refresh_token: str) -> tuple[dict, str]:
    """用 refresh_token 换新 token（不用密码）。"""
    if not refresh_token:
        return {}, "没有 refresh_token"
    token, message, _ = _http_refresh(refresh_token)
    return token, message


def _http_refresh(refresh_token: str) -> tuple[dict, str, str]:
    return _token_exchange({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": CHALK_CLIENT_ID,
        "client_secret": CHALK_CLIENT_SECRET,
    }, "课表登录已过期")


def ensure_token(force_login: bool = False) -> tuple[bool, str]:
    """优先续期课表会话，保留原有返回值。"""
    ok, message, _ = ensure_token_status(force_login)
    return ok, message


def ensure_token_status(force_login: bool = False) -> tuple[bool, str, str]:
    """通过 HTTP 恢复课表会话，保留失败原因的分类。"""
    cur = load_token()
    rid = (cur.get("reflection_id") or "").strip()

    if not force_login and rid and cur.get("refresh_token"):
        tok, err, kind = _http_refresh(cur["refresh_token"])
        if tok:
            cur.update({
                "access_token": tok["access_token"],
                "refresh_token": tok.get("refresh_token") or cur["refresh_token"],
            })
            save_token(cur)
            return True, "课表登录已续期", ""
        if kind != "auth":
            return False, err, kind

    cred = {}
    try:
        cred = (json.loads((config.ROOT / "credentials.json")
                           .read_text(encoding="utf-8")).get("_schedule") or {})
    except Exception:
        cred = {}
    login = (cred.get("login") or "").strip()
    pwd = (cred.get("password") or "").strip()
    if not login or not pwd:
        return False, "还没有填写课表账号", "config"
    if not rid:
        return False, "请先在浏览器完成一次课表登录", "auth"

    tok, err, kind = _http_login(login, pwd)
    if not tok:
        return False, err or "课表登录未完成", kind
    sess = {
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token") or "",
        "reflection_id": rid,
        "user_name": cur.get("user_name") or "",
        "semester_id": cur.get("semester_id") or "",
    }
    save_token(sess)
    return True, "已用账号密码重新登录", ""


def load_token() -> dict:
    """读取已保存的课表会话。"""
    try:
        d = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not d.get("access_token"):
        return {}
    # JWT 一般 7~30 天有效；超过 25 天就当作过期
    age = time.time() - float(d.get("saved_at") or 0)
    if age > 25 * 86400:
        log.info("课表 token 已存放 %d 天，可能过期", int(age // 86400))
    return d


def token_age_text() -> str:
    d = load_token()
    if not d:
        return "无"
    age = time.time() - float(d.get("saved_at") or 0)
    return f"{int(age // 3600)} 小时前"


def read_session() -> dict:
    """读取课表网站的登录会话。

    优先用已保存的 token（不需要浏览器）；
    没有时再尝试从运行中的浏览器读取。
    """
    saved = load_token()
    if saved:
        return saved

    from . import browser, embedded_reader

    conn = None
    try:
        if browser.use_embedded():
            if not embedded_reader.active("schedule"):
                return {"error": "课表登录态不可用"}
            conn = embedded_reader.Connection("schedule")
        else:
            if not cdp.is_running(PROFILE):
                return {"error": "课表登录态不可用"}
            port = cdp.read_devtools_port(PROFILE)
            if not port:
                return {"error": "课表登录窗口暂不可用"}
            conn = cdp.CDP(port)
        pages = [t for t in conn.targets()
                 if t.get("type") == "page"
                 and "seiue" in (t.get("url") or "").lower()]
        if not pages:
            pages = [t for t in conn.targets() if t.get("type") == "page"]
        if not pages:
            return {"error": "找不到课表标签页"}

        t = pages[0]
        pg = cdp.Page(conn, conn.attach(t["targetId"]), t["targetId"])

        raw = pg.eval("localStorage.getItem('persist:root')")
        if not raw:
            return {"error": "localStorage 无 persist:root（可能未登录）"}

        root = json.loads(raw)
        sess_str = root.get("session")
        if not sess_str:
            return {"error": "会话数据缺失"}
        sess = json.loads(sess_str)

        tok = sess.get("oAuthToken") or {}
        out = {
            "access_token": tok.get("accessToken") or "",
            "reflection_id": str(tok.get("activeReflectionId") or ""),
            "user_name": (sess.get("currentUser") or {}).get("name") or "",
            "semester_id": "",
        }
        # 学期 id 常在页面上下文里，尝试读取
        try:
            sem = pg.eval("""
              (() => {
                try {
                  const s = localStorage.getItem('g-p-semester-selector');
                  return s || '';
                } catch(e) { return ''; }
              })()
            """)
            if sem and sem.isdigit():
                out["semester_id"] = sem
        except Exception:
            pass

        if not out["access_token"]:
            out["error"] = "未找到 accessToken"
        else:
            #  存下来 —— 以后抓课表就不用浏览器了
            save_token(out)
        return out
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    finally:
        if conn is not None:
            conn.close()


# ==================================================================
# HTTP
# ==================================================================

def api_get(path: str, token: str, params: dict | None = None,
            timeout: int = 30) -> tuple[int, str]:
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": UA,
        "Origin": WEB,
        "Referer": WEB + "/",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    return _request_text(req, timeout)


# ==================================================================
# 工具
# ==================================================================

def _s(v) -> str:
    """把字段（可能是 dict）压成字符串。"""
    if v is None:
        return ""
    if isinstance(v, dict):
        for k in ("name", "title", "display_name", "label"):
            if v.get(k):
                return str(v[k])
        return ""
    if isinstance(v, (list, tuple)):
        return "、".join(_s(x) for x in v if _s(x))
    return str(v).strip()


def _norm_time(v) -> str:
    """统一成 'YYYY-MM-DDTHH:MM'。

    输入形如 "2026-09-17 08:00:00" 或 "2026-09-17T08:00:00"。
    """
    if v in (None, ""):
        return ""
    if isinstance(v, (int, float)):
        try:
            return datetime.fromtimestamp(v).strftime("%Y-%m-%dT%H:%M")
        except Exception:
            return ""
    s = str(v).strip().replace("/", "-")
    if "T" in s:
        s = s.replace(" ", "T")
    elif " " in s:
        s = s.replace(" ", "T", 1)
    return s[:16]


# ==================================================================
# 解析（真实结构，见 data/schedule_recon/cand_*.json）
# ==================================================================

def parse_events(data) -> list[Lesson]:
    """解析 /chalk/calendar/personals/{id}/events 的响应。

    真实结构（实测）：
        {
          "type": "lesson",
          "start_time": "2026-09-17 08:00:00",
          "end_time":   "2026-09-17 08:40:00",
          "title": "物理",
          "subject": {"name": "物理", "ename": "Physics",
                      "class_name": "物理3班"},
          "address": "E107",
          "remark": "3|4|P1",
          "initiators": [{"name": "..."}]      ← 教师
        }
    """
    rows = data
    if isinstance(data, dict):
        for k in ("data", "results", "items", "events"):
            if isinstance(data.get(k), list):
                rows = data[k]
                break
        else:
            rows = []
    if not isinstance(rows, list):
        return []

    out: list[Lesson] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        st = _norm_time(r.get("start_time"))
        if not st:
            continue

        title = _s(r.get("title"))
        subj = r.get("subject")
        subj_name = _s(subj.get("name")) if isinstance(subj, dict) else _s(subj)
        class_name = ""
        ename = ""
        if isinstance(subj, dict):
            class_name = _s(subj.get("class_name"))
            ename = _s(subj.get("ename"))

        lesson_title = title or subj_name or "(未命名)"

        # 教师
        teacher = ""
        ini = r.get("initiators")
        if isinstance(ini, list) and ini:
            names = [_s(x.get("name")) if isinstance(x, dict) else _s(x)
                     for x in ini]
            teacher = "、".join(n for n in names if n)

        end = _norm_time(r.get("end_time"))
        remark = _s(r.get("remark"))       # 形如 "3|4|P1"
        period = ""
        if remark:
            parts = [p for p in remark.split("|") if p]
            period = parts[-1] if parts else ""

        kind = "正课"
        if r.get("type") and r["type"] != "lesson":
            kind = _s(r["type"])

        out.append(Lesson(subject=lesson_title,
            teacher=teacher,
            room=_s(r.get("address")),
            start=st,
            end=end,
            day=st[:10],
            kind=kind,
            period=period,
            note=class_name or ename,
        ))
    return out


# ==================================================================
# 主入口
# ==================================================================

def fetch_schedule(days_back: int = 1, days_ahead: int = 14, *, renew: bool = True) -> Schedule:
    """抓取课表（含晚自习）。

    默认抓「昨天 ~ 未来两周」：
      - 覆盖本周与下一周（用户提醒课表有「下一周」选项）
      - 向前多留一天，便于显示已结束的课

    由管线负责恢复时传入 renew=False，保证一次刷新只走一条登录流程。
    """
    sess = read_session()
    token = sess.get("access_token")
    rid = sess.get("reflection_id")
    if sess.get("error") or not token or not rid:
        return Schedule(error="请先登录课表", error_kind="auth")

    today = date.today()
    start = (today - timedelta(days=days_back)).isoformat()
    end = (today + timedelta(days=days_ahead)).isoformat()

    params = {"start_time": f"{start} 00:00:00", "end_time": f"{end} 23:59:59",
              "expand": "address,initiators"}
    status, text = api_get(f"/chalk/calendar/personals/{rid}/events", token, params, timeout=40)
    if status == 401 and renew:
        try:
            ok, why, kind = ensure_token_status()
            if ok:
                updated = load_token()
                token = updated.get("access_token") or token
                rid = updated.get("reflection_id") or rid
                status, text = api_get(f"/chalk/calendar/personals/{rid}/events", token, params, timeout=40)
                log.info("课表登录已续期，重试读取结果：%s", f"HTTP {status}" if status else "无响应")
            else:
                return Schedule(error=why, error_kind=kind)
        except Exception as e:
            log.warning("课表续期未完成（%s）", type(e).__name__)

    if status == 0:
        return Schedule(error=text or "无法连接课表服务，请稍后重试", error_kind="network")
    if status in (401, 403):
        return Schedule(error="课表登录已失效，请重新登录", error_kind="auth")
    if status == 429:
        return Schedule(error="课表服务收到的请求过多，请稍后重试", error_kind="service")
    if status != 200:
        return Schedule(error=f"课表服务暂时无法读取（HTTP {status}）", error_kind="service")

    try:
        data = json.loads(text)
    except Exception:
        return Schedule(error="课表服务返回的数据无效，请稍后重试", error_kind="service")

    lessons = parse_events(data)

    # 去重
    seen: set[tuple] = set()
    uniq: list[Lesson] = []
    for l in sorted(lessons, key=lambda x: (x.day, x.start)):
        k = (l.day, l.start, l.subject)
        if k in seen:
            continue
        seen.add(k)
        uniq.append(l)

    uniq = add_evening_study(uniq)

    if not uniq:
        return Schedule(error="课表服务未返回课程数据", error_kind="service")

    return Schedule(source="yly.seiue.com",
        updated=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ready=True,
        lessons=uniq,
        periods=fetch_periods(token, rid),
    )


def fetch_periods(token: str, rid: str) -> list[dict]:
    """抓「节次时间表」—— P1..P9 各自的起止时间。

     用途：课表里**空档也要占一行**（标成「自习」）。
      比如数学是 P2、化学是 P4，那 P3 应该显示一行「自习」，
      而不是让化学直接接在数学后面 —— 那样看不出中间是空的。

      还用于自编课的「时刻 ↔ P几」联动换算。
      抓不到不影响主流程 —— 返回空列表，前端退回「只能用节次名」。
    """
    params = {
        "reflection_id": str(rid),
        "resolve_most_used_timetable_id_by_week": "true",
    }

    #  ★ 这个接口**必须**带 date（实测缺了直接 400）：
    #      {"message":"The required query parameter: 'date' is required"}
    #    取今天即可 —— 返回的是整份节次结构，跟具体哪一天无关。
    for path, extra in (
        ("/scms/timetable/structure", {"date": date.today().isoformat()}),
        ("/scms/timetable/structure", {
            "date": date.today().isoformat(),
            "resolve_most_used_timetable_id_by_week": "false",
        }),
        #  有些版本把 date 写成 datetime
        ("/scms/timetable/structure", {
            "date": f"{date.today().isoformat()} 00:00:00",
        }),
    ):
        try:
            st, text = api_get(path, token, {**params, **extra}, timeout=20)
            if st != 200:
                continue
            items = _parse_periods(text)
            if items:
                log.info("节次表：%d 节，空档可填充", len(items))
                return items
        except Exception as e:
            log.debug("节次表试探失败（%s）：%s", extra.get("date"), e)
            continue

    log.warning("节次表接口没取到数据，跳过空档填充与时间换算")
    return []


def _parse_periods(text: str) -> list[dict]:
    """把节次表响应解析成 [{period, start, end}]。

    响应结构在不同学校版本里不一样，这里做多格式兼容：
      · 直接是 list
      · {data: [...]} / {items: [...]} / {result: [...]}
      · 嵌套 {data: {periods: [...]}}
      · 字段名 name / title / period / label 之一
      · 时间可能是 "08:00" / "08:00:00" / "2026-09-22T08:00"
    """
    try:
        data = json.loads(text)
    except Exception:
        return []

    def pick_list(obj) -> list | None:
        """从各种包装里挖出列表。"""
        if isinstance(obj, list):
            return obj
        if not isinstance(obj, dict):
            return None
        for k in ("data", "items", "result", "list", "periods",
                  "timetable", "structures", "sections"):
            v = obj.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                got = pick_list(v)
                if got is not None:
                    return got
        return None

    items = pick_list(data)
    if not items:
        return []

    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue

        #  节次名：可能是 name / title / period / label，
        #  也可能在更深的节点里（有些版本套了层 node / structure）
        src = it
        for k in ("node", "structure", "period", "section"):
            v = it.get(k)
            if isinstance(v, dict):
                src = {**it, **v}
                break

        name = _s(src.get("name") or src.get("title")
                  or src.get("period") or src.get("label")
                  or src.get("period_name") or src.get("section_name"))
        #  ★ 实测这个学校返回的是 start_at / end_at（不是 start_time）
        start = _norm_time(src.get("start_at") or src.get("start_time")
                           or src.get("startTime")
                           or src.get("start") or src.get("begin_time")
                           or src.get("begin"))
        end = _norm_time(src.get("end_at") or src.get("end_time")
                         or src.get("endTime")
                         or src.get("end") or src.get("finish_time")
                         or src.get("finish"))

        #  名字不是 "P1" 这种的，试着从序号拼出来
        if not name:
            idx = src.get("index") or src.get("order") or src.get("no")
            try:
                if idx is not None:
                    name = "P" + str(int(idx))
            except Exception:
                name = ""

        if not name or not start:
            continue
        #  只收 P1..P20 这种规整名字，避免把别的结构混进来
        if not re.match(r"^[Pp]?\d{1,2}$", str(name).strip()):
            if not str(name).strip().upper().startswith("P"):
                continue
        out.append({"period": str(name).strip().upper()
                    if str(name).strip().upper().startswith("P")
                    else "P" + str(name).strip(),
                    "start": start, "end": end})

    # 按开始时间去重 + 排序（保证 P1..P9 顺序正确）
    seen: set[str] = set()
    uniq: list[dict] = []
    for p in sorted(out, key=lambda x: x["start"]):
        if p["period"] in seen:
            continue
        seen.add(p["period"])
        uniq.append(p)
    return uniq


def add_evening_study(lessons: list[Lesson]) -> list[Lesson]:
    """为每个上课日补一节晚自习（18:30–22:00，用户指定）。

    用户说明：16:30 放学后，18:30 开始晚自习到 22:00，
    这也算作一节课，需要额外加入。

    判定依据：当天有正课 → 说明是上课日 → 加晚自习。
    """
    have_class = {l.day for l in lessons if l.kind == "正课" and l.day}
    #  只统计「已经是晚自习」的日期（早期版本把每条课的日期都配了晚自习标签，导致不会添加）
    has_evening = {l.day for l in lessons if l.kind == EVENING_NAME and l.day}

    out = list(lessons)
    for day in sorted(have_class - has_evening):
        out.append(Lesson(subject=EVENING_NAME,
            start=f"{day}T{EVENING_START}",
            end=f"{day}T{EVENING_END}",
            day=day,
            kind="晚自习",
        ))
    out.sort(key=lambda l: (l.day, l.start))
    return out

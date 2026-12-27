"""桌面运行时检测与可选的兼容浏览器。

普通网页由 system_browser 打开。登录和同步默认使用 embedded_reader。
仅在用户选择兼容模式时管理组件的专用浏览器进程。
"""
from __future__ import annotations

import logging
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

def find_edge() -> Path | None:
    """兼容旧函数名。仅用于读取会话。"""
    from . import browser as _browser
    return _browser.find()


def find_webview2() -> Path | None:
    """定位已登记的 Evergreen WebView2 Runtime，与采集浏览器分开检测。"""
    client = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    local = os.environ.get("LOCALAPPDATA")
    machine = (os.environ.get("PROGRAMFILES(X86)"),
               os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMW6432"))
    try:
        import winreg
    except ImportError:
        return None
    for root, sub, bases in (
        (winreg.HKEY_CURRENT_USER, rf"SOFTWARE\{client}", (local,)),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\{client}", machine),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\{client}", machine),
    ):
        try:
            with winreg.OpenKey(root, sub) as key:
                pv, _ = winreg.QueryValueEx(key, "pv")
            version = str(pv or "").strip()
            parts = version.split(".")
            if len(parts) != 4 or not all(part.isdecimal() for part in parts) or not any(map(int, parts)):
                continue
            for base in filter(None, bases):
                suffix = Path("Microsoft") / "EdgeWebView" / "Application"
                exe = Path(base) / suffix / version / "msedgewebview2.exe"
                if exe.is_file():
                    return exe
        except OSError:
            continue
    return None


def browser_health(profile_dir: Path | None = None) -> dict:
    """桌面运行时也是内置登录窗口的运行时。外部浏览器只在兼容模式下使用。"""
    from . import browser, config
    wv2 = find_webview2()
    embedded = browser.use_embedded()
    exe = None if embedded else find_edge()
    available = bool(wv2 if embedded else exe)
    prof = Path(profile_dir or (config.DATA_DIR / "web-readers" if embedded else config.BROWSER_PROFILE_DIR))
    missing = []
    if not wv2:
        missing.append("webview2")
    if not available and not embedded:
        missing.append("browser")
    name = "内置窗口" if embedded else browser.display_name(exe)
    return {
        "ok": not missing, "browser": available, "browser_name": name,
        "browser_path": str(exe or ""), "embedded": embedded,
        "edge": bool(exe), "edge_path": str(exe or ""),
        "webview2": bool(wv2), "webview2_path": str(wv2 or ""),
        "profile": str(prof), "profile_ready": prof.is_dir(), "missing": missing,
        "message": ("桌面组件需要 Microsoft WebView2 Runtime" if not wv2 else
                    "请在设置中选择内置登录窗口" if missing else f"登录环境正常（{name}）"),
    }


# ======================== 兼容浏览器进程管理 ========================

def _port_file(profile_dir: Path) -> Path:
    return profile_dir / "DevToolsActivePort"


def read_devtools_port(profile_dir: Path) -> int | None:
    """兼容浏览器启动后会把自己的调试端口写入 DevToolsActivePort。"""
    f = _port_file(profile_dir)
    if not f.exists():
        return None
    try:
        first = f.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
        return int(first.strip())
    except (IndexError, ValueError, OSError):
        return None


def is_edge_running(profile_dir: Path) -> bool:
    """判断该数据目录下是否已有可连接的兼容浏览器实例。"""
    port = read_devtools_port(profile_dir)
    if not port:
        return False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2
        ) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def launch_edge(profile_dir: Path,
    headless: bool = False,
    url: str | None = None,
    debug_port: bool = True,
    *, close_stale: bool = True,
) -> subprocess.Popen:
    """仅在指定的独立目录内启动兼容浏览器。"""
    exe = find_edge()
    if exe is None:
        raise FileNotFoundError("兼容浏览器不可用，请在设置中选择内置登录窗口")

    profile_dir.mkdir(parents=True, exist_ok=True)

    #  ★ 启动前先把「正在退出但没退完」的旧实例送走完。
    #    踩过的坑：上一批操作（如全量收取）的浏览器 正在退出时立刻
    #    起新实例 —— 新进程看见同 profile 的单实例锁还在旧进程手里，
    #    会把启动参数转手递过去然后自己退出，调试端口文件永远
    #    写不出来 → 「等待兼容浏览器就绪超时」。
    #    close_profile_browser 只认本 profile 的命令行，
    #    用户日常在用的浏览器不受影响。
    if close_stale and not is_edge_running(profile_dir):
        try:
            from app import cdp
            if cdp.list_profile_pids(profile_dir):
                log.info("正在等待旧的兼容浏览器实例关闭")
                cdp.close_profile_browser(profile_dir)
        except Exception as e:
            log.debug("清旧实例失败（不挡启动）：%s", e)

        try:
            # 只清理已确认失效的端口，复用正在运行的浏览器必须保留它。
            _port_file(profile_dir).unlink(missing_ok=True)
        except OSError:
            pass

    flags: list[str] = [
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        # 避免登录了微软账号后跳出多余的引导
        # （EdgeOpenExternalProtocolPrompt：不再询问「是否用外部应用打开」）
        "--disable-features=msEdgeSidebarV2,msEdgeLaunchOnLogin,"
        "msShowFeatureSplash,msEdgeAppLauncher,"
        "EdgeOpenExternalProtocolPrompt",
    ]
    if debug_port:
        flags.append("--remote-debugging-port=0")
    if headless:
        flags += [
            "--headless=new",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
        ]
    if url:
        flags.append(url)

    log.info("启动独立登录环境（headless=%s, debug=%s）", headless, debug_port)
    return subprocess.Popen([str(exe), *flags],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def wait_for_devtools(profile_dir: Path, timeout: float = 45.0) -> int:
    """等待调试端口就绪，返回端口号。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_edge_running(profile_dir):
            port = read_devtools_port(profile_dir)
            if port:
                return port
        time.sleep(0.4)
    raise TimeoutError("等待兼容浏览器就绪超时")

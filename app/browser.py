"""独立登录和同步的可选兼容浏览器。普通链接始终走 system_browser。"""
from __future__ import annotations

import os
import shutil
from pathlib import Path


# 仅用于用户主动选择的兼容模式。自动模式不依赖外部浏览器。
_BROWSERS = (
    ("edge", "Edge", r"Microsoft\Edge\Application\msedge.exe"),
    ("chrome", "Chrome", r"Google\Chrome\Application\chrome.exe"),
    ("brave", "Brave", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ("chromium", "Chromium", r"Chromium\Application\chrome.exe"),
    ("vivaldi", "Vivaldi", r"Vivaldi\Application\vivaldi.exe"),
)

def _expand(p: str) -> Path:
    return Path(os.path.expandvars(p))


def _registry_paths(exe_name: str) -> list[Path]:
    """从 App Paths 注册表读权威安装位置（应对非 C 盘 / 用户级安装）。"""
    out: list[Path] = []
    try:
        import winreg
        for root, sub in (
            (winreg.HKEY_LOCAL_MACHINE,
             rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"),
            (winreg.HKEY_CURRENT_USER,
             rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"),
            (winreg.HKEY_LOCAL_MACHINE,
             rf"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion"
             rf"\App Paths\{exe_name}"),
        ):
            try:
                with winreg.OpenKey(root, sub) as k:
                    val, _ = winreg.QueryValueEx(k, None)
                    if val:
                        out.append(Path(str(val).strip('"')))
            except OSError:
                continue
    except Exception:
        pass
    return out


def _candidates_for(key: str) -> list[Path]:
    for k, _name, relative in _BROWSERS:
        if k != key:
            continue
        exe = "chromium.exe" if key == "chromium" else Path(relative).name
        out = _registry_paths(exe)
        for var in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "ProgramW6432"):
            base = os.environ.get(var)
            if base:
                out.append(Path(base) / relative)
        found = shutil.which(exe)
        if found and os.path.isabs(found):
            out.append(Path(found))
        return out
    return []


def installed() -> list[tuple[str, str, Path]]:
    """本机已安装的 Chromium 内核浏览器 [(key, 显示名, 路径)]。"""
    out: list[tuple[str, str, Path]] = []
    seen: set[str] = set()
    for key, name, _relative in _BROWSERS:
        for p in _candidates_for(key):
            try:
                if p.is_file():
                    rp = str(p.resolve()).lower()
                    if rp in seen:
                        continue
                    seen.add(rp)
                    out.append((key, name, p))
                    break
            except OSError:
                continue
    return out


def use_embedded() -> bool:
    from . import config

    setting = str(config.BROWSER or "auto").strip()
    return setting.lower() in ("auto", "default", "embedded") or find(setting) is None


def process_names() -> set[str]:
    """识别已支持浏览器和用户明确指定的自定义可执行文件。"""
    from . import config

    names = {"chromium.exe", *(Path(relative).name.lower() for _, _, relative in _BROWSERS)}
    configured = str(config.BROWSER or "").strip().strip('"')
    if configured.lower().endswith(".exe"):
        names.add(_expand(configured).name.lower())
    return names


def display_name(path: Path | None) -> str:
    if path is None:
        return "（未找到浏览器）"
    if "chromium" in str(path).lower():
        return "Chromium"
    for _, name, relative in _BROWSERS:
        if path.name.lower() == Path(relative).name.lower():
            return name
    return path.name


def find(force: str | None = None) -> Path | None:
    """可选读取器没有匹配项时返回 None，不按品牌顺序另选。"""
    if force is None:
        from . import config as _cfg
        force = getattr(_cfg, "BROWSER", "auto") or "auto"
    want = str(force or "").strip().strip('"')

    if want.lower() in ("", "auto", "default", "embedded"):
        return None
    # 仅兼容模式可指定程序。常规网页交给 Shell，完全不需要解析程序路径。
    if os.path.sep in want or want.lower().endswith(".exe"):
        p = _expand(want)
        if p.is_absolute() and p.suffix.lower() == ".exe" and p.is_file():
            return p
        return None
    for p in _candidates_for(want.lower()):
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None

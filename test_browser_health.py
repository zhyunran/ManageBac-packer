"""离线区分内置运行时、外部网页关联和用户主动选择的兼容浏览器。"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from app import edge  # noqa: E402

PASS = 0
FAIL = 0


def chk(ok: bool, label: str, extra=None) -> None:
    global PASS, FAIL
    print(f"  {'[OK]' if ok else '[X] '} {label}" + ("" if ok else f"   → {extra!r}"))
    if ok:
        PASS += 1
    else:
        FAIL += 1


def main() -> int:
    print("=" * 74)
    print("  浏览器依赖体检")
    print("=" * 74)

    from unittest.mock import patch
    from app import browser as br, config, system_browser

    chk(set(system_browser.names()) == {"http", "https"}, "两个网页协议的显示名称可以分别查询")
    inst = br.installed()
    chk(all(p.is_file() for _, _, p in inst), "兼容选项只列出存在的程序")
    for key, name, path in inst:
        chk(br.find(force=key) == path, f"可显式选择 {name}")
    wv2 = edge.find_webview2()
    if wv2:
        chk(wv2.is_file(), "WebView2 路径存在")
    with patch.object(config, "BROWSER", "auto"):
        h = edge.browser_health()
        chk(h["embedded"] and not h["browser_path"], "默认不强制选择外部程序")
        chk(h["ok"] == bool(wv2), "默认模式只依赖内置运行时")
        chk("profile" not in h["missing"], "首次运行前不强制创建配置目录")
        chk(h["ok"] == (not h["missing"]), "状态与依赖列表一致")
        with (patch.object(edge, "find_webview2", return_value=pathlib.Path("runtime.exe")),
              patch.object(br, "installed", return_value=[]),
              patch.object(br, "find", side_effect=AssertionError("自动模式不应寻找浏览器"))):
            info = edge.browser_health()
            chk(info["ok"] and info["browser"] and not info["edge"], "没有桌面浏览器也可以使用内置窗口")
        with patch.object(edge, "find_webview2", return_value=None):
            info = edge.browser_health()
            chk(not info["ok"] and info["missing"] == ["webview2"], "独立报告 WebView2 缺失")
            chk("WebView2" in info["message"], "提示明确指向运行时")
    with (patch.object(config, "BROWSER", "chrome"),
          patch.object(edge, "find_webview2", return_value=pathlib.Path("runtime.exe"))):
        with patch.object(br, "find", return_value=None):
            info = edge.browser_health()
            chk(info["ok"] and info["embedded"], "兼容浏览器被卸载后使用内置窗口")
        with patch.object(br, "find", return_value=pathlib.Path("chrome.exe")):
            info = edge.browser_health()
            chk(info["ok"] and not info["embedded"] and info["browser_name"] == "Chrome",
                "主动选择的兼容浏览器可用")
    print()
    print("=" * 74)
    print(f"  {PASS} 通过 / {FAIL} 失败")
    print("=" * 74)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())

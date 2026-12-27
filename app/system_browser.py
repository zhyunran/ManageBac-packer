"""将外部网页交给 Windows。默认程序的名称仅供设置页显示。"""
from __future__ import annotations

import ctypes
import logging
import os
from ctypes import wintypes

log = logging.getLogger(__name__)
_ASSOCF_IS_PROTOCOL = 0x1000
_ASSOCSTR_FRIENDLYAPPNAME = 4


def _association(scheme: str, field: int) -> str:
    """由 Shell 解析当前用户关联，兼容按协议设置与商店应用。"""
    if os.name != "nt" or scheme not in ("http", "https"):
        return ""
    try:
        query = ctypes.WinDLL("shlwapi").AssocQueryStringW
        query.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                          wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        query.restype = ctypes.c_long
        buffer = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buffer))
        if query(_ASSOCF_IS_PROTOCOL, field, scheme, None, buffer, ctypes.byref(size)) == 0:
            return buffer.value.strip()
    except (AttributeError, OSError, ValueError):
        log.debug("无法读取 %s 默认应用名称", scheme)
    return ""


def names() -> dict[str, str]:
    return {scheme: _association(scheme, _ASSOCSTR_FRIENDLYAPPNAME)
            for scheme in ("https", "http")}


def open_page(url: str) -> dict:
    """只交接已核准的网址，不拼接命令，不探测或启动某个浏览器的 EXE。"""
    from . import safelink

    try:
        ok, reason = safelink.check(url, external=True)
    except (TypeError, ValueError, UnicodeError):
        ok, reason = False, "网页地址无效"
    if not ok:
        return {"ok": False, "blocked": True, "error": reason}
    try:
        if os.name == "nt":
            os.startfile(url, "open")
        else:
            import webbrowser
            if not webbrowser.open(url, new=2):
                raise OSError("No handler")
    except (OSError, ValueError, NotImplementedError) as exc:
        code = getattr(exc, "winerror", None)
        log.warning("默认浏览器未接受网页请求，系统错误码 %s", code)
        return {"ok": False, "how": "error",
                "error": ("已取消打开网页" if code == 1223 else
                          "系统未能打开网页。请在系统设置中检查默认浏览器，再重试。")}
    return {"ok": True, "how": "system", "note": "已交给系统默认浏览器"}

"""Extract EC roster pages, using Windows OCR for pages without usable text."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess


_SPARSE_TEXT = 64


def _needs_ocr(page, text: str) -> bool:
    letters = sum(char.isalnum() for char in text)
    if letters >= _SPARSE_TEXT:
        return False
    try:
        if letters:
            return bool(page.images)
        content = page.get_contents()
        return bool(page.get("/Annots") or (content is not None and content.get_data().strip()))
    except Exception:
        return True


def _windows_ocr(path: Path, wanted: list[int]) -> tuple[dict[int, str], str]:
    script = Path(__file__).with_name("ec_ocr.ps1")
    if os.name != "nt" or not script.is_file():
        return {}, "本机 OCR 不可用"
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    if not powershell.is_file():
        return {}, "找不到 Windows PowerShell OCR 组件"

    command = [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", str(script), "-PdfPath", str(path.resolve()),
               "-PageNumbers", ",".join(str(i) for i in wanted)]
    issue = ""
    try:
        result = subprocess.run(command, capture_output=True, check=False,
                                creationflags=subprocess.CREATE_NO_WINDOW,
                                timeout=min(900, 25 + 6 * len(wanted)))
        output = result.stdout
        if result.returncode:
            issue = "Windows OCR 未能读取 PDF"
    except subprocess.TimeoutExpired as exc:
        output, issue = exc.stdout or b"", "Windows OCR 超时"
    except OSError:
        return {}, "无法启动 Windows OCR"

    found = {}
    requested = set(wanted)
    for line in output.decode("utf-8-sig", errors="replace").splitlines():
        try:
            row = json.loads(line)
            index, text = row["index"], row["text"]
            if index in requested and isinstance(text, str):
                found[index] = text.strip()
        except (ValueError, KeyError, TypeError):
            continue
    return found, issue


def extract_pages(path: Path) -> dict:
    """Return one text entry per original page and count pages OCR could not read."""
    from pypdf import PdfReader

    path = Path(path)
    pages: list[str] = []
    wanted = []
    try:
        with path.open("rb") as source:
            reader = PdfReader(source)
            for index, page in enumerate(reader.pages):
                try:
                    text = (page.extract_text(extraction_mode="layout") or "").strip()
                    if not any(char.isalnum() for char in text):
                        text = (page.extract_text() or "").strip()
                except Exception:
                    text = ""
                pages.append(text)
                if _needs_ocr(page, text):
                    wanted.append(index)
    except Exception:
        return {"pages": [], "ocr_pages": 0, "unreadable_pages": 0, "error": "无法解析此 PDF"}

    found, issue = _windows_ocr(path, wanted) if wanted else ({}, "")
    recognized = 0
    for index in wanted:
        text = found.get(index, "")
        if not any(char.isalnum() for char in text):
            continue
        original = pages[index]
        if original and " ".join(original.split()).casefold() not in " ".join(text.split()).casefold():
            text = f"{original}\n\n{text}"
        pages[index] = text
        recognized += 1

    result = {"pages": pages, "ocr_pages": recognized, "unreadable_pages": len(wanted) - recognized}
    if issue and not any(pages):
        result["error"] = issue
    elif not pages:
        result["error"] = "PDF 没有页面"
    return result

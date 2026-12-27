"""识别任务成绩栏的明确状态，区分无有效成绩和暂时无法读取。"""
from __future__ import annotations

import re


_UNGRADED = ("not assessed", "not graded", "ungraded", "待评分", "未评分")
_PLACEHOLDERS = (*_UNGRADED, "not submitted", "n/a", "not applicable", "不适用")
_EMPTY = {"", "-", "—", "–"}


def is_placeholder(text: str) -> bool:
    value = text.strip().casefold()
    return value in _EMPTY or any(label in value for label in _PLACEHOLDERS)


def has_grade(task: dict) -> bool:
    """兼容只存了分数字符串的旧快照。占位文字不算新成绩。"""
    if task.get("grade_unpublished"):
        return False
    return bool(task.get("graded")) or not is_placeholder(str(task.get("score") or ""))


def read_assessment(cell) -> tuple[str, bool]:
    """返回显示文字及是否明确无有效分数。只有正式任务列表可据此更新历史。"""
    if cell is None:
        return "", False
    text = " ".join(cell.get_text(" ").split())
    if text in _EMPTY:
        return text, False

    # 学校的界面语言可以不同，优先看成绩本身的语义标记。
    # 标记必须属于整个分数，不能是旁注、另一项成绩或空模板。
    marker = cell if "label-not-applicable" in cell.get("class", ()) else cell.select_one(".label-not-applicable")
    if (marker is not None and " ".join(marker.get_text(" ").split()) == text
            and not re.search(r"\d", text) and not re.fullmatch(r"[A-F][+-]?", text, re.I)):
        return "N/A", True

    # 单独的 N/A 字样、未提交或空白都不足以推断原有成绩已失效。
    return text, any(label in text.casefold() for label in _UNGRADED)

# -*- coding: utf-8 -*-
"""tasks/workdays.py —— 工作日历判定（技术 Spec V2.1 §7.2：发布任务内查工作日历决定发布或顺延，修 P0-4）。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parent.parent
_CAL_PATH = _ROOT / "config" / "workdays.yaml"

# 默认日历：周末为非工作日；节假日由 config/workdays.yaml: holidays 补充
_DEFAULT_HOLIDAYS: set[str] = set()


def _load_calendar() -> dict:
    """读取工作日历配置（holidays 节假日列表 + 可选 extra_workdays 调休上班日）。"""
    if not _CAL_PATH.exists():
        return {"holidays": [], "extra_workdays": []}
    with open(_CAL_PATH, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return {"holidays": data.get("holidays") or [],
            "extra_workdays": data.get("extra_workdays") or []}


def is_workday(d: date) -> bool:
    """工作日判定：周末默认非工作日；holidays 列表内的日期为假；调休上班日为工作日。"""
    cal = _load_calendar()
    holidays = set(cal["holidays"])
    extra = set(cal["extra_workdays"])
    ds = d.isoformat()
    if ds in extra:
        return True
    if ds in holidays:
        return False
    return d.weekday() < 5


def next_workday(d: date) -> date:
    """自 d 起的下一个工作日（顺延批次以实际发布日编批次号，§6.4）。"""
    cur = d + timedelta(days=1)
    while not is_workday(cur):
        cur += timedelta(days=1)
    return cur

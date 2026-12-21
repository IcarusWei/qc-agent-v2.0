# -*- coding: utf-8 -*-
"""
input_loader.py —— Pipeline [0] 系统基准数据关联 + 输入加载。
加载输入 JSON 并做 pydantic 强校验；校验 system_reference 完整性（缺失则 VR 规则记 N/A）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import List

from src.schemas import CallRecord, SystemReference


def has_valid_system_reference(record: CallRecord) -> bool:
    """检查 VR 要素比对所需的系统基准是否齐全（姓名/手机后四位/身份证后四位）。"""
    sr = record.system_reference
    # 三个基准字段均需非空，缺失时 VR-001/VR-002 无法比对，调用方应记 N/A 转人工
    return (
        sr is not None
        and bool(sr.cust_name)
        and bool(sr.apply_phone_last4)
        and bool(sr.id_last4)
    )


def load_call(path: Path) -> CallRecord:
    """从单个 JSON 文件加载一通通话记录。

    输入校验失败时抛出异常（调用方捕获后标记数据异常、强制人工，不猜值）。
    """
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    record = CallRecord.model_validate(data)
    # system_reference 缺失不阻断加载（由规则层记 N/A），但补一个空对象占位避免 None 判断散落各处
    if record.system_reference is None:
        record.system_reference = SystemReference()
    return record


def load_calls(inputs_dir: str) -> List[CallRecord]:
    """批量加载目录下所有通话 JSON（按文件名排序，保证评测顺序稳定）。"""
    root = Path(inputs_dir)
    files = sorted(p for p in root.glob("*.json"))
    return [load_call(p) for p in files]

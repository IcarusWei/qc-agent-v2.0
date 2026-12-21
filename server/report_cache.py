# -*- coding: utf-8 -*-
"""
report_cache.py —— ReAct 报告缓存（技术 Spec V2.0 5.3）。
同一批次输入未变化时直接复用已生成的报告，避免重复消耗 LLM token；
输入指纹变化（重新初检/结果变化）后缓存自动失效。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Optional

from src.schemas import InspectionReport

# 报告输出根目录（与初检报告同目录）
REPORTS_DIR = Path(__file__).resolve().parent.parent / "reports"


def batch_fingerprint(reports: list[InspectionReport]) -> str:
    """计算批次指纹：对全部初检结果（call_id/风险/必审/命中明细）做稳定哈希。

    输入未变 → 初检结果不变 → 指纹不变 → 命中缓存；任何一通结果变化都会改变指纹。
    """
    payload = sorted(
        (
            r.call_id, r.call_risk_level, str(r.must_review),
            str(r.invalid_sample),
            json.dumps([f.model_dump(mode="json") for f in r.findings],
                       sort_keys=True, ensure_ascii=False),
        ) for r in reports
    )
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def load_cached_report(kind: str, key: str) -> Optional[str]:
    """读缓存报告；kind 为 batch / call_{id}，key 为指纹。未命中返回 None。"""
    p = REPORTS_DIR / f"react_report_{kind}_{key}.md"
    return p.read_text(encoding="utf-8") if p.exists() else None


def save_report(kind: str, key: str, markdown: str, trace: dict) -> str:
    """保存报告 Markdown 与 ReAct 全轨迹 JSON 侧车文件（技术 Spec V2.0 5.3 可审计要求）。"""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    p = REPORTS_DIR / f"react_report_{kind}_{key}.md"
    p.write_text(markdown, encoding="utf-8")
    # 轨迹侧车文件：同名单 .trace.json，页面可展开查看每步 Thought/Action/Observation
    (REPORTS_DIR / f"react_report_{kind}_{key}.trace.json").write_text(
        json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(p)

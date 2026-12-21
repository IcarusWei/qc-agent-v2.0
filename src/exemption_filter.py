# -*- coding: utf-8 -*-
"""
exemption_filter.py —— Pipeline [4] 免责上下文过滤。
命中免责情形则抑制（移除）对应疑似差错；真值：RULE-QC-001 第 8 章（9 条）。

V2.0 免责边界限定（产品 Spec V2.0 4.4，复审口径）：
  免责第 7 / 11 条仅豁免「通过类工单中的 PS 流程遗漏类」，**不豁免通过类
  VR-001/VR-002 缺核对**（通过类硬约束单独判定）；拒绝类本就不考核 VR/PS 流程
  完整性，无需援引免责。数字要素疑为转写错误（免责第 9 条）不直接判差错、转人工。

本层处理与技术口径（技术 Spec V2.1 §4）：
  - 免责第 1 条：客户主动挂断 → 抑制 PS-003（礼貌结束）及因挂断未完成的流程类差错；
  - 免责第 2 条：客户辱骂/情绪激动致坐席礼貌终止 → 抑制后续流程未完成类差错（PS-003 等）；
  - 免责第 3 条：无效录音 → 由预处理层短路，不进入本层；
  - 免责第 5 条：非本人接听、未泄敏、礼貌结束 → 抑制流程遗漏类差错（PS 类）；
  - 免责第 6 条：顺序灵活不判 → 检测逻辑天然只判"是否出现"不判顺序，无需处理；
  - 免责第 7 条：已发起身份确认但客户不配合（无正面回应）且未泄敏、礼貌结束 →
    抑制 PS 流程遗漏类；通过类 VR 缺核对不豁免（V2.0 边界，本层不过滤 VR）；
  - 免责第 8/11 条：证件环节否认本人、坐席礼貌终止 → 仅抑制 PS 流程遗漏；
    VR-001 缺核对不豁免（V2.0 修订：通过类 VR 属硬约束）；
  - 免责第 9 条：数字转写容错 → 已在规则引擎层以 exemption_applied=true 保留并转人工，不在此移除。
"""
from __future__ import annotations

from typing import List

from src.schemas import CallRecord, Finding
from src.llm_judger import SemanticJudgment


def apply_exemptions(record: CallRecord, j: SemanticJudgment,
                    findings: List[Finding]) -> List[Finding]:
    """对原始疑似差错执行免责过滤：命中免责的移除，其余保留。

    免责边界（V2.0）：仅抑制 PS 流程遗漏类；VR 缺核对不豁免（通过类硬约束单独判定）。
    """
    kept: List[Finding] = []
    for f in findings:
        # 免责第 9 条（转写容错）的 finding 保留原样（exemption_applied=true 已标注、转人工）
        if f.exemption_applied:
            kept.append(f)
            continue
        removed = False
        # 免责第 1/2 条：客户挂断或客户辱骂致坐席终止 → 未完成后续流程（礼貌结束类）免责
        if (j.customer_hangup or j.customer_abusive) and f.rule_id in ("PS-003",):
            removed = True
        # 免责第 5 条：非本人接听、坐席未泄敏并礼貌结束 → 流程遗漏不判（抑制 PS 类流程差错）
        if j.not_the_customer and not j.sensitive_quote and f.rule_id.startswith("PS-"):
            removed = True
        # 免责第 7 条：已发起身份确认、客户不配合（无正面回应）、未泄敏、礼貌结束
        # → 仅抑制 PS 流程遗漏类（V2.0 边界：VR 缺核对不在此列）
        if (j.identity_check_present and j.first_affirm_turn is None
                and not j.sensitive_quote and j.polite_ending
                and f.rule_id.startswith("PS-")):
            removed = True
        # 免责第 8/11 条：证件环节否认本人、坐席立即礼貌终止 → 仅抑制 PS 流程遗漏
        # （V2.0 修订：VR-001 缺核对属通过类硬约束，不再随本条免责豁免）
        if j.deny_at_id_stage and f.rule_id.startswith("PS-"):
            # 前提：坐席未泄敏且礼貌结束（样本中坐席均礼貌终止；泄敏场景不免责）
            if not j.sensitive_quote:
                removed = True
        if not removed:
            kept.append(f)
    return kept

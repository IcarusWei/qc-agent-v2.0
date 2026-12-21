# -*- coding: utf-8 -*-
"""
aggregator.py —— Pipeline [4.5 候选聚合] + [5] 聚合与初检报告生成。
聚合规则（真值：产品 Spec V2.0 4.5 / 11.2）：

  - 全量列出疑似问题，不合并、不丢条；同一泄敏事件候选全列、统一标注
    candidate_group_id（组内所有成员含最终命中项共用组号，组关系不断裂）；
  - 通话级风险等级仅按 is_final_hit=true 命中条的最高等级计（复审 P1-4）：
    任一最终严重→high；仅最终一般→medium；无最终命中→qualified；无效样本→n/a；
    候选（is_final_hit=false）不抬高等级、只触发 must_review；
  - must_review（产品 V2.0 5.1 口径）：findings 非空（不论严重/一般）/ 无效样本 /
    数据异常（task_type 空值·等待终审）/ 低置信 / 缺系统基准 → true，100% 人工复核；
  - 无效样本：call_risk_level 置 n/a、findings 置空，不并入统计；
  - task_type 空值（等待终审）：仍产出初检报告（must_review=true、task_type_pending=true、
    不做通过类规则路由——已在规则层实现），无最终命中时风险记 n/a、不输出确定性合格结论。

本模块同时提供整条 Pipeline 的编排入口 run_inspection()（六阶段串联）。
"""
from __future__ import annotations

from typing import Dict, List, Optional

from src.schemas import CallRecord, Finding, InspectionReport, Severity
from src.preprocessor import is_invalid_sample
from src.llm_judger import SemanticJudger, SemanticJudgment
from src.rule_engine import judge_call
from src.exemption_filter import apply_exemptions

# 参与同一泄敏事件候选组的规则（产品 Spec V2.0 4.5：CRL-003 / CRL-004 / PS-001 互斥）
_LEAK_RULES = ("CRL-003", "CRL-004", "PS-001")


def apply_candidate_aggregation(record: CallRecord, findings: List[Finding],
                                j: SemanticJudgment) -> List[Finding]:
    """Pipeline [4.5]：同一泄敏事件候选聚合（产品 Spec V2.0 4.5，候选全列 + 人工择一）。

    触发条件：存在泄敏事件（j.first_sensitive_turn 非空）且命中条目中含泄敏类规则。
    组装规则：
      - 组号 = LEAK-{call_id}-01（单一泄敏事件模型，本版以首次泄敏轮次为事件锚点）；
      - 组内全部成员（含最终命中项）统一标注 candidate_group_id；
      - 最终命中择定（互斥穷尽 + 具体性优先）：PS-001 > CRL-003 > CRL-004；
      - 其余成员置 is_candidate=true / is_final_hit=false，并补齐 candidate_reason；
      - 前提不成立的候选（如 CRL-004 在全程无确认话术时）由规则层标 precondition_met=false。
    无泄敏事件的命中（如 VR 类、普通 PS 类）不参与分组，candidate_group_id=null。
    """
    # 泄敏事件不存在（无首次泄敏轮次）→ 无候选组
    if j.first_sensitive_turn is None:
        return findings
    members = [f for f in findings if f.rule_id in _LEAK_RULES]
    if not members:
        return findings

    group_id = f"LEAK-{record.call_id}-01"  # 组号：同一泄敏事件统一编号（组关系不断裂）
    # 最终命中择定：PS-001（兜底·严重）> CRL-003（具体·严重）> CRL-004（一般）
    final_rule = next((rid for rid in ("PS-001", "CRL-003", "CRL-004")
                       if any(f.rule_id == rid for f in members)), None)

    for f in members:
        f.candidate_group_id = group_id  # 组内所有成员（含最终命中项）共用组号
        if f.rule_id == final_rule:
            # 最终命中项：is_candidate=false、is_final_hit=true（默认即 true，显式声明）
            f.is_candidate = False
            f.is_final_hit = True
        else:
            # 线索候选：不作为独立定责项，由人工复核择一/校验
            f.is_candidate = True
            f.is_final_hit = False
            if not f.candidate_reason:
                f.candidate_reason = (
                    f"候选：与 {final_rule} 同属一个泄敏事件（事件锚点 turn#{j.first_sensitive_turn}），"
                    f"按候选全列；最终命中为 {final_rule}，本条是否采纳由人工择一确定"
                )
    return findings


def aggregate(record: CallRecord, findings: List[Finding],
              transcription_review: bool = False,
              task_type_pending: bool = False) -> InspectionReport:
    """聚合单通结果，生成初检报告。

    - 风险等级仅按 is_final_hit=true 且未被免责抑制的命中条计（候选不抬高等级）；
    - must_review 按 V2.0 口径：findings 非空 / 转写容错 / 等待终审 / 无效样本 → true。
    """
    # 有效命中 = 最终命中且未被免责抑制（免责抑制条保留在 findings 中供追溯，不计级）
    effective = [f for f in findings if f.is_final_hit and not f.exemption_applied]
    if any(f.severity == Severity.SEVERE.value for f in effective):
        risk, must = "high", True
    elif effective:
        risk, must = "medium", True
    elif task_type_pending:
        # 等待终审且无最终命中：不输出确定性合格结论（修技术 P0-5）
        risk, must = "n/a", True
    else:
        risk, must = "qualified", False
    # must_review V2.0 口径：findings 非空（含候选线索与免责保留条）即强制人工必审
    if findings:
        must = True
    # 转写容错（免责第 9 条）虽不判差错，但必须转人工复核
    if transcription_review:
        must = True
    # 按（命中轮次, 规则编号）排序，输出稳定可复现
    ordered = sorted(findings, key=lambda f: (f.matched_turn_id, f.rule_id))
    return InspectionReport(
        call_id=record.call_id,
        call_risk_level=risk,
        must_review=must,
        task_type_pending=task_type_pending,
        invalid_sample=False,
        findings=ordered,
    )


def run_inspection(record: CallRecord, config: Dict,
                   judger: Optional[SemanticJudger] = None) -> InspectionReport:
    """执行完整六阶段初检 Pipeline（技术 Spec V2.1 §3 数据流）：
    [0] 输入加载已完成 → [1] 有效性判定 → [1.5] task_type 校验 →
    [2/3] 语义判定+规则引擎 → [4] 免责过滤 → [4.5] 候选聚合 → [5] 聚合报告
    """
    # [1] 预处理与有效性判定：无效样本短路，findings 置空、不予判定
    if is_invalid_sample(record):
        return InspectionReport(
            call_id=record.call_id,
            call_risk_level="n/a",  # 无效样本不判定，不并入 qualified/high/medium 统计
            must_review=True,  # 无效样本不判差错，但需转人工确认（对齐标注 must_review=true）
            invalid_sample=True,
            findings=[],
        )
    # [3] LLM/启发式语义判定
    if judger is None:
        judger = SemanticJudger()
    judgment: SemanticJudgment = judger.judge(record)
    # [2] 规则引擎（确定性命中 + VR 精确比对，消费语义判定结果；
    #     task_type 空值/等待终审由规则层路由为不做通过类规则扫描）
    rules_enabled = config.get("rules", {}).get("enabled")
    raw_findings = judge_call(record, judgment, rules_enabled)
    # [4] 免责上下文过滤
    filtered = apply_exemptions(record, judgment, raw_findings)
    # [4.5] 同一泄敏事件候选聚合（候选全列 + 组号统一 + 最终命中择定）
    aggregated = apply_candidate_aggregation(record, filtered, judgment)
    # [5] 聚合：转写容错（免责第 9 条）命中时强制转人工；task_type 空值标记等待终审
    transcription_review = any(f.exemption_applied for f in aggregated)
    return aggregate(
        record, aggregated, transcription_review,
        task_type_pending=record.task_type is None,
    )

# -*- coding: utf-8 -*-
"""
workflow/assembly.py —— 节点⑤ 报告生成：三段式确定性装配 + 双受众发布件（技术 Spec V2.1 §8.1）。

装配为纯确定性过程（无 LLM 调用；ReAct 解读层在 server/ 独立提供）：
  - reviewed_audio_summary：已人工复核通话段（node4 完成，含终审定级与命中明细）；
  - auto_passed_summary：自动合格段（免复核直通且未入抽检）；
  - aggregated_summary：聚合统计段（全量口径指标，含覆盖率/规则分布）；
  三段互不重叠、无重复计数。

双受众（产品 V2.0 §12）：
  - operator_report（业务员版）：面向坐席本人的当日结论汇总，不跨人泄露；
  - qc_highrisk_report（质检版）：高风险明细 + 规则命中分布 + 复核覆盖率。

更正发布件（修 P1-2）：仅包含被申诉改判的单通结论，不重发当日其他通话。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import db
from db import QcCall, QcCallConclusion, QcFinding, QcBatchReport, session_scope
from db.models import REPORT_DRAFT
from workflow.nodes import persist_inspection  # noqa: F401  （文档化依赖）


def collect_day_calls(publish_date: str) -> List[Dict[str, Any]]:
    """收集待发布通话（正常批次口径）：已完成初检/复核且结论尚未挂任何发布批次。"""
    with session_scope() as s:
        calls = s.query(QcCall).filter(
            QcCall.state.in_(("reviewed", "passed"))).all()
        rows: List[Dict[str, Any]] = []
        for call in calls:
            concl = db.get_current_conclusion(s, call.call_id)
            if concl is None or concl.source_batch_id:
                continue  # 已进过批次的不重复入批（历史批次不重算不覆盖）
            findings = s.query(QcFinding).filter(
                QcFinding.call_id == call.call_id,
                QcFinding.call_conclusion_version == concl.call_conclusion_version
            ).order_by(QcFinding.seq).all()
            rows.append({
                "call_id": call.call_id,
                "agent_id": call.agent_id,
                "task_type": call.task_type,
                "risk_level": concl.call_risk_level,
                "must_review": concl.must_review,
                "invalid_sample": call.invalid_sample,
                "task_type_pending": concl.task_type_pending,
                "state": call.state,
                "findings": [_finding_view(f) for f in findings],
            })
        return rows


def collect_correction_calls(call_id: str) -> List[Dict[str, Any]]:
    """更正发布件口径（修 P1-2）：仅收集被申诉改判的单通结论，不重发其他通话。"""
    with session_scope() as s:
        call = s.get(QcCall, call_id)
        concl = db.get_current_conclusion(s, call_id)
        if call is None or concl is None:
            return []
        findings = s.query(QcFinding).filter(
            QcFinding.call_id == call_id,
            QcFinding.call_conclusion_version == concl.call_conclusion_version
        ).order_by(QcFinding.seq).all()
        return [{
            "call_id": call_id,
            "agent_id": call.agent_id,
            "task_type": call.task_type,
            "risk_level": concl.call_risk_level,
            "must_review": concl.must_review,
            "invalid_sample": call.invalid_sample,
            "task_type_pending": concl.task_type_pending,
            "state": call.state,
            "findings": [_finding_view(f) for f in findings],
        }]


def _finding_view(f: QcFinding) -> Dict[str, Any]:
    """命中明细的对外视图字段（证据链完整保留，供复核/申诉追溯）。"""
    return {
        "seq": f.seq, "rule_id": f.rule_id, "severity": f.severity,
        "is_candidate": f.is_candidate, "is_final_hit": f.is_final_hit,
        "candidate_group_id": f.candidate_group_id,
        "precondition_met": f.precondition_met,
        "candidate_reason": f.candidate_reason,
        "matched_turn_id": f.matched_turn_id, "evidence_quote": f.evidence_quote,
        "hit_time": f.hit_time, "judge_channel": f.judge_channel,
        "confidence": f.confidence,
        "exemption_applied": f.exemption_applied, "exemption_basis": f.exemption_basis,
        "reported_value": f.reported_value, "system_value": f.system_value,
        "value_match": f.value_match, "source": f.source,
    }


# ==================== 三段式确定性装配 ====================

def assemble_three_segments(calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """三段式装配：reviewed / auto_passed / aggregated（互不重叠、无重复计数）。"""
    # 段一：已人工复核录音（node4 完成或 must_review 完成的通话）
    reviewed = [c for c in calls if c["state"] == "reviewed"]
    # 段二：自动合格（免复核直通：初检合格且未入抽检、未触发必审）
    auto_passed = [c for c in calls if c["state"] == "passed"]
    # 段三：聚合统计（全量口径 = 段一 ∪ 段二 ∪ 无效样本，全部通话）
    aggregated = _aggregate_stats(calls)
    return {
        "reviewed_audio_summary": {
            "count": len(reviewed),
            "calls": [_call_view(c) for c in reviewed],
        },
        "auto_passed_summary": {
            "count": len(auto_passed),
            "call_ids": [c["call_id"] for c in auto_passed],
        },
        "aggregated_summary": aggregated,
    }


def _call_view(c: Dict[str, Any]) -> Dict[str, Any]:
    """已复核通话的发布件视图（含终审定级与最终命中明细）。"""
    final_hits = [f for f in c["findings"] if f["is_final_hit"] and not f["exemption_applied"]]
    candidates = [f for f in c["findings"] if f["is_candidate"]]
    return {
        "call_id": c["call_id"], "agent_id": c["agent_id"],
        "risk_level": c["risk_level"], "task_type": c["task_type"],
        "task_type_pending": c["task_type_pending"],
        "invalid_sample": c["invalid_sample"],
        "final_hits": [f["rule_id"] for f in final_hits],
        "candidates": [{"seq": f["seq"], "rule_id": f["rule_id"]} for f in candidates],
        "findings": c["findings"],
    }


def _aggregate_stats(calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """全量口径聚合统计：风险分布 / 规则命中分布 / 复核覆盖率 / 候选统计。"""
    total = len(calls)
    invalid = [c for c in calls if c["invalid_sample"]]
    effective_calls = [c for c in calls if not c["invalid_sample"]]
    risk_dist = {"high": 0, "medium": 0, "qualified": 0, "n/a": 0}
    rule_dist: Dict[str, int] = {}
    candidate_count = 0
    must_review_count = 0
    for c in effective_calls:
        risk_dist[c["risk_level"]] = risk_dist.get(c["risk_level"], 0) + 1
        if c["must_review"]:
            must_review_count += 1
        for f in c["findings"]:
            if f["is_final_hit"] and not f["exemption_applied"]:
                rule_dist[f["rule_id"]] = rule_dist.get(f["rule_id"], 0) + 1
            if f["is_candidate"]:
                candidate_count += 1
    # must_review 覆盖率：必审通话中实际完成人工复核的比例（验收红线 100%）
    reviewed = [c for c in calls if c["state"] == "reviewed"]
    must_review_done = [c for c in reviewed if c["must_review"]]
    coverage = round(len(must_review_done) / must_review_count, 4) if must_review_count else 1.0
    return {
        "total_calls": total,
        "invalid_samples": len(invalid),
        "effective_calls": len(effective_calls),
        "risk_distribution": risk_dist,
        "rule_hit_distribution": rule_dist,
        "candidate_total": candidate_count,
        "must_review_count": must_review_count,
        "must_review_coverage": coverage,
        "reviewed_count": len(reviewed),
        "auto_passed_count": sum(1 for c in calls if c["state"] == "passed"),
    }


# ==================== 双受众发布件 ====================

def build_operator_report(calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """业务员版日批报告（产品 V2.0 §12）：按坐席分组、仅本人可见口径，自我改进导向。

    个人视图过滤在 server/auth 层做（业务员仅见自己条目）；本函数产出全量分组，
    由 API 按当前用户 agent_id 过滤下发。
    """
    by_agent: Dict[str, List[Dict[str, Any]]] = {}
    for c in calls:
        by_agent.setdefault(c["agent_id"], []).append(c)
    agents = {}
    for agent_id, agent_calls in by_agent.items():
        hits = []
        for c in agent_calls:
            for f in c["findings"]:
                if f["is_final_hit"] and not f["exemption_applied"]:
                    hits.append({"call_id": c["call_id"], "rule_id": f["rule_id"],
                                 "severity": f["severity"], "evidence_quote": f["evidence_quote"]})
        agents[agent_id] = {
            "calls_total": len(agent_calls),
            "high_risk_calls": sum(1 for c in agent_calls if c["risk_level"] == "high"),
            "medium_risk_calls": sum(1 for c in agent_calls if c["risk_level"] == "medium"),
            "final_hits": hits,
        }
    return {"audience": "operator", "by_agent": agents}


def build_qc_highrisk_report(calls: List[Dict[str, Any]],
                             assembly: Dict[str, Any]) -> Dict[str, Any]:
    """质检版高风险日批报告：高风险明细 + 规则分布 + 覆盖率（质检管理视角）。"""
    high = [c for c in calls if c["risk_level"] == "high"]
    medium = [c for c in calls if c["risk_level"] == "medium"]
    return {
        "audience": "qc",
        "high_risk_calls": [_call_view(c) for c in high],
        "medium_risk_calls": [_call_view(c) for c in medium],
        "aggregated_summary": assembly["aggregated_summary"],
    }


# ==================== 批次落库（draft 草稿） ====================

def persist_batch_draft(draft_batch_id: str, publish_date: str,
                        assembly: Dict[str, Any], operator: Dict[str, Any],
                        qc_report: Dict[str, Any], is_correction: bool = False,
                        call_ids: Optional[List[str]] = None) -> None:
    """装配结果落 qc_batch_report（draft 草稿）。

    批次号策略（§6.4）：装配期用占位批次号 DRAFT-{YYYYMMDD}[-CORR]；
    17:00 发布时以实际发布日编正式批次号 PUB-{YYYYMMDD}-{NN} / PUB-...-CORR-{NN}
    （顺延批次以实际发布日编批次号），发布任务内完成占位→正式的替换落库。
    """
    with session_scope() as s:
        row = s.get(QcBatchReport, (draft_batch_id, 0))
        if row is None:
            row = QcBatchReport(publish_batch_id=draft_batch_id, batch_report_version=0,
                                publish_date=publish_date, report_status=REPORT_DRAFT,
                                is_correction=is_correction)
            s.add(row)
        row.reviewed_audio_summary = db.dump_report(assembly["reviewed_audio_summary"])
        row.auto_passed_summary = db.dump_report(assembly["auto_passed_summary"])
        row.aggregated_summary = db.dump_report(assembly["aggregated_summary"])
        row.operator_report = db.dump_report(operator)
        row.qc_highrisk_report = db.dump_report(qc_report)


def assemble_and_persist(publish_date: str,
                          correction_call_id: Optional[str] = None) -> Dict[str, Any]:
    """节点⑤ 主入口：装配 + 落 draft 草稿批次（更正发布件仅含被改判单通）。

    返回装配快照（批次号 draft_id、三段、双受众），供节点⑥ 审核上下文。
    """
    if correction_call_id:
        calls = collect_correction_calls(correction_call_id)
        draft_id = f"DRAFT-{publish_date}-CORR"
    else:
        calls = collect_day_calls(publish_date)
        draft_id = f"DRAFT-{publish_date}"
    assembly = assemble_three_segments(calls)
    operator = build_operator_report(calls)
    qc_report = build_qc_highrisk_report(calls, assembly)
    persist_batch_draft(draft_id, publish_date, assembly, operator, qc_report,
                        is_correction=correction_call_id is not None)
    return {"draft_batch_id": draft_id, "publish_date": publish_date,
            "correction_call_id": correction_call_id,
            "call_ids": [c["call_id"] for c in calls],
            "assembly": assembly, "operator_report": operator,
            "qc_highrisk_report": qc_report}

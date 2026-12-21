# -*- coding: utf-8 -*-
"""
workflow/appeal.py —— 申诉子流程（技术 Spec V2.1 §5.5 / §6.3 两层版本联动，决策 Q1=方案 A）。

时序写死（修 P0-1/P0-2）：
  发起（create_appeal）  ：仅建 qc_appeal(appeal_pending)，不递增 call_conclusion_version、
                          不新增 qc_call_conclusion、不动 is_current；
  终审改判（resolve_overturn）：新增结论 v+1（初时 is_current=false）+ 修正派生 findings
                          （按终审改判指令生成 v+1 快照，来源=申诉派生）+ 独立更正发布件
                          （仅含被改判单通，重过节点⑥至 ready_to_publish）；
  发布落 published 后     ：is_current 原子切换（db.switch_current_conclusion，P0-1 时序）；
  终审维持（resolve_maintain）：直接归档 archived_appeal_maintained，不产生任何新版本。
"""
from __future__ import annotations

from typing import Any, Dict

import db
from db import (
    QcAppeal, QcBatchReport, QcCall, QcCallConclusion, QcFinding,
    session_scope,
)
from db.models import (
    APPEAL_PENDING, APPEAL_RESOLVED, ARCHIVE_MAINTAINED, REPORT_DRAFT,
)
from workflow import graph as graphs


def create_appeal(call_id: str, appealer: str, reason: str) -> str:
    """发起申诉：仅建 qc_appeal 记录（appeal_pending），版本与 is_current 均不动（修 P0-2）。"""
    appeal_id = f"APPEAL-{call_id}-{_seq()}"
    with session_scope() as s:
        call = s.get(QcCall, call_id)
        if call is None:
            raise ValueError(f"通话不存在：{call_id}")
        if call.archive_status != "none":
            raise ValueError("归档后不可申诉（当前 is_current 版本已冻结）")
        s.add(QcAppeal(appeal_id=appeal_id, call_id=call_id, appealer=appealer,
                       appeal_status=APPEAL_PENDING, reason=reason))
    return appeal_id


def resolve_overturn(appeal_id: str, reviewer: str,
                     corrections: Dict[str, Any]) -> Dict[str, Any]:
    """终审改判：派生新结论版本 + 更正发布件重过节点⑥（至 ready_to_publish）。

    corrections 结构（申诉终审指令）：
      { review_id, comment,
        misreport_release: [seq],          # 改判放行的命中条目
        candidate_adopt_seq: int|null,     # 改判择定的候选
        exemption_add: [{seq, basis}],    # 改判补充免责
        final_grading: high|medium|qualified }
    新版本 findings = 当前 is_current 版本快照 + 终审改判指令应用结果（来源=appeal_derivative）。
    """
    with session_scope() as s:
        appeal = s.get(QcAppeal, appeal_id)
        if appeal is None or appeal.appeal_status != APPEAL_PENDING:
            raise ValueError("申诉不存在或已终审")
        call_id = appeal.call_id
        cur = db.get_current_conclusion(s, call_id)
        if cur is None:
            raise ValueError("当前结论版本缺失")
        new_ver = db.next_conclusion_version(s, call_id)

        # 1) 复制当前版本快照到 v+1（来源=申诉派生）
        old_findings = s.query(QcFinding).filter(
            QcFinding.call_id == call_id,
            QcFinding.call_conclusion_version == cur.call_conclusion_version
        ).order_by(QcFinding.seq).all()
        rows = []
        for f in old_findings:
            rows.append({c: getattr(f, c) for c in (
                "rule_id", "severity", "is_candidate", "candidate_group_id",
                "is_final_hit", "precondition_met", "candidate_reason",
                "matched_turn_id", "evidence_quote", "hit_time", "judge_channel",
                "confidence", "exemption_applied", "exemption_basis",
                "reported_value", "system_value", "value_match")})
        for i, r in enumerate(rows, start=1):
            s.add(QcFinding(call_id=call_id, call_conclusion_version=new_ver,
                            seq=i, source="appeal_derivative", **r))

        # 2) 应用终审改判指令到新版本
        _apply_corrections(s, call_id, new_ver, corrections)

        # 3) 重算新版本结论等级（口径同节点④回填：仅最终命中且未免责抑制条计级）
        new_findings = s.query(QcFinding).filter(
            QcFinding.call_id == call_id,
            QcFinding.call_conclusion_version == new_ver).all()
        effective = [f for f in new_findings if f.is_final_hit and not f.exemption_applied]
        grading = corrections.get("final_grading")
        if grading:
            risk = grading
        elif any(f.severity == "严重" for f in effective):
            risk = "high"
        elif effective:
            risk = "medium"
        else:
            risk = "qualified"

        # 4) 新结论版本行（is_current=false！切换时序严格在更正发布件 published 之后，修 P0-1）
        s.add(QcCallConclusion(call_id=call_id, call_conclusion_version=new_ver,
                               is_current=False, call_risk_level=risk,
                               must_review=cur.must_review,
                               task_type_pending=cur.task_type_pending))
        # 5) 申诉终审记录（node=appeal，修 P1-7）
        db.upsert_review(s, corrections["review_id"], node="appeal", call_id=call_id,
                         call_conclusion_version=new_ver, reviewer=reviewer,
                         decision="overturn",
                         issue_marks=db.dump_report(corrections.get("issue_marks") or []),
                         grading=risk, comment=corrections.get("comment") or "")
        # 6) 申诉状态收口
        appeal.appeal_status = APPEAL_RESOLVED
        appeal.final_decision = "overturn"
        appeal.corrected_call_conclusion_version = new_ver
        _call = s.get(QcCall, call_id)
        if _call is not None:
            _call.state = "appeal_resolved"

    # 7) 更正发布件重过节点⑥（独立更正批次，仅含被改判单通，修 P1-2/P1-10）
    publish_date = _today()
    result = graphs.start_batch_review(publish_date, correction_call_id=call_id)
    return {"appeal_id": appeal_id, "call_id": call_id,
            "new_version": new_ver, "risk": risk,
            "batch_result": _strip(result)}


def _apply_corrections(s, call_id: str, version: int, corrections: Dict[str, Any]) -> None:
    """把终审改判指令应用到指定结论版本的 qc_finding 行（幂等语义同节点④）。"""
    findings = s.query(QcFinding).filter(
        QcFinding.call_id == call_id,
        QcFinding.call_conclusion_version == version).all()
    release = set(corrections.get("misreport_release") or [])
    adopt_seq = corrections.get("candidate_adopt_seq")
    for f in findings:
        if f.seq in release:
            f.is_final_hit = False
            f.source = "appeal_derivative"
        if adopt_seq is not None and f.candidate_group_id:
            if f.seq == adopt_seq:
                f.is_candidate, f.is_final_hit = False, True
                f.source = "appeal_derivative"
            else:
                f.is_candidate, f.is_final_hit = True, False
    for item in (corrections.get("exemption_add") or []):
        for f in findings:
            if f.seq == item.get("seq"):
                f.exemption_applied = True
                f.exemption_basis = str(item.get("basis", ""))


def resolve_maintain(appeal_id: str, reviewer: str, comment: str) -> Dict[str, Any]:
    """终审维持：直接归档（archived_appeal_maintained），不产生任何新版本（修 P0-2）。"""
    with session_scope() as s:
        appeal = s.get(QcAppeal, appeal_id)
        if appeal is None or appeal.appeal_status != APPEAL_PENDING:
            raise ValueError("申诉不存在或已终审")
        appeal.appeal_status = APPEAL_RESOLVED
        appeal.final_decision = "maintain"
        db.upsert_review(s, f"APR-{appeal_id}", node="appeal", call_id=appeal.call_id,
                         call_conclusion_version=db.next_conclusion_version(
                             s, appeal.call_id) - 1 if _has_conclusion(
                             s, appeal.call_id) else 0,
                         reviewer=reviewer, decision="maintain", comment=comment)
        db.archive_call(s, appeal.call_id, ARCHIVE_MAINTAINED)
    return {"appeal_id": appeal_id, "final_decision": "maintain"}


def _has_conclusion(s, call_id: str) -> bool:
    return s.query(QcCallConclusion).filter(QcCallConclusion.call_id == call_id).count() > 0


def _seq() -> str:
    """申诉号自增序号（时间戳+随机尾，demo 唯一性足够）。"""
    import time
    return f"{int(time.time() * 1000) % 10**10:010d}"


def _today() -> str:
    from datetime import date
    return date.today().isoformat()


def _strip(result: Dict[str, Any]) -> Dict[str, Any]:
    """LangGraph 返回值裁剪（去掉超大 state，仅保留批次关键游标）。"""
    if not isinstance(result, dict):
        return {"stage": str(result)}
    return {k: result.get(k) for k in ("publish_batch_id", "stage", "round",
                                       "review_decision")}

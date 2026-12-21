# -*- coding: utf-8 -*-
"""
workflow/nodes.py —— LangGraph 图节点函数（技术 Spec V2.1 §5.1~§5.4）。

单通图节点：
  node2_inspect      混合判定（含 [1.5] task_type 校验与 §5.4 等待终审重入）
  route3              录音复核路由（must_review / sampled_review / 免复核直通）
  node4_audio_review  录音级复核（interrupt 挂起，回填以 review_id 幂等落库）

关键设计（§5.3 断点续跑）：
  - 挂起期不重发 LLM 请求：判定在 node2 完成并落 qc_finding；node4 函数体内无任何
    LLM 调用，仅「读已落库结果 + 等待/落库回填」幂等操作，interrupt 恢复重跑结果一致；
  - 回填落库以 review_id 为幂等键（修 P1-2）：同一 review_id 重复提交只落一次，
    qc_finding 更新与图恢复各只触发一次；
  - task_type 空值挂起前仍产出初检报告（修 P0-5：must_review=true、不做通过类规则、
    不输出确定性结论）；回填后 node2 重跑做全量判定并覆盖 v0 快照（版本不递增，
    版本递增仅发生在申诉改判，修 P0-2）。
"""
from __future__ import annotations

from typing import Any, Dict

from src.cli import build_judger, load_config
from src.schemas import CallRecord, InspectionReport

import db
from db import (
    QcCall, QcCallConclusion, QcFinding,
    session_scope,
)
from workflow.sampler import apply_sampling

# 模块级缓存配置（避免每个节点重复读盘）
_CONFIG = None


def _cfg() -> Dict:
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = load_config()
    return _CONFIG


def thread_id_for_call(call_id: str) -> str:
    """单通图 thread_id 由 call_id 派生（§5.1：一通一图实例）。"""
    return f"call-{call_id}"


# ==================== 判定结果落库（node2 → qc_call/qc_finding/结论 v0） ====================

def persist_inspection(record: CallRecord, report: InspectionReport,
                       replace_version0: bool = False) -> None:
    """初检结果落库：qc_call 主数据 + qc_finding v0 快照 + qc_call_conclusion v0。

    - 初检结论版本固定 v0 且 is_current=true（§6.3：初检与首发 v0 即当前版）；
    - task_type 回填重入时 replace_version0=True：覆盖 v0 快照（未发布前可重写，
      版本不递增），避免重复条目；
    - invalid_sample：findings 置空、risk=n/a 已由内核处理，此处只落库。
    """
    with session_scope() as s:
        call = s.get(QcCall, record.call_id)
        if call is None:
            call = QcCall(call_id=record.call_id)
            s.add(call)
        call.task_type = record.task_type.value if record.task_type else None
        call.agent_id = record.agent_id
        call.invalid_sample = report.invalid_sample
        call.call_risk_level = report.call_risk_level
        call.must_review = report.must_review
        call.state = "inspecting"

        # v0 结论：首建 is_current=true；重入覆盖（task_type_pending 更新）
        concl = s.get(QcCallConclusion, (record.call_id, 0))
        if concl is None:
            concl = QcCallConclusion(call_id=record.call_id, call_conclusion_version=0,
                                      is_current=True)
            s.add(concl)
        concl.call_risk_level = report.call_risk_level
        concl.must_review = report.must_review
        concl.task_type_pending = report.task_type_pending

        # findings v0 快照（重入时先清旧再插，保证不重复）
        if replace_version0:
            s.query(QcFinding).filter(
                QcFinding.call_id == record.call_id,
                QcFinding.call_conclusion_version == 0).delete()
        for i, f in enumerate(report.findings, start=1):
            s.add(QcFinding(
                call_id=record.call_id, call_conclusion_version=0, seq=i,
                rule_id=f.rule_id, severity=f.severity,
                is_candidate=f.is_candidate,
                candidate_group_id=f.candidate_group_id,
                is_final_hit=f.is_final_hit,
                precondition_met=f.precondition_met,
                candidate_reason=f.candidate_reason,
                matched_turn_id=str(f.matched_turn_id) if f.matched_turn_id is not None else None,
                evidence_quote=f.evidence_quote,
                hit_time=f.hit_time,
                judge_channel=f.judge_channel,
                confidence=f.confidence,
                exemption_applied=f.exemption_applied,
                exemption_basis=f.exemption_basis,
                reported_value=f.reported_value,
                system_value=f.system_value,
                value_match=f.value_match,
                source="initial",
            ))


def _record_from_payload(payload: Dict[str, Any]) -> CallRecord:
    """图状态中的通话载荷 → 内核 CallRecord（pydantic 强校验，不猜值）。"""
    return CallRecord.model_validate(payload)


# ==================== node2：混合判定（含 task_type 校验 / 等待终审挂起） ====================

def node2_inspect(state: Dict) -> Dict:
    """节点② 混合判定：调判定内核六阶段 Pipeline（§4），结果落库。

    task_type 空值分支（§5.4 重入，修 P0-5）：
      1. 先以空 task_type 跑一遍内核 → 产出「等待终审」初检报告（must_review=true、
         不做通过类规则路由/VR 判定、风险 n/a 不出确定性结论）并落库；
      2. interrupt() 挂起等待上游工单终审回填；
      3. 回填恢复后 node2 重跑：携带 task_type 全量判定，覆盖 v0 快照，图继续正常流转。
    """
    payload: Dict[str, Any] = dict(state["call_payload"])
    call_id = payload.get("call_id")
    judger = build_judger(_cfg())

    if payload.get("task_type") is None:
        # —— 等待终审：先产出 pending 初检报告（幂等：v0 已有 pending 结论则跳过重复判定）——
        with session_scope() as s:
            concl = s.get(QcCallConclusion, (call_id, 0))
            already_pending = concl is not None and concl.task_type_pending
        if not already_pending:
            pending_record = _record_from_payload(payload)
            pending_report = _run_kernel(pending_record, judger)
            persist_inspection(pending_record, pending_report, replace_version0=True)
        # —— 挂起等待回填（重入触发：队列消息/回调 → hitl.backfill_task_type）——
        backfilled: str | None = interrupt_for_task_type(call_id)
        if backfilled is None:
            # 恢复未携带回填值（异常路径）：维持挂起语义，下一轮重跑
            return {"stage": "awaiting_task_type", "task_type": None}
        payload["task_type"] = backfilled

    # —— 正常判定（task_type 非空=工单终审完成，仅非空才触发 VR 判定，§5.4 时效判据）——
    record = _record_from_payload(payload)
    report = _run_kernel(record, judger)
    persist_inspection(record, report, replace_version0=True)

    # 抽检标记：仅对合格通话 50% 确定性抽检（不改 must_review 语义）
    sampled = apply_sampling(call_id, qualified=(report.call_risk_level == "qualified"))
    if sampled:
        with session_scope() as s:
            call = s.get(QcCall, call_id)
            if call is not None:
                call.sampled_review = True

    return {
        "call_id": call_id,
        "task_type": payload.get("task_type"),
        "report": report.model_dump(),
        "must_review": report.must_review,
        "sampled_review": sampled,
        "stage": "inspected",
        "error": "",
    }


def _run_kernel(record: CallRecord, judger) -> InspectionReport:
    """调用判定内核 run_inspection（六阶段 Pipeline 唯一入口，不做二次封装逻辑）。"""
    from src.aggregator import run_inspection  # 延迟导入避免环
    return run_inspection(record, _cfg(), judger)


def interrupt_for_task_type(call_id: str) -> str | None:
    """§5.4 等待终审挂起：interrupt() 返回回填的 task_type（'pass'/'reject'）。"""
    from langgraph.types import interrupt  # 延迟导入，节点函数体内保持无 LLM
    return interrupt({"type": "task_type_backfill", "call_id": call_id,
                     "hint": "上游工单终审完成后回填 task_type: pass|reject"})


# ==================== route3：录音复核路由 ====================

def route3(state: Dict) -> str:
    """节点③ 路由：must_review / 抽检命中 / 数据异常 → node4；免复核直通 → END（汇聚）。"""
    if state.get("must_review") or state.get("sampled_review") or state.get("error"):
        return "node4"
    # 免复核直通：合格且未入抽检 → 通话态置 passed，等待 15:00 报告生成
    with session_scope() as s:
        call = s.get(QcCall, state["call_id"])
        if call is not None:
            call.state = "passed"
    return END_NAME


END_NAME = "__end__"


# ==================== node4：录音级复核（interrupt 挂起 + review_id 幂等回填） ====================

def _review_payload(call_id: str) -> Dict:
    """组装复核工作台所需的只读上下文（读已落库结果，不重跑判定）。"""
    with session_scope() as s:
        call = s.get(QcCall, call_id)
        concl = db.get_current_conclusion(s, call_id)
        findings = s.query(QcFinding).filter(
            QcFinding.call_id == call_id,
            QcFinding.call_conclusion_version == 0).order_by(QcFinding.seq).all()
        return {
            "call_id": call_id,
            "task_type": call.task_type if call else None,
            "call_risk_level": concl.call_risk_level if concl else None,
            "must_review": call.must_review if call else True,
            "task_type_pending": concl.task_type_pending if concl else False,
            "invalid_sample": call.invalid_sample if call else False,
            "findings": [{
                "seq": f.seq, "rule_id": f.rule_id, "severity": f.severity,
                "is_candidate": f.is_candidate, "is_final_hit": f.is_final_hit,
                "candidate_group_id": f.candidate_group_id,
                "precondition_met": f.precondition_met,
                "candidate_reason": f.candidate_reason,
                "evidence_quote": f.evidence_quote,
                "matched_turn_id": f.matched_turn_id,
                "exemption_applied": f.exemption_applied,
                "exemption_basis": f.exemption_basis,
                "reported_value": f.reported_value,
                "system_value": f.system_value,
                "value_match": f.value_match,
                "confidence": f.confidence,
            } for f in findings],
        }


def node4_audio_review(state: Dict) -> Dict:
    """节点④ 录音级复核（HITL 挂起，§5.2）。

    函数体内无 LLM 调用（幂等，修 P1-2）：interrupt() 挂起等待审核人回填；
    回填结构化复核结论后据以更新 v0 qc_finding（is_final_hit/定级/免责抑制）。

    回填 submission 结构（工作台表单）：
      { review_id, reviewer, decision: confirm|release,
        candidate_adopt_seq: int|null,      # 候选择一：采纳为最终命中的候选 seq
        misreport_release: [seq],           # 误报放行条目 seq 列表
        exemption_add: [{seq, basis}],      # 补充免责
        grading: high|medium|qualified|null,# 人工定级（覆盖口径，缺省按命中条重算）
        comment }
    """
    call_id = state["call_id"]
    submission: Dict = _interrupt_for_review(_review_payload(call_id))
    applied = apply_audio_review(call_id, submission)
    return {"audio_reviewed": True, "stage": "reviewed" if applied else "reviewed",
            "review_applied": applied}


def _interrupt_for_review(payload: Dict) -> Dict:
    """interrupt 挂起：恢复值即审核人提交的结构化复核结论。"""
    from langgraph.types import interrupt
    return interrupt(payload)


def apply_audio_review(call_id: str, submission: Dict) -> bool:
    """回填落库（幂等，修 P1-2）：qc_review 幂等写入 + 更新 v0 qc_finding + 结论重算。

    返回 False = 重复提交（review_id 已存在），跳过全部更新（幂等不重复触发）。
    """
    review_id = submission["review_id"]
    with session_scope() as s:
        # 幂等键：同一 review_id 已存在 → 重复提交，直接返回不重复更新
        if not db.upsert_review(s, review_id,
                               node="4", call_id=call_id,
                               call_conclusion_version=0,
                               reviewer=submission.get("reviewer", ""),
                               decision=submission.get("decision", "confirm"),
                               issue_marks=db.dump_report(submission.get("issue_marks") or []),
                               grading=submission.get("grading"),
                               comment=submission.get("comment") or ""):
            return False

        findings = s.query(QcFinding).filter(
            QcFinding.call_id == call_id,
            QcFinding.call_conclusion_version == 0).all()

        # 1) 误报放行：置 is_final_hit=false（保留条目供追溯，来源=复核回填）
        release = set(submission.get("misreport_release") or [])
        for f in findings:
            if f.seq in release:
                f.is_final_hit = False
                f.source = "review_backfill"
                f.candidate_reason = (f.candidate_reason or "") + "；人工复核：误报放行"

        # 2) 候选择一：组内采纳一条为最终命中，其余置候选不采纳
        adopt_seq = submission.get("candidate_adopt_seq")
        if adopt_seq is not None:
            for f in findings:
                if f.candidate_group_id:
                    if f.seq == adopt_seq:
                        f.is_candidate = False
                        f.is_final_hit = True
                        f.source = "review_backfill"
                    else:
                        f.is_candidate = True
                        f.is_final_hit = False
                        f.candidate_reason = (f.candidate_reason or "") + "；人工择一未采纳"

        # 3) 补充免责：免责抑制（保留条目不计级）
        for item in (submission.get("exemption_add") or []):
            for f in findings:
                if f.seq == item.get("seq"):
                    f.exemption_applied = True
                    f.exemption_basis = str(item.get("basis", ""))
                    f.source = "review_backfill"

        # 4) 结论重算（口径同 aggregator.aggregate：仅最终命中且未免责抑制条计级）
        effective = [f for f in findings if f.is_final_hit and not f.exemption_applied]
        grading = submission.get("grading")
        if grading:
            risk = grading
        elif any(f.severity == "严重" for f in effective):
            risk = "high"
        elif effective:
            risk = "medium"
        else:
            risk = "qualified"

        concl = s.get(QcCallConclusion, (call_id, 0))
        if concl is not None:
            concl.call_risk_level = risk
        call = s.get(QcCall, call_id)
        if call is not None:
            call.call_risk_level = risk
            call.state = "reviewed"   # 复核完成，等待 15:00 报告生成
        return True

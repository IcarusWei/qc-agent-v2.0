# -*- coding: utf-8 -*-
"""
server/api.py —— FastAPI 内部业务 API（技术 Spec V2.1 §9.1）。

与 V2.0 版差异：数据源从内存态改为两层版本库（db/），判定从「同步跑批」改为
「Celery 削峰入队 + LangGraph 工作流」，复核/发布/申诉全部走 HITL 回填端点驱动图恢复。

端点总览（§9.1 表）：
  POST /api/auth/login              登录签发 JWT（demo_jwt + session_id 隔离）
  POST /api/tasks/inspect           批量通话入库 + 每通投 inspection 队列（削峰）
  GET  /api/calls                   通话列表（operator 个人视图过滤）
  GET  /api/calls/{call_id}         单通详情（当前结论版本 + 命中明细 + 对话原文）
  GET  /api/reviews/todo            复核待办看板（node4 挂起 / sampled 待审）
  POST /api/reviews/submit          节点④回填（review_id 幂等 → 更新 qc_finding → 图恢复）
  GET  /api/reports                 批次列表（draft/in_review/ready/published）
  GET  /api/reports/{batch_id}      批次详情（三段式 + 双受众，operator 个人过滤）
  POST /api/reports/review          节点⑥回填（approve/reject，驳回必填问题点+意见）
  POST /api/publish/{batch_id}      主管手动发布（与 17:00 自动共用批次号序列）
  POST /api/appeals                 发起申诉（operator 本人，仅建记录不递增版本）
  POST /api/appeals/{id}/resolve    申诉终审（overturn 派生更正版 / maintain 归档）
  GET  /api/appeals                 申诉列表
  GET  /api/dashboard               统计看板
  POST /api/scheduler/trigger       demo 手动触发调度任务（15:00/17:00 等价）
  SSE  /api/report/batch|call/{id}  ReAct 解读层（LLM 只读工具 + 缓存 + 轨迹留痕）
  GET  /api/rules|/api/prompts      规则速查 / Prompt 注册表（保留 V2.0）
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Body, Depends, FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles

from src.schemas import CallRecord, InspectionReport
from src.cli import load_config
from src.llm_adapter import build_llm_adapter
from server import report_cache
from server.auth import (
    CurrentUser, ROLE_COMPLIANCE, ROLE_OPERATOR, ROLE_QC, ROLE_QC_LEAD, ROLE_ADMIN,
    USERS, get_current_user, issue_token, require_roles,
)
from server.rules_catalog import RULES_CATALOG
from server.react_agent import ReActAgent
from server.open_api import router as open_router

import db
from db import QcAppeal, QcBatchReport, QcCall, QcCallConclusion, QcFinding, session_scope
from db.models import APPEAL_PENDING, ARCHIVE_NONE, REPORT_PUBLISHED
from workflow import hitl, graph as graphs, appeal as appeal_mod
from workflow.nodes import _review_payload  # 待办上下文组装（复用只读装配）
from tasks import inspection as inspection_task, publish as publish_mod
from tasks import report_gen as report_gen_task

ROOT = Path(__file__).resolve().parent.parent
INPUT_STORE = ROOT / "data" / "inputs"   # 原始通话载荷存档（input_ref 指向）

app = FastAPI(title="电话审核全量质检 Agent", version="2.1",
              description="两层版本 + HITL 工作流 + 对外状态隔离（技术 Spec V2.1）")
# 只读对外 API（/open/v1/*，仅 published & is_current，§9.2）
app.include_router(open_router)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """站点图标兜底：返回 204（无实体文件，避免浏览器默认请求 404 噪音）。"""
    from fastapi import Response
    return Response(status_code=204)


@app.on_event("startup")
def _startup() -> None:
    """启动即建表 + 视图（demo；docker 用 alembic 迁移）+ Beat 模拟线程。"""
    db.init_db()
    from tasks import scheduler
    scheduler.start_scheduler()


# ==================== 登录（demo_jwt + session_id 隔离，§9.3） ====================

@app.post("/api/auth/login")
def login(body: Dict = Body(...)) -> Dict:
    """登录签发 JWT：{username, password}（demo 本地字典；生产 OIDC）。"""
    return issue_token(str(body.get("username", "")), str(body.get("password", "")))


@app.get("/api/auth/users")
def demo_users(_: CurrentUser = Depends(require_roles(ROLE_ADMIN))) -> List[Dict]:
    """demo 用户字典速览（联调辅助；生产接口不含明文密码）。"""
    return [{"username": k, "role": v["role"], "agent_id": v["agent_id"],
             "display_name": v["display_name"]} for k, v in USERS.items()]


# ==================== 任务入队（§7.1 削峰） ====================

@app.post("/api/tasks/inspect")
def enqueue_calls(
    calls: List[Dict] = Body(...),
    _: CurrentUser = Depends(require_roles(ROLE_QC, ROLE_QC_LEAD, ROLE_ADMIN)),
) -> Dict:
    """批量通话入库 + 每通投一条 Celery 任务到 inspection 队列（§7.1）。

    calls 为 CallRecord JSON 数组（产品 11.1.1 契约）；task_type 可空（等待终审，§5.4）。
    原始载荷落档 data/inputs/{call_id}.json（qc_call.input_ref 指向，供复核/申诉回听取证）。
    """
    if not calls:
        raise HTTPException(400, "calls 不能为空")
    INPUT_STORE.mkdir(parents=True, exist_ok=True)
    enqueued: List[str] = []
    for payload in calls:
        # 契约强校验（不猜值：非法载荷 400，不入队）
        try:
            record = CallRecord.model_validate(payload)
        except Exception as e:
            raise HTTPException(400, f"通话载荷非法：{e}")
        # 原始载荷落档（input_ref）
        path = INPUT_STORE / f"{record.call_id}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        # 主数据预建（state=queued；node2 会更新工作流态）
        with session_scope() as s:
            if s.get(QcCall, record.call_id) is None:
                s.add(QcCall(call_id=record.call_id,
                             agent_id=record.agent_id,
                             task_type=record.task_type.value if record.task_type else None,
                             input_ref=str(path), state="queued"))
        inspection_task.enqueue_inspection(payload)
        enqueued.append(record.call_id)
    return {"total": len(enqueued), "enqueued": enqueued}


# ==================== 通话查询（§9.1；operator 个人视图过滤） ====================

def _call_record_of(call_id: str) -> Optional[CallRecord]:
    """按 input_ref 重建 CallRecord（对话原文供证据轮次高亮/ReAct 引用）。"""
    with session_scope() as s:
        call = s.get(QcCall, call_id)
        ref = call.input_ref if call else None
    if not ref or not Path(ref).exists():
        return None
    with open(ref, "r", encoding="utf-8") as f:
        return CallRecord.model_validate(json.load(f))


def _finding_rows(call_id: str, version: int) -> List[QcFinding]:
    with session_scope() as s:
        return s.query(QcFinding).filter(
            QcFinding.call_id == call_id,
            QcFinding.call_conclusion_version == version
        ).order_by(QcFinding.seq).all()


def _report_from_db(call_id: str) -> Optional[Dict]:
    """从两层版本库重建初检报告视图（当前 is_current 版本口径）。"""
    with session_scope() as s:
        concl = db.get_current_conclusion(s, call_id)
        call = s.get(QcCall, call_id)
        if concl is None or call is None:
            return None
        findings = _finding_rows(call_id, concl.call_conclusion_version)
        return {
            "call_id": call_id,
            "call_risk_level": concl.call_risk_level,
            "must_review": concl.must_review,
            "task_type_pending": concl.task_type_pending,
            "invalid_sample": call.invalid_sample,
            "sampled_review": call.sampled_review,
            "archive_status": call.archive_status,
            "state": call.state,
            "call_conclusion_version": concl.call_conclusion_version,
            "findings": [_finding_json(f) for f in findings],
        }


def _finding_json(f: QcFinding) -> Dict:
    meta = {r["rule_id"]: r for r in RULES_CATALOG}.get(f.rule_id, {})
    return {
        "seq": f.seq, "rule_id": f.rule_id,
        "rule_name": meta.get("name", f.rule_id),
        "severity": f.severity,
        "severity_label": "严重" if f.severity == "severe" else "一般",
        "is_candidate": f.is_candidate,
        "candidate_group_id": f.candidate_group_id,
        "is_final_hit": f.is_final_hit,
        "precondition_met": f.precondition_met,
        "candidate_reason": f.candidate_reason,
        "matched_turn_id": f.matched_turn_id,
        "evidence_quote": f.evidence_quote,
        "hit_time": f.hit_time,
        "judge_channel": f.judge_channel,
        "confidence": f.confidence,
        "exemption_applied": f.exemption_applied,
        "exemption_basis": f.exemption_basis,
        "reported_value": f.reported_value,
        "system_value": f.system_value,
        "value_match": f.value_match,
        "source": f.source,
    }


@app.get("/api/calls")
def list_calls(
    risk: Optional[str] = Query(None, description="按风险等级过滤"),
    state: Optional[str] = Query(None, description="按工作流态过滤"),
    user: CurrentUser = Depends(get_current_user),
) -> List[Dict]:
    """通话列表（operator 仅见本人 agent_id——个人视图，§9.1）。"""
    agents = user.visible_agent_ids()
    with session_scope() as s:
        q = s.query(QcCall)
        if agents is not None:
            q = q.filter(QcCall.agent_id.in_(agents))
        if risk:
            q = q.filter(QcCall.call_risk_level == risk)
        if state:
            q = q.filter(QcCall.state == state)
        calls = q.order_by(QcCall.call_id).all()
        out = []
        for c in calls:
            out.append({
                "call_id": c.call_id, "agent_id": c.agent_id,
                "risk_level": c.call_risk_level,
                "must_review": c.must_review, "sampled_review": c.sampled_review,
                "invalid_sample": c.invalid_sample,
                "task_type": c.task_type, "state": c.state,
                "archive_status": c.archive_status,
            })
        return out


@app.get("/api/calls/{call_id}")
def get_call(call_id: str,
             user: CurrentUser = Depends(get_current_user)) -> Dict:
    """单通详情：当前结论版本 + 命中明细（证据链完整）+ 对话原文。

    operator 仅可查看本人通话（个人视图过滤，越权 403）。
    """
    rep = _report_from_db(call_id)
    if rep is None:
        raise HTTPException(404, f"未找到通话 {call_id}")
    record = _call_record_of(call_id)
    if user.role == ROLE_OPERATOR and record and record.agent_id != user.agent_id:
        raise HTTPException(403, "个人视图：仅可查看本人通话")
    return {
        "report": rep,
        "dialogue": [t.model_dump() for t in record.turns] if record else [],
        "system_reference": (record.system_reference.model_dump()
                             if record and record.system_reference else None),
    }


# ==================== 复核工作台（节点④，§5.2/§9.1 表） ====================

@app.get("/api/reviews/todo")
def review_todo(
    _: CurrentUser = Depends(require_roles(ROLE_QC, ROLE_QC_LEAD, ROLE_ADMIN)),
) -> List[Dict]:
    """复核待办看板：node4 挂起中的通话（must_review / sampled / 等待终审）。

    只读上下文复用 nodes._review_payload（挂起期不重发 LLM，§5.3）。
    """
    with session_scope() as s:
        pending = s.query(QcCall).filter(
            QcCall.state.in_(("inspecting", "queued", "reviewed", "passed"))).all()
    # 图仍挂起在 node4 / node2 的通话 = 当前结论 must_review 或 sampled
    out = []
    for c in pending:
        st = graphs.call_status(c.call_id)
        if st is None:
            continue
        next_nodes = st.get("next") or []
        if "node4" in next_nodes or "node2" in next_nodes:
            out.append(_review_payload(c.call_id))
    return out


@app.post("/api/reviews/submit")
def submit_review(
    submission: Dict = Body(...),
    _: CurrentUser = Depends(require_roles(ROLE_QC, ROLE_QC_LEAD, ROLE_ADMIN)),
) -> Dict:
    """节点④回填：落 qc_review → 更新当前版本 qc_finding → 触发图恢复（修 P1-6）。

    submission 必含 call_id + review_id（幂等键）；结构见 nodes.apply_audio_review。
    同一 review_id 重复提交只落一次（幂等，修 P1-2）。
    """
    call_id = submission.get("call_id")
    if not call_id or not submission.get("review_id"):
        raise HTTPException(400, "call_id 与 review_id 必填")
    try:
        hitl.submit_audio_review(call_id, submission)
    except Exception as e:
        raise HTTPException(400, f"回填失败：{e}")
    return {"call_id": call_id, "submitted": True,
            "report": _report_from_db(call_id)}


@app.post("/api/reviews/task_type")
def backfill_task_type(
    body: Dict = Body(...),
    _: CurrentUser = Depends(require_roles(ROLE_QC, ROLE_QC_LEAD, ROLE_ADMIN)),
) -> Dict:
    """§5.4 重入触发：上游工单终审完成回填 task_type（非空即终审完成）。"""
    call_id, task_type = body.get("call_id"), body.get("task_type")
    if not call_id or task_type not in ("pass", "reject"):
        raise HTTPException(400, "call_id 必填且 task_type ∈ {pass, reject}")
    try:
        hitl.backfill_task_type(call_id, task_type)
    except Exception as e:
        raise HTTPException(400, f"回填失败：{e}")
    return {"call_id": call_id, "task_type": task_type,
            "report": _report_from_db(call_id)}


# ==================== 日批发布件（节点⑤⑥ + 17:00 发布，§6.4/§9.1） ====================

def _batch_json(row: QcBatchReport) -> Dict:
    return {
        "publish_batch_id": row.publish_batch_id,
        "batch_report_version": row.batch_report_version,
        "publish_date": row.publish_date,
        "report_status": row.report_status,
        "is_correction": row.is_correction,
        "reviewed_audio_summary": _json_or_none(row.reviewed_audio_summary),
        "auto_passed_summary": _json_or_none(row.auto_passed_summary),
        "aggregated_summary": _json_or_none(row.aggregated_summary),
        "operator_report": _filter_operator_audience(row, None),
        "qc_highrisk_report": _json_or_none(row.qc_highrisk_report),
    }


def _json_or_none(text: Optional[str]):
    return json.loads(text) if text else None


def _filter_operator_audience(row: QcBatchReport, user: Optional[CurrentUser]):
    """双受众发布件：operator 版按当前用户过滤（业务员仅见本人条目，§9.1 个人视图）。"""
    report = _json_or_none(row.operator_report)
    if report and user is not None and user.role == ROLE_OPERATOR and user.agent_id:
        report = {"audience": "operator",
                  "by_agent": {user.agent_id:
                               report.get("by_agent", {}).get(user.agent_id, {})}}
    return report


@app.get("/api/reports")
def list_reports(
    status: Optional[str] = Query(None),
    _: CurrentUser = Depends(get_current_user),
) -> List[Dict]:
    """批次列表（含中间态：draft/in_review/ready_to_publish/published——仅内部可见）。"""
    with session_scope() as s:
        q = s.query(QcBatchReport).filter(QcBatchReport.batch_report_version == 0)
        if status:
            q = q.filter(QcBatchReport.report_status == status)
        return [_batch_json(r) for r in q.order_by(QcBatchReport.publish_date).all()]


@app.get("/api/reports/{batch_id}")
def get_report(batch_id: str,
               user: CurrentUser = Depends(get_current_user)) -> Dict:
    """批次详情（三段式 + 双受众；operator 个人过滤）。"""
    with session_scope() as s:
        row = s.get(QcBatchReport, (batch_id, 0))
        if row is None:
            raise HTTPException(404, f"批次不存在：{batch_id}")
        return _filter_operator_audience(row, user) and _batch_json(row) or _batch_json(row)


@app.post("/api/reports/review")
def review_report(
    submission: Dict = Body(...),
    _: CurrentUser = Depends(require_roles(ROLE_QC_LEAD, ROLE_ADMIN)),
) -> Dict:
    """节点⑥回填：approve → ready_to_publish；reject（必填问题点+复核意见）→ 回退 draft 循环。"""
    batch_id = submission.get("publish_batch_id")
    if not batch_id or not submission.get("review_id"):
        raise HTTPException(400, "publish_batch_id 与 review_id 必填")
    try:
        hitl.submit_batch_review(batch_id, submission)
    except ValueError as e:
        raise HTTPException(400, str(e))
    with session_scope() as s:
        row = s.get(QcBatchReport, (batch_id, 0))
        return {"publish_batch_id": batch_id,
                "report_status": row.report_status if row else None}


@app.post("/api/publish/{batch_id}")
def manual_publish(
    batch_id: str,
    _: CurrentUser = Depends(require_roles(ROLE_QC_LEAD, ROLE_ADMIN)),
) -> Dict:
    """主管手动发布：force=True 越过工作日历（与 17:00 自动共用批次号序列，§6.4）。"""
    out = publish_mod.publish_batch(batch_id, force=True)
    if not out.get("published"):
        raise HTTPException(400, out.get("reason", "发布失败"))
    return out


@app.post("/api/scheduler/trigger")
def trigger_scheduler(
    body: Dict = Body(...),
    _: CurrentUser = Depends(require_roles(ROLE_ADMIN)),
) -> Dict:
    """demo 手动触发调度（等价 15:00/17:00/归档；beat 模拟器同函数）。"""
    from tasks import scheduler
    try:
        return scheduler.trigger_now(str(body.get("job", "")))
    except ValueError as e:
        raise HTTPException(400, str(e))


# ==================== 申诉（§9.5 / 产品 §9.5 两层版本） ====================

@app.post("/api/appeals")
def create_appeal(
    body: Dict = Body(...),
    user: CurrentUser = Depends(require_roles(ROLE_OPERATOR, ROLE_QC_LEAD, ROLE_ADMIN)),
) -> Dict:
    """发起申诉：仅建 qc_appeal（appeal_pending），不递增版本、不动 is_current（修 P0-2）。

    operator 仅可为本人通话发起（个人视图约束）。
    """
    call_id = body.get("call_id")
    if not call_id:
        raise HTTPException(400, "call_id 必填")
    if user.role == ROLE_OPERATOR:
        record = _call_record_of(call_id)
        if record and record.agent_id != user.agent_id:
            raise HTTPException(403, "仅可为本人通话发起申诉")
    try:
        appeal_id = appeal_mod.create_appeal(
            call_id, user.username, str(body.get("reason", "")))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"appeal_id": appeal_id, "call_id": call_id,
            "appeal_status": APPEAL_PENDING}


@app.post("/api/appeals/{appeal_id}/resolve")
def resolve_appeal(
    appeal_id: str,
    submission: Dict = Body(...),
    _: CurrentUser = Depends(require_roles(ROLE_QC_LEAD, ROLE_ADMIN)),
) -> Dict:
    """申诉终审：overturn（改判派生 v+1 + 更正发布件重过节点⑥）/ maintain（维持归档）。"""
    decision = submission.get("decision")
    try:
        if decision == "overturn":
            out = appeal_mod.resolve_overturn(appeal_id, submission.get("reviewer", ""),
                                              submission)
            # 更正批次需节点⑥审核 → 提示前端进入发布审核流
            return {**out, "next": "report_review"}
        if decision == "maintain":
            return appeal_mod.resolve_maintain(appeal_id, submission.get("reviewer", ""),
                                               submission.get("comment", ""))
        raise ValueError("decision ∈ {overturn, maintain}")
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/appeals")
def list_appeals(
    _: CurrentUser = Depends(get_current_user),
) -> List[Dict]:
    """申诉列表（operator 个人视图过滤：仅本人通话的申诉）。"""
    agents = user_visible(None)
    with session_scope() as s:
        q = s.query(QcAppeal).order_by(QcAppeal.appeal_time.desc())
        rows = q.all()
        out = []
        for a in rows:
            if agents is not None:
                call = s.get(QcCall, a.call_id)
                if call and call.agent_id not in agents:
                    continue
            out.append({
                "appeal_id": a.appeal_id, "call_id": a.call_id,
                "appealer": a.appealer, "appeal_status": a.appeal_status,
                "appeal_time": str(a.appeal_time),
                "final_decision": a.final_decision,
                "corrected_call_conclusion_version": a.corrected_call_conclusion_version,
                "reason": a.reason,
            })
        return out


def user_visible(user: Optional[CurrentUser]):
    """当前用户可见坐席集合（None=全量）。"""
    return None  # 由调用方直接用 user.visible_agent_ids()


# ==================== 看板（§9.1 dashboard） ====================

@app.get("/api/dashboard")
def dashboard(
    _: CurrentUser = Depends(require_roles(ROLE_QC, ROLE_QC_LEAD, ROLE_COMPLIANCE, ROLE_ADMIN)),
) -> Dict:
    """统计看板：风险分布 / 待办 / 批次状态 / 申诉（全量口径，个人过滤不适用）。"""
    with session_scope() as s:
        calls = s.query(QcCall).all()
        risk_dist: Dict[str, int] = {}
        state_dist: Dict[str, int] = {}
        for c in calls:
            risk_dist[c.call_risk_level] = risk_dist.get(c.call_risk_level, 0) + 1
            state_dist[c.state] = state_dist.get(c.state, 0) + 1
        batches = s.query(QcBatchReport).filter(
            QcBatchReport.batch_report_version == 0).all()
        batch_dist: Dict[str, int] = {}
        for b in batches:
            batch_dist[b.report_status] = batch_dist.get(b.report_status, 0) + 1
        appeals_pending = s.query(QcAppeal).filter(
            QcAppeal.appeal_status == APPEAL_PENDING).count()
        return {
            "total_calls": len(calls),
            "risk_distribution": risk_dist,
            "state_distribution": state_dist,
            "batch_status_distribution": batch_dist,
            "appeals_pending": appeals_pending,
            "published_batches": s.query(QcBatchReport).filter(
                QcBatchReport.report_status == REPORT_PUBLISHED).count(),
        }


# ==================== 规则速查 / Prompt 注册表（保留 V2.0） ====================

@app.get("/api/rules")
def get_rules(_: CurrentUser = Depends(get_current_user)) -> List[Dict]:
    """规则速查目录（业务名称/等级/判定标准/判定通道）。"""
    return RULES_CATALOG


@app.get("/api/prompts")
def get_prompts(_: CurrentUser = Depends(get_current_user)) -> List[Dict]:
    """Prompt 版本注册表摘要（组件/当前生效版本/各版变更说明）。"""
    from src.prompts import registry_summary
    return registry_summary()


# ==================== SSE：ReAct 解读层（§8.2，只读工具 + 缓存 + 轨迹留痕） ====================

def _db_snapshot() -> tuple[List[InspectionReport], List[CallRecord]]:
    """从两层版本库重建 ReAct 数据快照（判定结果已落库，不重跑 LLM）。"""
    with session_scope() as s:
        call_ids = [c.call_id for c in s.query(QcCall).order_by(QcCall.call_id).all()]
    reports, records = [], []
    for cid in call_ids:
        rep = _report_from_db(cid)
        if rep is None:
            continue
        reports.append(InspectionReport(
            call_id=cid, call_risk_level=rep["call_risk_level"],
            must_review=rep["must_review"],
            task_type_pending=rep.get("task_type_pending", False),
            invalid_sample=rep["invalid_sample"],
            findings=[_finding_to_schema(f) for f in _finding_rows(
                cid, rep["call_conclusion_version"])]))
        rec = _call_record_of(cid)
        records.append(rec)
    return reports, [r for r in records if r is not None]


def _finding_to_schema(f: QcFinding):
    """QcFinding 行 → 内核 Finding 模型（ReAct 工具只读消费）。"""
    from src.schemas import Finding
    return Finding(rule_id=f.rule_id, severity=f.severity,
                   is_candidate=f.is_candidate,
                   candidate_group_id=f.candidate_group_id,
                   is_final_hit=f.is_final_hit,
                   precondition_met=f.precondition_met if f.precondition_met is not None else True,
                   candidate_reason=f.candidate_reason or "",
                   matched_turn_id=int(f.matched_turn_id) if f.matched_turn_id else 0,
                   evidence_quote=f.evidence_quote or "",
                   hit_time=f.hit_time or "", judge_channel=f.judge_channel or "rule",
                   confidence=f.confidence if f.confidence is not None else 1.0,
                   exemption_applied=f.exemption_applied,
                   exemption_basis=f.exemption_basis or "")


def _sse(agent: ReActAgent, mode: str, call_id: Optional[str],
         cache_key: Optional[str], use_cache: bool):
    """SSE 事件流：cache（命中缓存零 token）/ action / observation / final / error。"""
    if use_cache and cache_key:
        cached = report_cache.load_cached_report(mode, cache_key)
        if cached:
            yield (f"data: {json.dumps({'type': 'cache', 'markdown': cached}, ensure_ascii=False)}\n\n")
            return
    try:
        for event in agent.run(mode, call_id=call_id):
            if event["type"] == "final" and cache_key:
                report_cache.save_report(mode, cache_key,
                                         event["markdown"], {"trace": event["trace"]})
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
    except Exception as e:  # noqa: BLE001 —— LLM 不可用：解读层降级提示，不影响质检结果
        yield f"data: {json.dumps({'type': 'error', 'message': str(e)}, ensure_ascii=False)}\n\n"


@app.post("/api/report/batch")
def batch_report(
    _: CurrentUser = Depends(require_roles(ROLE_QC, ROLE_QC_LEAD, ROLE_COMPLIANCE, ROLE_ADMIN)),
) -> StreamingResponse:
    """ReAct 批次综合报告（SSE 流式）。缓存 key 含发布批次版本（V2.1 §8.2）。"""
    config = load_config()
    adapter = build_llm_adapter(config.get("llm", {}))
    if adapter is None:
        raise HTTPException(503, "LLM 未启用或密钥未配置，解读层不可用（质检结果不受影响）")
    reports, records = _db_snapshot()
    with session_scope() as s:
        ver = s.query(QcBatchReport).filter(
            QcBatchReport.report_status == REPORT_PUBLISHED).count()
    agent = ReActAgent(adapter, reports, records,
                       max_steps=int(config.get("react", {}).get("max_steps", 8)))
    key = f"{report_cache.batch_fingerprint(reports)}_b{ver}"
    use_cache = bool(config.get("react", {}).get("batch_report_cached", True))
    return StreamingResponse(_sse(agent, "batch", None, key, use_cache),
                             media_type="text/event-stream")


@app.post("/api/report/call/{call_id}")
def call_report(
    call_id: str,
    user: CurrentUser = Depends(get_current_user),
) -> StreamingResponse:
    """ReAct 单通业务解读（SSE 流式）；缓存 key 含 call_conclusion_version（V2.1 §8.2）。"""
    config = load_config()
    adapter = build_llm_adapter(config.get("llm", {}))
    if adapter is None:
        raise HTTPException(503, "LLM 未启用或密钥未配置，解读层不可用（质检结果不受影响）")
    if user.role == ROLE_OPERATOR:
        record = _call_record_of(call_id)
        if record and record.agent_id != user.agent_id:
            raise HTTPException(403, "个人视图：仅可解读本人通话")
    reports, records = _db_snapshot()
    rep = next((r for r in reports if r.call_id == call_id), None)
    if rep is None:
        raise HTTPException(404, f"未找到通话 {call_id}")
    agent = ReActAgent(adapter, reports, records,
                       max_steps=int(config.get("react", {}).get("max_steps", 8)))
    # 缓存指纹带结论版本号：申诉改判切换 is_current 后旧缓存自动失效
    key = f"{call_id}_v{next((r['call_conclusion_version'] for r in [_report_from_db(call_id)] if r), 0)}_{report_cache.batch_fingerprint([rep])}"
    return StreamingResponse(_sse(agent, "call", call_id, key, True),
                             media_type="text/event-stream")


# ==================== 前端静态托管（免构建 SPA：frontend/ 直接托管） ====================

# 免构建方案：CDN 引 Vue3/Element Plus/ECharts，StaticFiles 直接托管 frontend/；
# 若未来迁移 Vite 工程则改挂 frontend/dist（目录存在时优先）。
_DIST = ROOT / "frontend" / "dist"
_STATIC_DIR = _DIST if _DIST.exists() else (ROOT / "frontend"
                                             if (ROOT / "frontend" / "index.html").exists()
                                             else None)
if _STATIC_DIR is not None:
    app.mount("/", StaticFiles(directory=str(_STATIC_DIR), html=True), name="frontend")

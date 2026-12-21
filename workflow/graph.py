# -*- coding: utf-8 -*-
"""
workflow/graph.py —— LangGraph 图构建（技术 Spec V2.1 §5.1 图节点与边）。

两张图：
  1. 单通图 call_graph（thread_id=call-{call_id}）：
       node2 混合判定(含 task_type 校验/等待终审挂起)
         → route3（must_review/sampled_review → node4；免复核直通 → END 汇聚）
         → node4 录音级复核(interrupt) → END
  2. 日批图 batch_graph（thread_id=batch-{批次号}）：
       node5 报告生成(三段式装配 → draft)
         → node6 发布审核(interrupt；通过→ready_to_publish；驳回→回退 draft→node5 循环)
  Checkpointer 共用（SqliteSaver demo / PostgresSaver docker）。
"""
from __future__ import annotations

from typing import Any, Dict

from langgraph.graph import START, END, StateGraph
from langgraph.types import Command

from workflow.state import BatchState, CallState
from workflow.checkpoint import get_checkpointer
from workflow import nodes as call_nodes
from workflow import assembly as assembly_mod

# ==================== 单通图 ====================

_CALL_GRAPH = None


def build_call_graph():
    """构建/缓存单通图（node2 → route3 → node4）。"""
    global _CALL_GRAPH
    if _CALL_GRAPH is not None:
        return _CALL_GRAPH
    g = StateGraph(CallState)
    g.add_node("node2", call_nodes.node2_inspect)
    g.add_node("node4", call_nodes.node4_audio_review)
    g.add_edge(START, "node2")
    # 路由：node4 / 免复核直通 END（两分支汇聚后等待 15:00 批任务）
    g.add_conditional_edges("node2", call_nodes.route3,
                            {"node4": "node4", call_nodes.END_NAME: END})
    g.add_edge("node4", END)
    _CALL_GRAPH = g.compile(checkpointer=get_checkpointer())
    return _CALL_GRAPH


def start_call(payload: Dict[str, Any]) -> Dict[str, Any]:
    """单通入图：批量入库后每通投一条（Celery inspection 队列的最终消费者）。

    中途 interrupt（task_type 等待终审 / node4 复核挂起）不抛出，
    返回带 stage 的当前状态，游标已落 checkpoint、跨天可恢复。
    """
    graph = build_call_graph()
    config = {"configurable": {"thread_id": call_nodes.thread_id_for_call(payload["call_id"])}}
    return graph.invoke({"call_id": payload["call_id"], "call_payload": payload},
                        config=config)


def resume_call(call_id: str, resume_value: Any) -> Dict[str, Any]:
    """审核回填事件触发图恢复（Command(resume=...)，从断点续跑不重跑已完成节点）。"""
    graph = build_call_graph()
    config = {"configurable": {"thread_id": call_nodes.thread_id_for_call(call_id)}}
    return graph.invoke(Command(resume=resume_value), config=config)


def call_status(call_id: str) -> Dict[str, Any] | None:
    """读取单通图当前断点状态（挂起中/已完成，供待办看板查询）。"""
    graph = build_call_graph()
    config = {"configurable": {"thread_id": call_nodes.thread_id_for_call(call_id)}}
    snap = graph.get_state(config)
    if snap is None or not snap.values:
        return None
    return {"values": snap.values, "next": [str(n) for n in (snap.next or [])],
            "interrupted": snap.next == ("node2",) or "node2" in (snap.next or [])
            or "node4" in (snap.next or [])}


# ==================== 日批图（节点⑤⑥） ====================

_BATCH_GRAPH = None


def _node5_assemble(state: BatchState) -> Dict:
    """节点⑤ 报告生成：三段式确定性装配 → qc_batch_report(draft)。

    函数体内无 LLM 调用（装配确定性可复现）；驳回重入时重跑仅重装配（幂等覆盖 draft）。
    """
    publish_date = state["publish_date"]
    correction_call_id = state.get("correction_call_id")
    snapshot = assembly_mod.assemble_and_persist(publish_date, correction_call_id)
    return {"publish_batch_id": snapshot["draft_batch_id"],
            "assembly": {k: snapshot[k] for k in ("assembly", "operator_report",
                                                  "qc_highrisk_report")},
            "stage": "assembled", "round": state.get("round", 0) + 1}


def _node6_review(state: BatchState) -> Dict:
    """节点⑥ 报告级发布审核（HITL，§5.2）。

    draft 无条件进人工复核（不存在自动发布旁路）；interrupt 挂起可跨天/含非工作日。
    回填 submission：{review_id, reviewer, decision: approve|reject, issue_marks, comment}。
    驳回强制填写问题点标记+复核意见（校验在 server 提交入口完成），
    驳回 → 回退 draft 重装配（node5）→ node6 循环，直到人工确认。
    ready_to_publish 阶段的发布前拦截视同驳回（server 层拦截后走同一路径）。
    """
    from langgraph.types import interrupt
    from db import QcBatchReport, session_scope
    from db.models import REPORT_IN_REVIEW, REPORT_READY
    batch_id = state["publish_batch_id"]
    # 进审核态（in_review，供看板展示挂起中）
    with session_scope() as s:
        row = s.get(QcBatchReport, (batch_id, 0))
        if row is not None and row.report_status == "draft":
            row.report_status = REPORT_IN_REVIEW

    payload = {
        "type": "report_review", "publish_batch_id": batch_id,
        "publish_date": state["publish_date"],
        "correction_call_id": state.get("correction_call_id"),
        "assembly": state.get("assembly", {}),
    }
    submission: Dict = interrupt(payload)

    review_id = submission["review_id"]
    with session_scope() as s:
        # review_id 幂等落库（修 P1-2：重复提交只落一次）
        if not __import__("db").upsert_review(
                s, review_id, node="6", call_id=submission.get("correction_call_id") or "",
                publish_batch_id=batch_id, call_conclusion_version=0,
                reviewer=submission.get("reviewer", ""),
                decision=submission.get("decision", "approve"),
                issue_marks=__import__("db").dump_report(submission.get("issue_marks") or []),
                comment=submission.get("comment") or ""):
            decision = "duplicate"  # 幂等命中：不重复推进状态机
        else:
            decision = submission.get("decision", "approve")
        row = s.get(QcBatchReport, (batch_id, 0))
        if decision == "approve" and row is not None:
            row.report_status = REPORT_READY  # 通过 → 缓冲区 ready_to_publish
        # 驳回路径不在此改状态（条件边路由回 node5 重装配为 draft）
    return {"review_decision": decision if decision != "duplicate" else state.get("review_decision"),
            "stage": "ready_to_publish" if decision == "approve" else "rejected",
            "round": state.get("round", 0)}


def _route_after_node6(state: BatchState) -> str:
    """节点⑥ 出边：通过 → ready(END，等待 17:00 发布)；驳回 → node5 重装配。"""
    return "ready" if state.get("review_decision") == "approve" else "regenerate"


def build_batch_graph():
    """构建/缓存日批图（node5 → node6 循环）。"""
    global _BATCH_GRAPH
    if _BATCH_GRAPH is not None:
        return _BATCH_GRAPH
    g = StateGraph(BatchState)
    g.add_node("node5", _node5_assemble)
    g.add_node("node6", _node6_review)
    g.add_edge(START, "node5")
    g.add_edge("node5", "node6")
    g.add_conditional_edges("node6", _route_after_node6,
                            {"ready": END, "regenerate": "node5"})
    _BATCH_GRAPH = g.compile(checkpointer=get_checkpointer())
    return _BATCH_GRAPH


def thread_id_for_batch(batch_id: str) -> str:
    """日批图 thread_id 由批次号派生。"""
    return f"batch-{batch_id}"


def start_batch_review(publish_date: str,
                       correction_call_id: str | None = None) -> Dict[str, Any]:
    """启动日批审核流：装配 draft → 进 node6 interrupt 挂起（可跨天）。"""
    graph = build_batch_graph()
    draft_id = (f"DRAFT-{publish_date}-CORR" if correction_call_id
                else f"DRAFT-{publish_date}")
    config = {"configurable": {"thread_id": thread_id_for_batch(draft_id)}}
    return graph.invoke({"publish_date": publish_date,
                         "correction_call_id": correction_call_id,
                         "is_correction": correction_call_id is not None,
                         "round": 0}, config=config)


def resume_batch_review(batch_id: str, submission: Dict[str, Any]) -> Dict[str, Any]:
    """节点⑥ 回填恢复：approve → ready_to_publish；reject → 回退 draft 重装配循环。"""
    graph = build_batch_graph()
    config = {"configurable": {"thread_id": thread_id_for_batch(batch_id)}}
    return graph.invoke(Command(resume=submission), config=config)

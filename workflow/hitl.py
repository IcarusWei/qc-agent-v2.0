# -*- coding: utf-8 -*-
"""
workflow/hitl.py —— HITL 回填入口（技术 Spec V2.1 §5.2~§5.5）。

统一封装 server API / Celery 触发的三类图恢复：
  - backfill_task_type：task_type 等待终审重入（§5.4，重入触发=队列消息/回调）；
  - submit_audio_review：节点④ 复核回填（review_id 幂等 → 触发图恢复）；
  - submit_batch_review：节点⑥ 发布审核回填（approve/reject）。

幂等保证（修 P1-2）：回填落库以 review_id 为幂等键——同一 review_id 重复提交
只落一次，qc_finding 更新与图恢复各只触发一次。
"""
from __future__ import annotations

from typing import Any, Dict

from workflow import graph as graphs


def backfill_task_type(call_id: str, task_type: str) -> Dict[str, Any]:
    """§5.4 重入：上游工单终审完成回填 task_type，图从校验节点恢复正常判定。

    时效判据：task_type 非空即视为工单终审完成；重跑 node2 全量判定并覆盖 v0 快照
    （版本不递增——版本递增仅发生在申诉改判，修 P0-2）。
    """
    if task_type not in ("pass", "reject"):
        raise ValueError(f"task_type 非法：{task_type}（仅 pass/reject）")
    return graphs.resume_call(call_id, task_type)


def submit_audio_review(call_id: str, submission: Dict[str, Any]) -> Dict[str, Any]:
    """节点④ 复核回填：恢复单通图（回填在节点函数内幂等落库并更新 qc_finding）。

    submission 必含 review_id（幂等键）；其余结构见 nodes.apply_audio_review 文档。
    """
    if not submission.get("review_id"):
        raise ValueError("review_id 必填（幂等键，修 P1-2）")
    return graphs.resume_call(call_id, submission)


def submit_batch_review(batch_id: str, submission: Dict[str, Any]) -> Dict[str, Any]:
    """节点⑥ 发布审核回填：approve → ready_to_publish；reject → 回退 draft 循环。

    驳回强制填写问题点标记 + 复核意见（此处做结构校验，拒绝空驳回）。
    """
    if not submission.get("review_id"):
        raise ValueError("review_id 必填（幂等键，修 P1-2）")
    if submission.get("decision") == "reject":
        if not submission.get("issue_marks") or not submission.get("comment"):
            raise ValueError("驳回必须填写问题点标记 + 复核意见（技术 Spec §5.2）")
    return graphs.resume_batch_review(batch_id, submission)

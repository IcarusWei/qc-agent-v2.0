# -*- coding: utf-8 -*-
"""
workflow/state.py —— LangGraph 状态定义（技术 Spec V2.1 §5.1）。

两张图两套 State：
  - CallState：单通图（thread_id 由 call_id 派生，一通一实例）；
  - BatchState：日批发布审核图（节点⑥，thread_id 由批次号派生）。

State 只承载工作流游标与人工回填载荷；判定明细真值一律落 qc_finding /
qc_call_conclusion（挂起期不重发 LLM、恢复仅推进游标，§5.3）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, TypedDict


class CallState(TypedDict, total=False):
    """单通图状态：node2 混合判定 → route3 → node4 录音复核(interrupt) → 汇聚。"""
    call_id: str                     # 通话标识（thread_id 派生源）
    call_payload: Dict[str, Any]     # 原始通话记录（含 turns / system_reference / task_type）
    task_type: Optional[str]         # 工单终审结论（None=等待终审，§5.4 重入）
    report: Dict[str, Any]          # 初检报告快照（内核输出，含 findings 全量列表）
    must_review: bool                # 强制人工必审
    sampled_review: bool             # 50% 抽检命中（不改 must_review 语义）
    audio_reviewed: bool              # node4 回填完成标记
    stage: str                       # 工作流阶段游标（inspected/audio_pending/audio_reviewed/passed）
    error: str                       # 异常信息（不猜值，转人工）


class BatchState(TypedDict, total=False):
    """日批图状态：node5 报告生成(三段式装配 → draft) → node6 发布审核(interrupt)。"""
    publish_batch_id: str            # 批次号（常规 PUB-...-NN / 更正 PUB-...-CORR-NN）
    publish_date: str                # 归属日（YYYY-MM-DD）
    is_correction: bool              # 是否更正发布件（仅含被申诉改判的单通结论）
    correction_call_id: Optional[str]  # 更正发布件限定的单通（常规批为 None）
    assembly: Dict[str, Any]         # 三段式装配快照（reviewed/audio_passed/aggregated）
    review_decision: Optional[str]    # 节点⑥ 回填结论：approve / reject
    round: int                       # 驳回重入轮次（驳回→draft→node5→node6 循环计数）
    stage: str                       # batch 游标（assembled/in_review/ready_to_publish）

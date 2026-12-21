# -*- coding: utf-8 -*-
"""
models.py —— 持久化层表模型（技术 Spec V2.1 §6.1 两层版本拆分，对齐产品 §13.1）。

六张业务表 + LangGraph Checkpoint（由 SqliteSaver/PostgresSaver 自建，不在本文件）：
  - qc_call              通话主数据与工作流态（含 sampled_review 抽检标记 + archive_status 归档态）
  - qc_finding           命中明细，按 (call_id, call_conclusion_version, seq) 版本化（修 P0-3）
  - qc_call_conclusion   单通结论层：版本序列 + is_current（同一 call_id 仅一条 true，修 P0-1 不变式）
  - qc_batch_report      日批发布件层：批次版本序列 + report_status
  - qc_review            复核/申诉终审记录（node = ④/⑥/appeal），review_id 为幂等键
  - qc_appeal            申诉记录（发起仅建记录，不递增结论版本，修 P0-2）

demo profile 用 SQLite（JSON 列以 TEXT 存储）；docker profile 换 PostgreSQL，JSON 列建议升为
JSONB（由 alembic 迁移处理，demo 直接 create_all）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text,
    UniqueConstraint,
)
from sqlalchemy.orm import declarative_base

Base = declarative_base()

# ==================== 枚举常量（避免引入 DB 级枚举类型，跨 SQLite/PG 可移植） ====================

# qc_call.archive_status 四态（技术 Spec V2.1 §6.1 注）：
# none 未归档 / archived_no_appeal 到期无人申诉自动归档 /
# archived_appeal_window_closed 申诉时限届满未发起归档 / archived_appeal_maintained 终审维持原判归档
ARCHIVE_NONE = "none"
ARCHIVE_NO_APPEAL = "archived_no_appeal"
ARCHIVE_WINDOW_CLOSED = "archived_appeal_window_closed"
ARCHIVE_MAINTAINED = "archived_appeal_maintained"

# qc_batch_report.report_status 状态机：draft → in_review → ready_to_publish → published
REPORT_DRAFT = "draft"
REPORT_IN_REVIEW = "in_review"
REPORT_READY = "ready_to_publish"
REPORT_PUBLISHED = "published"

# qc_review.node 三类复核节点（node 增补 appeal 枚举，修 P1-7）
REVIEW_NODE_AUDIO = "4"       # 节点④ 录音级复核
REVIEW_NODE_REPORT = "6"      # 节点⑥ 报告级发布审核
REVIEW_NODE_APPEAL = "appeal" # 申诉终审

# qc_appeal.appeal_status
APPEAL_PENDING = "appeal_pending"
APPEAL_RESOLVED = "appeal_resolved"


class QcCall(Base):
    """qc_call —— 通话主数据与工作流态（表结构严格按技术 Spec V2.1 §6.1 首行）。"""
    __tablename__ = "qc_call"

    call_id = Column(String(64), primary_key=True)          # 通话唯一标识
    task_type = Column(String(32), nullable=True)            # 工单任务类型；空值=等待终审（非空即终审完成）
    agent_id = Column(String(64), nullable=False, default="")   # 坐席工号
    call_time = Column(DateTime, nullable=True)              # 通话时间
    input_ref = Column(String(512), nullable=True)           # 原始录音/转写文件引用
    invalid_sample = Column(Boolean, nullable=False, default=False)  # 无效样本标记（不判差错、不并入统计）
    call_risk_level = Column(String(16), nullable=False, default="qualified")  # 通话级风险等级（当前版本口径）
    must_review = Column(Boolean, nullable=False, default=False)  # 强制人工复核标记
    sampled_review = Column(Boolean, nullable=False, default=False)  # 50% 抽检命中标记（不改 must_review 语义）
    archive_status = Column(String(32), nullable=False, default=ARCHIVE_NONE)  # 归档四态
    state = Column(String(32), nullable=False, default="inspecting")  # 工作流态（由 LangGraph 图推进）
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow,
                        onupdate=datetime.utcnow)


class QcFinding(Base):
    """qc_finding —— 命中明细，按单通结论版本化（修 P0-3）。

    初检落 call_conclusion_version=0 快照；复核回填（候选择一/误报放行/补充免责）据 qc_review
    更新当前版本行；申诉改判派生到新版本；对外证据链按当前 is_current 版本取。
    """
    __tablename__ = "qc_finding"
    __table_args__ = (
        # 主键维度：(call_id, call_conclusion_version, seq)
        UniqueConstraint("call_id", "call_conclusion_version", "seq",
                         name="uq_finding_pk"),
    )

    call_id = Column(String(64), primary_key=True)            # 通话标识
    call_conclusion_version = Column(Integer, primary_key=True)  # 所属单通结论版本（初检=0）
    seq = Column(Integer, primary_key=True)                    # 版本内命中条目序号
    rule_id = Column(String(16), nullable=False)              # 规则编号（CRL/PS/VR/CS）
    severity = Column(String(16), nullable=False)             # 最终严重等级（severe/general）
    # —— 候选聚合字段（产品 V2.0 4.5，技术 V2.1 §4 增量）——
    is_candidate = Column(Boolean, nullable=False, default=False)      # 候选线索（非独立定责项）
    candidate_group_id = Column(String(64), nullable=True)     # 候选组号 LEAK-{call_id}-01
    is_final_hit = Column(Boolean, nullable=False, default=True)       # 最终命中标记（人工可回填改）
    precondition_met = Column(Boolean, nullable=True)          # 互斥前提成立标记（如 CRL-004 身份确认在场）
    candidate_reason = Column(Text, nullable=True)            # 候选/择定说明
    # —— 证据链字段 ——
    matched_turn_id = Column(String(16), nullable=True)        # 命中轮次
    evidence_quote = Column(Text, nullable=True)              # 证据原文引用
    hit_time = Column(String(32), nullable=True)               # 命中时间点（turn#N 定位文本）
    # —— 判定通道与置信 ——
    judge_channel = Column(String(32), nullable=False, default="rule")  # rule/llm/extraction
    confidence = Column(Float, nullable=True)                 # 置信度（低置信触发 must_review）
    # —— 免责上下文（exemption_applied/basis）——
    exemption_applied = Column(Boolean, nullable=False, default=False)  # 免责抑制标记（保留供追溯）
    exemption_basis = Column(String(64), nullable=True)        # 免责依据条目号
    # —— VR 精确比对字段（VR-001/VR-002）——
    reported_value = Column(Text, nullable=True)               # 话术申报值
    system_value = Column(Text, nullable=True)                 # 系统基准值
    value_match = Column(Boolean, nullable=True)               # 比对结果
    # —— 来源：initial 初检 / review_backfill 复核回填 / appeal_derivative 申诉派生 ——
    source = Column(String(32), nullable=False, default="initial")


class QcCallConclusion(Base):
    """qc_call_conclusion —— 单通结论层（两层版本之一，修 P0-1/P0-2）。

    版本序列：初检=0 且 is_current=true；申诉改判新增 +1 版本（初时 is_current=false），
    待更正发布件 published 之后同一事务内原子切换 is_current。
    """
    __tablename__ = "qc_call_conclusion"
    __table_args__ = (
        UniqueConstraint("call_id", "call_conclusion_version",
                         name="uq_conclusion_pk"),
    )

    call_id = Column(String(64), primary_key=True)
    call_conclusion_version = Column(Integer, primary_key=True)  # 版本号
    is_current = Column(Boolean, nullable=False, default=False)  # 当前有效版本（同一 call_id 仅一条 true）
    call_risk_level = Column(String(16), nullable=False, default="qualified")
    must_review = Column(Boolean, nullable=False, default=False)
    operator_report = Column(Text, nullable=True)     # 业务员版单通报告（JSON 序列化）
    qc_highrisk_report = Column(Text, nullable=True)  # 质检版高风险报告（JSON 序列化）
    source_batch_id = Column(String(64), nullable=True)  # 指向发布批次（PUB-... / PUB-...-CORR-...）
    task_type_pending = Column(Boolean, nullable=False, default=False)  # 等待终审标记（修 P0-5）
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class QcBatchReport(Base):
    """qc_batch_report —— 日批发布件层（两层版本之二）。

    常规批次号 PUB-{YYYYMMDD}-{当日序号}；更正批次号 PUB-{YYYYMMDD}-CORR-{当日序号}（独立序列，
    修 P1-10）。历史批次不重算、不覆盖；更正发布件仅含被申诉改判的单通结论。
    """
    __tablename__ = "qc_batch_report"
    __table_args__ = (
        UniqueConstraint("publish_batch_id", "batch_report_version",
                         name="uq_batch_pk"),
    )

    publish_batch_id = Column(String(64), primary_key=True)   # 批次号（含 CORR 更正批次）
    batch_report_version = Column(Integer, primary_key=True)  # 批次内版本（首发=0）
    publish_date = Column(String(10), nullable=False)         # 实际发布日 YYYY-MM-DD（顺延批次按实际发布日）
    report_status = Column(String(32), nullable=False, default=REPORT_DRAFT)  # draft/in_review/ready_to_publish/published
    # —— 三段式确定性装配（技术 V2.1 §8.1：三段互不重叠、无重复计数）——
    reviewed_audio_summary = Column(Text, nullable=True)  # 已复核录音段（人工复核过的通话汇总）
    auto_passed_summary = Column(Text, nullable=True)      # 自动合格段（免复核直通且未抽检命中）
    aggregated_summary = Column(Text, nullable=True)        # 聚合统计段（全量口径指标）
    # —— 双受众发布件（operator_report 业务员版 / qc_highrisk_report 质检版，JSON）——
    operator_report = Column(Text, nullable=True)
    qc_highrisk_report = Column(Text, nullable=True)
    is_correction = Column(Boolean, nullable=False, default=False)  # 是否更正发布件
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class QcReview(Base):
    """qc_review —— 复核/申诉终审记录。

    node ∈ {4, 6, appeal}（修 P1-7 增补 appeal）；review_id 为幂等键——同一 review_id
    重复提交只落一次（修 P1-2 幂等断言），据以更新对应版本 qc_finding 的
    is_final_hit/定级/免责抑制。
    """
    __tablename__ = "qc_review"

    review_id = Column(String(64), primary_key=True)          # 幂等键（提交侧生成）
    node = Column(String(16), nullable=False)                  # 4 / 6 / appeal
    call_id = Column(String(64), nullable=False)               # 关联通话（appeal 亦关联 call_id）
    publish_batch_id = Column(String(64), nullable=True)      # 节点⑥ 关联批次
    call_conclusion_version = Column(Integer, nullable=False)  # 回填目标结论版本
    reviewer = Column(String(64), nullable=False)              # 复核人（RBAC 主体）
    decision = Column(String(16), nullable=False)              # 通过/驳回/改判/维持 等
    issue_marks = Column(Text, nullable=True)                 # 问题点标记（JSON 数组，驳回必填）
    grading = Column(String(16), nullable=True)                # 复核定级（high/medium/qualified）
    review_time = Column(DateTime, nullable=False, default=datetime.utcnow)
    comment = Column(Text, nullable=True)                     # 复核意见（驳回必填）


class QcAppeal(Base):
    """qc_appeal —— 申诉记录。

    发起：仅建本记录（appeal_pending），不递增 call_conclusion_version、不动 is_current（修 P0-2）；
    改判：corrected_call_conclusion_version 记录派生新版本号；维持：final_decision=maintain 直接归档。
    """
    __tablename__ = "qc_appeal"

    appeal_id = Column(String(64), primary_key=True)
    call_id = Column(String(64), nullable=False)               # 被申诉通话
    appealer = Column(String(64), nullable=False)              # 申诉人（业务员本人）
    appeal_status = Column(String(16), nullable=False, default=APPEAL_PENDING)
    appeal_time = Column(DateTime, nullable=False, default=datetime.utcnow)
    final_decision = Column(String(16), nullable=True)        # overturn 改判 / maintain 维持
    corrected_call_conclusion_version = Column(Integer, nullable=True)  # 改判派生的结论版本号
    resolved_time = Column(DateTime, nullable=True)           # 终审时间
    reason = Column(Text, nullable=True)                      # 申诉理由

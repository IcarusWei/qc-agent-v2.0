# -*- coding: utf-8 -*-
"""
schemas.py —— IO 契约的 pydantic 建模。
字段定义完全复用《产品Spec V2.0》11.1（输入）/ 11.2（初检报告），不新造字段。

V2.0 增量（技术 Spec V2.1 §4，对齐产品 Spec V2.0 复审 P0 补丁）：
  - call_risk_level 合格枚举由 pass 改为 qualified（消除双关，复审 P0-2）；
  - task_type 改条件必填（空值=等待终审，复审 P1-8：非空即视为工单终审完成）；
  - findings 增候选字段：is_candidate / candidate_group_id / is_final_hit /
    precondition_met / candidate_reason（复审 P0-4 候选全列机制）；
  - InspectionReport 增 sampled_review（合格通话抽检命中标记，V1.9 独立字段）；
  - InspectionReport 增 task_type_pending（task_type 空值/等待终审标记，修技术 P0-5）。
"""
from __future__ import annotations

from enum import Enum
from typing import List, Optional

from pydantic import BaseModel


class Speaker(str, Enum):
    """说话人（ASR 说话人分离结果）"""
    agent = "agent"        # 坐席
    customer = "customer"  # 客户


class TaskType(str, Enum):
    """工单最终审核结论（由上游业务系统提供，Agent 不自行判定）"""
    PASS = "pass"      # 通过类工单
    REJECT = "reject"  # 拒绝类工单


class Severity(str, Enum):
    """差错等级（真值：RULE-QC-001 第 6 章分级定义）"""
    SEVERE = "严重"   # 严重差错
    GENERAL = "一般"  # 一般差错


class Turn(BaseModel):
    """对话轮次"""
    turn_id: int                      # 轮次序号（必填，无时间戳时用于定位命中点）
    speaker: Speaker                  # 说话人（必填：泄敏/报数等判定强依赖"谁说的"）
    text: str                         # 该轮转写文本
    start_ms: Optional[int] = None    # 该轮起始毫秒（可选，报告优先展示）


class SystemReference(BaseModel):
    """系统核验基准数据（产品Spec 7.1.2，VR 要素比对的唯一真值）"""
    cust_name: str = ""               # 客户姓名（可脱敏）
    apply_phone_last4: str = ""       # 申请手机号后四位（系统真值）
    id_last4: str = ""                # 身份证后四位（系统真值）


class CallRecord(BaseModel):
    """输入：一通电话的完整转写记录（产品Spec V2.0 11.1.1）"""
    call_id: str                              # 通话唯一标识
    # task_type 条件必填：工单终审完成后必填；空值到达=等待终审（不做通过类规则路由、强制人工，回填后重入）
    task_type: Optional[TaskType] = None     # pass / reject（规则路由依据）
    agent_id: str                             # 坐席标识（脱敏）
    call_time: Optional[str] = None          # 通话发起时间（ISO8601，可选；抽检分层班次归属用）
    turns: List[Turn]                        # 对话轮次数组
    system_reference: Optional[SystemReference] = None  # 核验基准，缺 VR 规则记 N/A


class Finding(BaseModel):
    """输出：单条疑似问题（产品Spec V2.0 11.2 findings[]，含候选全列字段）"""
    rule_id: str                                  # 命中的差错编号（如 CRL-003、VR-001）
    severity: str                                 # 严重 / 一般
    # —— 候选全列机制（产品 Spec V2.0 4.5 / 11.2，复审 P0-4）——
    is_candidate: bool = False                    # 是否为同一泄敏事件的候选规则（线索候选）
    candidate_group_id: Optional[str] = None      # 同一泄敏事件分组号（组内所有成员含最终命中项共用；非泄敏事件命中为 null）
    is_final_hit: bool = True                     # 是否被采纳为最终命中（仅 is_final_hit=true 参与风险等级计算）
    precondition_met: bool = True                 # 该规则成立前提是否满足（候选可前提不成立，如 CRL-004 在全程无确认话术时为 False）
    candidate_reason: str = ""                   # 列为候选的原因说明（文字，可解释）
    matched_turn_id: int                         # 命中轮次
    evidence_quote: str                          # 引用的坐席/客户原话
    hit_time: str                                # 命中时间点（turn#N 定位）
    judge_channel: str                           # rule（规则命中）/ llm（语义判定）/ rule+llm
    confidence: float                            # 置信度 0~1
    exemption_applied: bool = False              # 是否被免责情形抑制（转写容错保留时为 true）
    exemption_basis: str = ""                    # 免责依据或判定依据
    reported_value: Optional[str] = None         # 要素比对类：坐席/客户报出的要素值
    system_value: Optional[str] = None           # 要素比对类：系统基准值
    value_match: Optional[bool] = None           # 要素比对类：报出值与系统基准是否一致；缺基准记 null（N/A）


class InspectionReport(BaseModel):
    """输出：初检报告（产品Spec V2.0 11.2）"""
    call_id: str                       # 对应输入通话
    # 通话风险等级：high（命中最终严重差错）/ medium（仅最终一般差错）/ qualified（合格，无最终命中差错）；
    # 无效样本置 n/a。风险仅按 is_final_hit=true 命中条的最高等级计，候选不抬高等级（复审 P1-4）。
    call_risk_level: str
    must_review: bool = False         # 强制人工必审（findings 非空/无效样本/数据异常/低置信/缺基准，产品 V2.0 5.1 口径）
    sampled_review: bool = False      # 合格通话抽检命中标记（独立于 must_review，不改其语义；由抽检任务回填）
    task_type_pending: bool = False   # task_type 空值/等待终审标记（修技术 P0-5：仍产出初检报告但不做通过类规则路由）
    invalid_sample: bool = False      # 是否判定为无效样本
    findings: List[Finding] = []      # 疑似问题列表（全量列出，不合并）


class GroundTruthFinding(BaseModel):
    """测评集标注：单条 ground truth 差错"""
    rule_id: str
    severity: Optional[str] = None
    matched_turn_id: Optional[int] = None
    evidence_quote: Optional[str] = None
    exemption_applied: Optional[bool] = None
    reported_value: Optional[str] = None
    system_value: Optional[str] = None
    value_match: Optional[bool] = None


class GroundTruth(BaseModel):
    """测评集标注（labels/TEST-XXX_label.json 实际为扁平结构，与报告 Schema 同构）"""
    call_id: str
    scene_desc: Optional[str] = None
    test_focus: Optional[str] = None
    task_type: Optional[str] = None
    call_risk_level: str = "pass"
    must_review: bool = False
    invalid_sample: bool = False
    findings: List[GroundTruthFinding] = []
    remark: Optional[str] = None


class LabelFile(BaseModel):
    """兼容两种标注结构：扁平结构（实际文件）或含 ground_truth 包装的模板结构。"""
    call_id: str
    scene_desc: Optional[str] = None
    test_focus: Optional[str] = None
    task_type: Optional[str] = None
    call_risk_level: str = "pass"
    must_review: bool = False
    invalid_sample: bool = False
    findings: List[GroundTruthFinding] = []
    remark: Optional[str] = None
    ground_truth: Optional["GroundTruth"] = None  # 模板结构包装（实际文件不使用）

    @property
    def gt(self) -> GroundTruth:
        """统一取 ground truth：优先 ground_truth 包装，否则用扁平字段。"""
        return self.ground_truth if self.ground_truth is not None else GroundTruth(
            call_id=self.call_id,
            call_risk_level=self.call_risk_level,
            must_review=self.must_review,
            invalid_sample=self.invalid_sample,
            findings=self.findings,
            remark=self.remark,
        )

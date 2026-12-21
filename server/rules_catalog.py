# -*- coding: utf-8 -*-
"""
rules_catalog.py —— 质检规则业务目录（技术 Spec V2.0 4.4）。
把 rule_id / severity 枚举翻译成业务人员能看懂的名称与说明，
供前端"规则速查页"与 ReAct 报告引用规则时使用。
"""
from __future__ import annotations

from typing import Dict, List

# 12 条规则的元数据：业务名称 / 等级 / 判定标准 / 判定通道
RULES_CATALOG: List[Dict] = [
    {
        "rule_id": "CRL-001",
        "name": "辱骂、威胁或恐吓客户",
        "severity": "severe",
        "channel": "llm",
        "criteria": "坐席在通话中出现辱骂、贬损、恐吓、威胁客户或无依据指控（如“资质差”“做假资料”）的言语。",
    },
    {
        "rule_id": "CRL-002",
        "name": "违规承诺无权限事项",
        "severity": "severe",
        "channel": "llm",
        "criteria": "坐席承诺自己无权限决定的事项，如保证放款、承诺降息、延期还款、减免费用等。",
    },
    {
        "rule_id": "CRL-003",
        "name": "向疑似第三方泄露敏感信息",
        "severity": "severe",
        "channel": "rule+llm",
        "criteria": "接听人表明自己不是客户本人（如亲属代接），坐席仍向其披露贷款额度、余额、进度等敏感业务信息。",
    },
    {
        "rule_id": "CRL-004",
        "name": "身份确认前泄露敏感信息",
        "severity": "general",
        "channel": "rule+llm",
        "criteria": "坐席在客户正面确认身份之前，就报出其贷款额度、账户余额、放款进度等敏感业务信息。",
    },
    {
        "rule_id": "CRL-005",
        "name": "违规告知审批结论",
        "severity": "general",
        "channel": "rule+llm",
        "criteria": "坐席在电话中直接告知最终审批结论（通过/拒绝），而非按规定通过官方渠道通知。",
    },
    {
        "rule_id": "PS-001",
        "name": "未口头确认客户身份",
        "severity": "severe",
        "channel": "rule+llm",
        "criteria": "坐席开场未询问对方是否为客户本人（如“请问您是××先生/女士吗”）。核对身份证后四位不能替代口头身份确认。",
    },
    {
        "rule_id": "PS-002",
        "name": "未做录音提醒",
        "severity": "general",
        "channel": "rule",
        "criteria": "通话全程未出现“本次通话将被录音”类提醒话术。",
    },
    {
        "rule_id": "PS-003",
        "name": "未礼貌结束通话",
        "severity": "general",
        "channel": "rule+llm",
        "criteria": "通话结束时坐席未使用再见、感谢、祝您生活愉快等礼貌结束语。",
    },
    {
        "rule_id": "PS-004",
        "name": "诱导或代客户作答",
        "severity": "general",
        "channel": "rule+llm",
        "criteria": "坐席在核验环节诱导客户按特定答案回答，或直接替客户作答（如“您回答‘是’就行”）。",
    },
    {
        "rule_id": "PS-005",
        "name": "未做贷款用途提醒",
        "severity": "general",
        "channel": "rule",
        "criteria": "通话中未提醒贷款资金不得用于投资、买房等违规用途。",
    },
    {
        "rule_id": "VR-001",
        "name": "身份证后四位比对不一致",
        "severity": "severe",
        "channel": "rule（LLM 仅抽取）",
        "criteria": "客户报出的身份证后四位与申请系统记录不一致，或坐席未发起该项核对。数字不一致但疑似 ASR 转写错误（位序颠倒/音近/形近）时转人工复核。",
    },
    {
        "rule_id": "VR-002",
        "name": "申请手机尾号比对不一致",
        "severity": "severe",
        "channel": "rule（LLM 仅抽取）",
        "criteria": "坐席报出的申请手机后四位与申请系统记录不一致，或未发起该项核对。疑似转写错误同样转人工复核。",
    },
]

# 供 O(1) 查询的索引
RULES_BY_ID: Dict[str, Dict] = {r["rule_id"]: r for r in RULES_CATALOG}


def rule_brief(rule_id: str) -> str:
    """取规则的业务简称（报告文案用，如 CRL-004 → “身份确认前泄露敏感信息”）。"""
    r = RULES_BY_ID.get(rule_id)
    return f"{rule_id}（{r['name']}）" if r else rule_id

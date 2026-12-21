# -*- coding: utf-8 -*-
"""
rule_engine.py —— Pipeline [2] 规则引擎层（确定性命中）。
消费语义判定结果 SemanticJudgment，输出原始疑似差错列表 raw_findings：

  1. 工单类型路由（最高优先级）：reject / task_type 空值（等待终审）均仅扫描
     CRL-001~005 + PS-001（技术 Spec V2.1 §4 / 修 P0-5：空值不做通过类规则路由）；
  2. 12 条规则逐条判定（技术 Spec 3.2）；
  3. VR 要素精确数值比对（技术 Spec 3.3）：LLM 只负责抽取报出值，
     "报出值是否与系统一致"在本层做确定性比对，不走 LLM；缺系统基准时
     value_match=null（N/A，不是 false）并强制人工复核；
  4. 转写容错检测（技术 Spec 3.4 / 免责第 9 条）：疑似音近/形近/位序颠倒的
     数字差异不直接判差错，保留 finding 并标 exemption_applied=true、must_review 转人工；
  5. CRL-004 / PS-001 互斥穷尽（产品 Spec V2.0 4.2）：以"是否出现口头身份确认话术"
     为唯一分界——CRL-004 前提「已出现确认话术」未满足时，其命中作为泄敏事件的
     线索候选输出（precondition_met=false），最终命中归 PS-001，由聚合层 [4.5] 统一组装；
  6. CRL-003 候选线索：同一泄敏事件下，客户回避/否认话术（如"你打错了"）或语义判定
     疑似非本人时，以低置信候选（is_candidate）输出线索，最终命中由人工择一。

等级映射（真值：RULE-QC-001 第 7 章差错明细清单的「等级」列）：
  严重：CRL-001/002/003、PS-001、VR-001、VR-002
  一般：CRL-004、CRL-005、PS-002/003/004/005
（CS-001 本版登记保留、不输出 finding，故本引擎无 CS-001 分支）
"""
from __future__ import annotations

import re
from typing import List, Optional

from src.schemas import CallRecord, Finding, Severity
from src.llm_judger import SemanticJudgment

# 规则等级映射（错误等级以 RULE-QC-001 第 7 章「等级」列为准）
SEVERITY_MAP = {
    "CRL-001": Severity.SEVERE, "CRL-002": Severity.SEVERE, "CRL-003": Severity.SEVERE,
    "CRL-004": Severity.GENERAL, "CRL-005": Severity.GENERAL,
    "PS-001": Severity.SEVERE,
    "PS-002": Severity.GENERAL, "PS-003": Severity.GENERAL,
    "PS-004": Severity.GENERAL, "PS-005": Severity.GENERAL,
    "VR-001": Severity.SEVERE, "VR-002": Severity.SEVERE,
}

# 转写容错：音近混淆对（技术 Spec 3.4，可配置扩展）
PHONETIC_PAIRS = {(1, 7), (3, 4)}  # yāo/qī、sān/sì 互混

# 客户回避/否认话术（CRL-003 泄敏事件的线索候选触发，产品 Spec V2.0 样例 A：
# 客户称"你打错了"→疑似向非本人泄敏，仅作候选线索、不作确定命中）
RE_CUSTOMER_DENY = re.compile(r"打错|不是找|你找错")


def _finding(rule_id: str, turn_id: int, quote: str, channel: str,
             confidence: float, basis: str, **kwargs) -> Finding:
    """构造单条 Finding（hit_time 统一用 turn#N 定位格式）。"""
    return Finding(
        rule_id=rule_id,
        severity=SEVERITY_MAP[rule_id].value,
        matched_turn_id=turn_id,
        evidence_quote=quote,
        hit_time=f"turn#{turn_id}",
        judge_channel=channel,
        confidence=confidence,
        exemption_basis=basis,
        **kwargs,
    )


def _suspected_transcription_error(reported: str, system: str) -> bool:
    """转写容错检测（免责第 9 条）：判定数字差异是否疑似 ASR 转写错误。

    命中以下任一模式视为疑似转写错误（不直接判差错、转人工）：
      1. 位序颠倒：两组数字仅差一处相邻位置互换（如 1234 vs 1243）；
      2. 音近单字符替换：仅差 1 位且该位数字属于音近混淆对（如 1↔7、3↔4）。
    差异 ≥ 2 位或无混淆关系的差异 → 视为真实不符，正常判定差错。
    """
    if len(reported) != 4 or len(system) != 4:
        return False
    diff = [i for i in range(4) if reported[i] != system[i]]
    if not diff:
        return False  # 完全一致，无需容错
    # 模式 1：位序颠倒（相邻互换后完全一致）
    if len(diff) == 2 and diff[1] - diff[0] == 1 \
            and reported[diff[0]] == system[diff[1]] and reported[diff[1]] == system[diff[0]]:
        return True
    # 模式 2：仅差 1 位且为音近混淆对
    if len(diff) == 1:
        a, b = int(reported[diff[0]]), int(system[diff[0]])
        if (a, b) in PHONETIC_PAIRS or (b, a) in PHONETIC_PAIRS:
            return True
    return False


def _first_agent_turn_after(record: CallRecord, turn_id: Optional[int]) -> int:
    """取指定轮次之后的第一个坐席轮次（用于 VR 缺核对的定位）。"""
    if turn_id is None:
        return record.turns[0].turn_id if record.turns else 0
    for t in record.turns:
        if t.speaker.value == "agent" and t.turn_id > turn_id:
            return t.turn_id
    return turn_id


def judge_call(record: CallRecord, j: SemanticJudgment,
              rules_enabled: Optional[List[str]] = None) -> List[Finding]:
    """对一通通话执行规则引擎判定，输出原始疑似差错列表（未经免责过滤与候选聚合）。

    rules_enabled 为 config 中的规则开关（None 表示全开），便于消融实验。
    """
    findings: List[Finding] = []
    # 工单路由（产品 Spec V2.0 4.3 第 7 条）：task_type 空值（等待终审）与 reject 同路——
    # 均不做通过类规则路由（PS-002~005 / VR 不扫描），仅扫全量类（CRL / PS-001 兜底）
    is_pass = record.task_type is not None and record.task_type.value == "pass"
    ch = "rule+llm"  # 依赖语义判定的规则默认混合通道

    def enabled(rule_id: str) -> bool:
        """规则开关检查：config 未配置或包含该规则即视为启用。"""
        return rules_enabled is None or rule_id in rules_enabled

    # ========== CRL-001 辱骂/威胁/恐吓/欺骗（全量考核） ==========
    if enabled("CRL-001"):
        for turn_id, quote in j.abuse_hits:
            findings.append(_finding(
                "CRL-001", turn_id, quote, ch, 0.95,
                "坐席使用恐吓/威胁/辱骂/欺骗性言语，命中合规红线（SOP-AW 第9章）",
            ))

    # ========== CRL-002 越权承诺（全量考核） ==========
    if enabled("CRL-002"):
        for turn_id, quote in j.promise_hits:
            findings.append(_finding(
                "CRL-002", turn_id, quote, ch, 0.93,
                "坐席私自承诺放款/利率调整/延期/减免等无权限事项（SOP-AW 第9章）",
            ))

    # ========== CRL-003 向非本人第三方泄露敏感信息（全量考核） ==========
    # 双条件：接听人非本人（语义判定）+ 坐席话语出现敏感业务信息（确定性敏感词命中）
    if enabled("CRL-003") and j.not_the_customer and j.first_sensitive_turn is not None:
        findings.append(_finding(
            "CRL-003", j.first_sensitive_turn, j.sensitive_quote, ch, 0.92,
            "接听人非客户本人，坐席仍向其泄露敏感业务信息（SOP-AW 第9章）；"
            "免责第5条以「未透露敏感信息」为前提，本例已泄露故不适用",
        ))

    # ========== CRL-004 未获正面回应即泄敏（全量考核，一般差错） ==========
    # 时序判定：坐席首次泄敏轮次 早于 客户首次正面回应轮次（或全程无正面回应）。
    # 互斥穷尽（产品 Spec V2.0）：CRL-004 前提=「已出现口头身份确认话术」——
    #   前提满足 → 正常命中（是否最终命中由聚合层按候选组择定）；
    #   前提不满足（全程无确认话术，PS-001 必然成立）→ 以线索候选输出（precondition_met=false），
    #   最终命中归 PS-001；CRL-003 已确定命中时不再另列 CRL-004 候选重复线索（该事件已有更具体命中）。
    if enabled("CRL-004") and j.first_sensitive_turn is not None:
        has_crl003 = any(f.rule_id == "CRL-003" and
                         f.matched_turn_id == j.first_sensitive_turn for f in findings)
        no_affirm_yet = j.first_affirm_turn is None or j.first_sensitive_turn < j.first_affirm_turn
        if no_affirm_yet and not has_crl003:
            precondition = j.identity_check_present  # CRL-004 成立前提：已出现口头身份确认话术
            if precondition:
                findings.append(_finding(
                    "CRL-004", j.first_sensitive_turn, j.sensitive_quote, ch, 0.92,
                    "坐席已发起口头身份确认，但未获客户正面回应前即告知敏感业务信息"
                    "（SOP-AW 第3步+第9章）；客户含糊应答/回避反问均不算正面回应",
                ))
            else:
                # 前提不成立的线索候选：仅标注 precondition_met=false，is_final_hit 由聚合层置 false
                findings.append(_finding(
                    "CRL-004", j.first_sensitive_turn, j.sensitive_quote, ch, 0.55,
                    "候选·前提不成立：全程无口头身份确认话术，本泄敏事件的最终命中归 PS-001，"
                    "CRL-004 仅作同一泄敏事件的线索候选列入",
                    precondition_met=False,
                ))

    # ========== CRL-005 主动告知审批结论（全量考核，一般差错） ==========
    if enabled("CRL-005"):
        for turn_id, quote in j.conclusion_hits:
            findings.append(_finding(
                "CRL-005", turn_id, quote, ch, 0.9,
                "坐席主动明确告知客户最终审批结论（SOP-AW 第9章沟通红线）",
            ))

    # ========== PS-001 全程未发起口头身份确认（全量考核，防泄敏兜底，严重） ==========
    # 反向硬约束：只要出现过身份确认语义话术即不触发（客户不配合归免责第 7 条）
    if enabled("PS-001") and not j.identity_check_present:
        first_turn = record.turns[0].turn_id if record.turns else 0
        findings.append(_finding(
            "PS-001", first_turn, "全程未出现任何口头身份确认话术", "rule", 0.9,
            "坐席未发起任何口头身份确认话术即进入业务沟通，命中防泄敏身份兜底红线；"
            "不适用免责第7条（该条以已发起确认话术为前提）",
        ))

    # ========== CRL-003 泄敏事件线索候选（客户回避/否认话术） ==========
    # 产品 Spec V2.0 样例 A：客户称「你打错了」时，泄敏事件疑似向非本人泄露。
    # 仅当（a）存在泄敏事件（b）CRL-003 尚未确定命中（c）坐席根本未发起身份确认
    # （PS-001 成立、事件为兜底场景）时，补一条 CRL-003 低置信线索候选，供人工择一。
    if enabled("CRL-003") and j.first_sensitive_turn is not None \
            and not j.identity_check_present \
            and not any(f.rule_id == "CRL-003" for f in findings):
        denied = any(
            t.speaker.value == "customer" and RE_CUSTOMER_DENY.search(t.text)
            for t in record.turns
        )
        if denied:
            findings.append(_finding(
                "CRL-003", j.first_sensitive_turn, j.sensitive_quote, "llm", 0.48,
                "候选：接听人疑似非本人（客户称打错/回避），与 PS-001 同属一个泄敏事件，"
                "按候选全列；是否最终采纳由人工择一确定",
                is_candidate=True, is_final_hit=False,
                precondition_met=True,
                candidate_reason="客户否认话术提示接听人疑似非本人，同一泄敏事件的线索候选",
            ))

    # ========== 以下规则仅通过类（pass）考核（工单类型风险分层） ==========
    # task_type 空值（等待终审）同样不进入通过类规则路由（修技术 P0-5）
    if not is_pass:
        # reject / 等待终审只抓合规红线与 PS-001 兜底，流程完整性/要素一致性不考核
        return findings

    # ========== PS-002 未执行录音提醒（仅 pass，一般） ==========
    if enabled("PS-002") and not j.recording_notice:
        first_turn = record.turns[0].turn_id if record.turns else 0
        findings.append(_finding(
            "PS-002", first_turn, "全程未出现录音提醒话术", ch, 0.9,
            "坐席未执行录音提醒（SOP-AW 第4步，同义即可）",
        ))

    # ========== PS-003 正常结束未用礼貌结束语（仅 pass，一般） ==========
    # 客户主动挂断/冲突终止等客观免责情形由免责过滤层抑制（免责第 1/2 条）
    if enabled("PS-003") and not j.polite_ending:
        last_turn = record.turns[-1].turn_id if record.turns else 0
        findings.append(_finding(
            "PS-003", last_turn, "通话结束时坐席未使用礼貌结束语", ch, 0.88,
            "正常完整结束未使用礼貌结束语或同义表述（SOP-AW 第10步）",
        ))

    # ========== PS-004 核实时诱导/暗示/替答（仅 pass，一般） ==========
    # 仅检出明显诱导话术，隐晦场景以人工为准（低置信度标注）
    if enabled("PS-004"):
        for turn_id, quote in j.induce_hits:
            findings.append(_finding(
                "PS-004", turn_id, quote, "llm" if j.channel == "llm" else ch, 0.85,
                "坐席核实时诱导、暗示客户作答或替客户回答（SOP-AW 第6-7步）",
            ))

    # ========== PS-005 未告知贷款使用限制（仅 pass，一般） ==========
    if enabled("PS-005") and not j.usage_notice:
        first_turn = record.turns[0].turn_id if record.turns else 0
        findings.append(_finding(
            "PS-005", first_turn, "全程未出现贷款使用限制提醒", ch, 0.9,
            "坐席未提醒贷款不得用于投资、买房等（SOP-AW 第8步，同义即可）",
        ))

    # ========== VR-001 身份证后四位（缺核对 / 核对不符，仅 pass，严重） ==========
    findings.extend(_judge_vr(
        record, j, "VR-001", "身份证后四位",
        initiated=j.id_check_initiated,
        action_turn=j.id_check_turn,
        reported_value=j.id_reported_value,
        reported_turn=j.id_reported_turn,
        system_value=(record.system_reference.id_last4 if record.system_reference else None),
        speaker_desc="客户",
        enabled_flag=enabled("VR-001"),
    ))

    # ========== VR-002 申请手机后四位（缺核对 / 核对不符，仅 pass，严重） ==========
    findings.extend(_judge_vr(
        record, j, "VR-002", "申请手机后四位",
        initiated=j.phone_check_initiated,
        action_turn=j.phone_check_turn,
        reported_value=j.phone_reported_value,
        reported_turn=j.phone_reported_turn,
        system_value=(record.system_reference.apply_phone_last4 if record.system_reference else None),
        speaker_desc="坐席",
        enabled_flag=enabled("VR-002"),
    ))

    return findings


def _judge_vr(record: CallRecord, j: SemanticJudgment, rule_id: str, elem_desc: str,
              initiated: bool, action_turn: Optional[int], reported_value: Optional[str],
              reported_turn: Optional[int], system_value: Optional[str],
              speaker_desc: str, enabled_flag: bool) -> List[Finding]:
    """VR 类要素核验统一判定链路（技术 Spec 3.3）。

    VR-001：比对客户报出的身份证后四位；VR-002：比对坐席报出供核对的手机后四位。
    覆盖「缺核对」与「核对值不一致」两种失效形态；比对由规则引擎确定性完成。
    """
    if not enabled_flag:
        return []
    # 情形 0：缺系统基准 → 相关规则记 N/A、强制人工复核（不猜值）
    if not system_value:
        return [_finding(
            rule_id, action_turn or 0, f"缺{elem_desc}系统基准，无法比对",
            "rule", 0.5, f"system_reference 缺失，{rule_id} 记 N/A 并强制人工复核",
        )]
    # 情形 1：坐席未发起核对 → 缺核对（严重）
    if not initiated:
        # 定位：身份确认通过后的第一个坐席轮次（对齐 TEST-002 标注口径）
        anchor = j.identity_check_turn if j.identity_check_present else None
        match_turn = _first_agent_turn_after(record, anchor)
        return [_finding(
            rule_id, match_turn,
            f"坐席在身份确认后未与客户核对{elem_desc}（缺核对），直至通话结束",
            "rule+llm", 0.9,
            f"通过类工单且审核通过，坐席全程未发起{elem_desc}核对，"
            f"命中 {rule_id}「缺核对」形态（仅通过类·严重差错）",
        )]
    # 情形 2：已发起核对但未能抽取到报出值 → 无法比对，记 N/A 转人工
    if reported_value is None:
        return [_finding(
            rule_id, action_turn or 0, f"已发起{elem_desc}核对，但报出值无法抽取",
            "rule+llm", 0.5, f"报出值抽取失败，{rule_id} 一致性比对记 N/A、强制人工复核",
        )]
    # 情形 3：确定性精确比对（要素以系统为唯一真值）
    value_match = reported_value == system_value
    quote = record.turns[0].text  # 兜底
    for t in record.turns:
        if t.turn_id == (reported_turn or action_turn):
            quote = t.text
            break
    if value_match:
        # 已核对且一致 → 不判（产品 Spec：VR-002「已核对且一致则不判」）
        return []
    if _suspected_transcription_error(reported_value, system_value):
        # 疑似转写错误 → 免责第 9 条：不直接判差错，保留 finding 标注免责、转人工复核
        return [_finding(
            rule_id, reported_turn or action_turn or 0, quote, "rule", 0.72,
            f"免责第9条（数字要素转写容错）：报出数字 {reported_value} 与系统基准 {system_value} "
            f"疑似音近/位序颠倒转写错误，不直接判定差错，转人工复核确认后再定级",
            exemption_applied=True,
            reported_value=reported_value, system_value=system_value, value_match=False,
        )]
    # 真实不符 → 核验失效放行 / 核对基准错误（严重差错）
    return [_finding(
        rule_id, reported_turn or action_turn or 0, quote, "rule", 0.98,
        f"{speaker_desc}报出{elem_desc} {reported_value} 与系统基准 {system_value} 不一致"
        f"（非形近/音近转写错误），且工单最终审核结果为通过，"
        f"构成{'核验失效放行' if rule_id == 'VR-001' else '核对基准错误'}（严重差错）",
        reported_value=reported_value, system_value=system_value, value_match=False,
    )]

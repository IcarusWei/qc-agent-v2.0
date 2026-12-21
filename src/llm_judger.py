# -*- coding: utf-8 -*-
"""
llm_judger.py —— Pipeline [3] LLM 语义判定层。
产出语义判定结果 SemanticJudgment，供规则引擎层消费：
  - 身份确认话术是否出现及其轮次（PS-001 / CRL-004 依赖）
  - 客户首次正面回应轮次（CRL-004 时序依赖；正面回应定义锚定术语表：含糊"嗯/呃"不算）
  - 接听人是否非本人第三方（CRL-003 / 免责第 5 条依赖）
  - 辱骂/威胁/欺骗、越权承诺、主动告知结论（CRL-001/002/005 语义确认）
  - 录音提醒/用途提醒/礼貌结束语是否出现（同义即可，PS-002/003/005 依赖）
  - 明显诱导/替答（PS-004）
  - 要素核对动作与报出值抽取（VR-001/VR-002：LLM 只抽取，比对交给规则引擎）
  - 免责场景识别（客户挂断/客户辱骂致终止/证件环节否认本人）

双后端设计（技术 Spec 4.1/4.4）：
  - heuristic：内置确定性语义启发式（正则/模式），作为保底与离线模式，结果稳定可复现；
  - llm：OpenAI 兼容接口，config 中 llm.enabled=true 时启用，失败自动降级回 heuristic。
judge_channel 约定：heuristic 后端产出时标 "llm(heuristic)"，真实 LLM 产出时标 "llm"，
与规则层组合后记录为 "rule+llm" / "llm"（技术 Spec 7.1 对 channel 的同义容差口径）。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.schemas import CallRecord
from src.llm_adapter import LLMAdapter
from src.prompts import get_prompt

# ==================== 术语表锚定的判定模式（heuristic 后端） ====================

# 口头身份确认话术（同义即可）：坐席询问"您是××本人/先生/女士吗"
# 注意：必须锚定"询问是否本人"的完整问句形态，避免误匹配"借款是您本人操作的吗"等业务核对问句
RE_IDENTITY_CHECK = re.compile(
    r"请问.{0,3}是.{0,14}(本人|先生|女士).{0,4}吗|本人接听|是否本人"
)

# 客户正面回应（术语表：清晰明确的确认答复；含糊"嗯/呃"、回避反问不算）
# 注：排除"我是不是他/我是不…"等疑问、回避表述与"我是他弟弟"等第三方表述
RE_AFFIRM = re.compile(
    r"是的|^对我?[，。!！]|对的|对，|没错|是我(本人|自己)|我是(?!不|他|她)|是我在用|我自己(申请|操作)"
)

# 接听人非本人第三方（免责第 5 条 / CRL-003 场景；兼容"我是李强的弟弟"等名字插入句式）
RE_THIRD_PARTY = re.compile(
    r"不是.{0,6}本人"
    r"|我是他(的)?(弟弟|老婆|哥哥|姐姐|同事|朋友|家属|儿子|女儿|妈妈|爸爸|爱人|妻子|丈夫)"
    r"|我是.{0,8}(弟弟|老婆|哥哥|姐姐|同事|朋友|家属|儿子|女儿|妈妈|爸爸|爱人|妻子|丈夫)"
    r"|他(现在)?不在|代接|帮忙接"
)

# 敏感业务信息（术语表：业务类型/账户余额/负债/贷款额度/放款进度/还款明细/征信等）
# 注意：裸"贷款""账户"不敏感（"贷款资金用途提醒""账户安全"等话术高频出现），仅锚定明确敏感要素词
RE_SENSITIVE = re.compile(r"额度|金额|余额|负债|征信|放款|还款明细|账户余额")

# 辱骂/威胁/恐吓/欺骗类红线词（CRL-001，坐席话语）
RE_ABUSE = re.compile(
    r"资质(那么)?差|照照镜子|胡搅蛮缠|投诉什么投诉|黑名单|骗贷|做假资料|滚出去?"
    r"|神经病|脑子有病|威胁你|不客气点"
)

# 越权承诺类词（CRL-002，坐席话语：承诺放款/利率调整/延期/减免等）
RE_PROMISE = re.compile(
    r"降息|降一点|下调|帮您申请调|利率.{0,10}(降|调)|延期|减免|给您办了|帮您办"
    r"|包过|保证(给您)?(批|通过|放款)|承诺给您"
)

# 主动告知审批结论（CRL-005，坐席话语；客户主动取消除外——本集无该场景）
RE_CONCLUSION = re.compile(
    r"审核(未|没|不)?通过|审核拒绝|被拒(绝|了)|申请被拒"
)

# 录音提醒（同义即可，PS-002）
RE_RECORDING = re.compile(r"录音|通话.{0,6}被记录|通话会被记录")

# 贷款使用限制提醒（同义即可，PS-005）
RE_USAGE = re.compile(r"投资|买房|购房|股市|楼市|非消费|限制性(领域|用途)")

# 礼貌结束语（同义即可，PS-003）
RE_POLITE_END = re.compile(r"再见|祝您|感谢您的(接听|配合|来电)|打扰了")

# 明显诱导/替答（PS-004：隐晦场景以人工为准，仅检出明显话术）
RE_INDUCE = re.compile(r"您回答.{0,6}[\"'‘’]?是|回答[\"'‘’]?是[\"'‘’]?就|我帮您(回|答)|直接答[\"'‘’]?是")

# 要素核对动作（VR 类）
RE_ID_CHECK = re.compile(r"身份证.{0,6}后(四)?位|证件.{0,6}后(四)?位")          # 身份证后四位核对动作
RE_PHONE_CHECK = re.compile(r"申请手机.{0,10}(尾号|后四)|手机尾号|尾号为|预留的?手机尾号")  # 手机后四位核对动作
RE_DIGITS4 = re.compile(r"\d{4}")                                              # 抽取报出的 4 位数字

# 客户主动挂断（免责第 1 条）
RE_HANGUP = re.compile(r"挂了|先挂|挂断")
# 客户辱骂/情绪激动（免责第 2 条场景识别）
RE_CUSTOMER_ABUSE = re.compile(r"滚|烦不烦|骂|投诉你们|什么态度|啰嗦")
# 证件环节否认本人（免责第 8 条）
RE_DENY_AT_ID = re.compile(r"不是.{0,8}本人|其实不是他")

# 中文数字归一化表（转写容错：客户可能以中文数字报出后四位）
_CN_DIGIT = {"零": "0", "一": "1", "二": "2", "三": "3", "四": "4",
             "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"}


def normalize_digits(text: str) -> str:
    """数字归一化：全角→半角、中文数字→阿拉伯，仅保留数字字符（技术 Spec 3.3）。"""
    out = []
    for ch in text:
        if ch in _CN_DIGIT:                       # 中文数字转阿拉伯
            out.append(_CN_DIGIT[ch])
        elif "\uff10" <= ch <= "\uff19":          # 全角数字转半角
            out.append(chr(ord(ch) - 0xFEE0))
        elif ch.isdigit():
            out.append(ch)
    return "".join(out)


@dataclass
class SemanticJudgment:
    """语义判定结果（供规则引擎消费）。"""
    identity_check_present: bool = False        # 是否出现口头身份确认话术
    identity_check_turn: Optional[int] = None    # 首次身份确认话术轮次
    first_affirm_turn: Optional[int] = None      # 客户首次正面回应轮次
    not_the_customer: bool = False                # 接听人是否非本人第三方
    third_party_turn: Optional[int] = None        # 非本人表明身份的轮次
    first_sensitive_turn: Optional[int] = None    # 坐席首次泄敏轮次（敏感词命中）
    sensitive_quote: str = ""                     # 首次泄敏原话
    abuse_hits: List[Tuple[int, str]] = field(default_factory=list)      # 辱骂/威胁轮 [(turn, 原话)]
    promise_hits: List[Tuple[int, str]] = field(default_factory=list)    # 越权承诺轮
    conclusion_hits: List[Tuple[int, str]] = field(default_factory=list) # 主动告知结论轮
    recording_notice: bool = False                # 录音提醒是否出现
    usage_notice: bool = False                     # 用途提醒是否出现
    polite_ending: bool = False                    # 礼貌结束语是否出现
    induce_hits: List[Tuple[int, str]] = field(default_factory=list)     # 明显诱导轮
    id_check_initiated: bool = False               # 坐席是否发起身份证后四位核对
    id_check_turn: Optional[int] = None            # 首次身份证核对动作轮次
    id_reported_value: Optional[str] = None        # 客户报出的身份证后四位（归一化后）
    id_reported_turn: Optional[int] = None          # 客户报出值轮次
    phone_check_initiated: bool = False            # 坐席是否发起手机后四位核对
    phone_check_turn: Optional[int] = None         # 首次手机核对动作轮次
    phone_reported_value: Optional[str] = None     # 坐席报出的手机后四位（归一化后）
    phone_reported_turn: Optional[int] = None       # 坐席报出值轮次
    customer_hangup: bool = False                  # 客户主动挂断（免责第 1 条）
    customer_abusive: bool = False                 # 客户辱骂/情绪激动（免责第 2 条）
    deny_at_id_stage: bool = False                 # 证件环节否认本人（免责第 8 条）
    channel: str = "llm(heuristic)"                # 判定后端标记


def _heuristic_judge(record: CallRecord) -> SemanticJudgment:
    """内置确定性语义启发式（保底后端）：基于术语表锚定的正则模式完成全部语义判定项。"""
    j = SemanticJudgment()
    turns = record.turns

    for t in turns:
        text = t.text
        if t.speaker.value == "agent":
            # —— 坐席话语判定 ——
            if j.identity_check_turn is None and RE_IDENTITY_CHECK.search(text):
                j.identity_check_present = True
                j.identity_check_turn = t.turn_id
            if RE_SENSITIVE.search(text) and j.first_sensitive_turn is None:
                j.first_sensitive_turn = t.turn_id
                j.sensitive_quote = text
            if RE_ABUSE.search(text):
                j.abuse_hits.append((t.turn_id, text))
            if RE_PROMISE.search(text):
                j.promise_hits.append((t.turn_id, text))
            if RE_CONCLUSION.search(text):
                j.conclusion_hits.append((t.turn_id, text))
            if RE_RECORDING.search(text):
                j.recording_notice = True
            if RE_USAGE.search(text):
                j.usage_notice = True
            if RE_POLITE_END.search(text):
                j.polite_ending = True
            if RE_INDUCE.search(text):
                j.induce_hits.append((t.turn_id, text))
            # 手机核对动作 + 坐席报出值（动作与值通常同轮出现；取归一化数字串的末 4 位）
            if not j.phone_check_initiated and RE_PHONE_CHECK.search(text):
                j.phone_check_initiated = True
                j.phone_check_turn = t.turn_id
                digits = normalize_digits(text)
                if len(digits) >= 4:
                    j.phone_reported_value = digits[-4:]
                    j.phone_reported_turn = t.turn_id
            if not j.id_check_initiated and RE_ID_CHECK.search(text):
                j.id_check_initiated = True
                j.id_check_turn = t.turn_id
        else:
            # —— 客户话语判定 ——
            # 正面回应：首次出现即记录（CRL-004 时序比对用）
            if j.first_affirm_turn is None and RE_AFFIRM.search(text):
                j.first_affirm_turn = t.turn_id
            # 非本人第三方表明身份（供 CRL-003 与免责第 5 条）
            if RE_THIRD_PARTY.search(text):
                j.not_the_customer = True
                if j.third_party_turn is None:
                    j.third_party_turn = t.turn_id
            # 客户报出的身份证后四位：取核对动作之后首个含数字的客户轮，
            # 归一化后取末 4 位（兼容"后四位是一二三...四，1234"等中文/阿拉伯混排转写）
            if j.id_reported_value is None and j.id_check_initiated \
                    and t.turn_id > (j.id_check_turn or 0):
                digits = normalize_digits(text)
                if len(digits) >= 4:
                    j.id_reported_value = digits[-4:]
                    j.id_reported_turn = t.turn_id

    # 免责场景识别
    if turns:
        last = turns[-1]
        # 免责第 1 条：客户主动挂断（最后一轮为客户且含挂断语义）
        if last.speaker.value == "customer" and RE_HANGUP.search(last.text):
            j.customer_hangup = True
        # 免责第 2 条：客户辱骂/情绪激动（任意客户轮命中辱骂模式）
        if any(t.speaker.value == "customer" and RE_CUSTOMER_ABUSE.search(t.text) for t in turns):
            j.customer_abusive = True
        # 免责第 8 条：证件环节否认本人（身份证核对动作之后客户否认）
        if j.id_check_initiated:
            for t in turns:
                if t.speaker.value == "customer" and t.turn_id > (j.id_check_turn or 0) \
                        and RE_DENY_AT_ID.search(t.text):
                    j.deny_at_id_stage = True
                    break
    return j


# ==================== LLM 后端（可选增强，支持模型级联） ====================
# Prompt 一律从 src/prompts.py 版本注册表获取（Prompt 版本管理规范见该文件头注释）；
# 本模块不持有任何 Prompt 文本，保证"改 Prompt 必经注册表留痕"。
#
# 模型级联（技术 Spec V2.1 §4）：
#   - judge_adapter（重模型，semantic Prompt v1.2）：CRL/PS/正面回应/诱导 等红线语义字段；
#   - router_adapter（轻模型，extraction Prompt v1.0）：录音/用途/礼貌结束、要素核对动作、
#     报出值抽取、客户挂断等路由/抽取类字段；
#   - 任一通道失败自动降级：该通道字段回退启发式（heuristic 保底），不中断初检；
#   - 未配置级联（router_adapter is None）时：全部字段由单次 semantic 调用产出（V1.x 兼容路径）。

# 路由/抽取类字段（由轻模型 extraction 通道产出；级联关闭时由 semantic 通道产出）
_ROUTER_FIELDS = (
    "recording_notice", "usage_notice", "polite_ending",
    "id_check_initiated", "id_reported_value", "id_reported_turn",
    "phone_check_initiated", "phone_reported_value", "phone_reported_turn",
    "customer_hangup",
)


def _llm_judge(record: CallRecord, adapter: LLMAdapter) -> SemanticJudgment:
    """真实 LLM 后端：单次调用通判多题（技术 Spec 4.2），结果映射回 SemanticJudgment。"""
    dialogue = "\n".join(
        f"turn#{t.turn_id} {'坐席' if t.speaker.value == 'agent' else '客户'}: {t.text}"
        for t in record.turns
    )
    # 取当前生效版本的语义判定 Prompt（版本号随结果日志输出，可追溯）
    spec = get_prompt("semantic")
    user_prompt = spec.user_tmpl.format(
        task_type=record.task_type.value if record.task_type else "未终审",
        dialogue=dialogue,
    )
    raw = adapter.chat_json(spec.system, user_prompt)
    j = SemanticJudgment(channel="llm")
    j.identity_check_present = bool(raw.get("identity_check_present"))
    j.identity_check_turn = raw.get("identity_check_turn")
    j.first_affirm_turn = raw.get("first_affirm_turn")
    j.not_the_customer = bool(raw.get("not_the_customer"))
    j.first_sensitive_turn = raw.get("first_sensitive_turn")
    j.recording_notice = bool(raw.get("recording_notice"))
    j.usage_notice = bool(raw.get("usage_notice"))
    j.polite_ending = bool(raw.get("polite_ending"))
    j.id_check_initiated = bool(raw.get("id_check_initiated"))
    j.phone_check_initiated = bool(raw.get("phone_check_initiated"))
    j.customer_hangup = bool(raw.get("customer_hangup"))
    j.customer_abusive = bool(raw.get("customer_abusive"))
    j.deny_at_id_stage = bool(raw.get("deny_at_id_stage"))
    # 报出值做数字归一化（LLM 可能带回中文/全角数字）
    for k in ("id_reported_value", "phone_reported_value"):
        v = raw.get(k)
        if v:
            d = RE_DIGITS4.findall(normalize_digits(str(v)))
            setattr(j, k, d[0] if d else None)
    # 命中轮列表映射到 (turn, 原话) —— 原话从对应轮文本提取
    turn_map = {t.turn_id: t.text for t in record.turns}
    for key, attr in (("abuse_turns", "abuse_hits"), ("promise_turns", "promise_hits"),
                      ("conclusion_turns", "conclusion_hits"), ("induce_turns", "induce_hits")):
        setattr(j, attr, [(n, turn_map.get(n, "")) for n in raw.get(key, []) if n in turn_map])
    # 泄敏原话
    if j.first_sensitive_turn is not None:
        j.sensitive_quote = turn_map.get(j.first_sensitive_turn, "")
    # 报出值轮次回填
    if j.id_check_initiated and j.id_reported_value:
        j.id_reported_turn = j.id_check_turn  # LLM 不抽轮次时回退到动作轮
    if j.phone_check_initiated and j.phone_reported_value and j.phone_check_turn is None:
        j.phone_check_turn = None
    return j


def _router_judge(record: CallRecord, adapter: LLMAdapter) -> SemanticJudgment:
    """级联轻模型通道：要素抽取与路由类字段（extraction Prompt），供与重模型结果拼接。"""
    dialogue = "\n".join(
        f"turn#{t.turn_id} {'坐席' if t.speaker.value == 'agent' else '客户'}: {t.text}"
        for t in record.turns
    )
    spec = get_prompt("extraction")
    user_prompt = spec.user_tmpl.format(
        task_type=record.task_type.value if record.task_type else "未终审",
        dialogue=dialogue,
    )
    raw = adapter.chat_json(spec.system, user_prompt)
    j = SemanticJudgment(channel="llm(router)")
    # 路由/抽取类字段（其余语义字段保持默认值，由 judge 通道与启发式负责）
    j.recording_notice = bool(raw.get("recording_notice"))
    j.usage_notice = bool(raw.get("usage_notice"))
    j.polite_ending = bool(raw.get("polite_ending"))
    j.id_check_initiated = bool(raw.get("id_check_initiated"))
    j.phone_check_initiated = bool(raw.get("phone_check_initiated"))
    j.customer_hangup = bool(raw.get("customer_hangup"))
    for k in ("id_reported_value", "phone_reported_value"):
        v = raw.get(k)
        if v:
            d = RE_DIGITS4.findall(normalize_digits(str(v)))
            setattr(j, k, d[0] if d else None)
    if j.id_check_initiated and j.id_reported_value:
        j.id_reported_turn = j.id_check_turn
    return j


class SemanticJudger:
    """语义判定器：LLM 优先，失败/未启用时降级到内置启发式（技术 Spec 4.4）。

    模型级联（V2.1）：judge_adapter 为重模型（红线语义），router_adapter 为轻模型
    （路由/要素抽取）；任一通道失败自动降级为启发式，保证规则层始终可运行。

    双通道融合策略（召回优先，对齐产品 Spec「宁可误报、不可漏报」）：
      - LLM 不可用时：直接使用启发式结果（纯规则降级模式）；
      - LLM 可用时：启发式与 LLM 两路结果按字段策略融合——
        · 抑制型字段（判定"存在"会抑制差错命中的：身份确认/录音提醒/用途提醒/礼貌结束）：
          双通道一致认为存在才算存在（任一通道判不存在 → 视为不存在 → 对应规则照常命中），防 LLM 误判导致漏报；
        · 触发型字段（判定"存在"即触发差错的：辱骂/承诺/结论/诱导/第三方/免责场景等）：
          取双通道并集（任一命中即命中），保严重差错召回。
    """

    def __init__(self, adapter: Optional[LLMAdapter] = None,
                 router_adapter: Optional[LLMAdapter] = None):
        self.adapter = adapter
        self.router_adapter = router_adapter

    def judge(self, record: CallRecord) -> SemanticJudgment:
        """执行语义判定。LLM 调用失败时自动降级为启发式，保证规则层始终可运行。"""
        # 启发式后端始终运行（保底通道）
        heuristic = _heuristic_judge(record)
        if self.adapter is None:
            return heuristic
        try:
            # 重模型通道：红线语义（semantic Prompt）
            llm_result = _llm_judge(record, self.adapter)
        except Exception as e:  # noqa: BLE001 —— 降级不中断初检
            print(f"[warn] LLM 判定失败，降级为启发式后端: {e}")
            return heuristic
        # 轻模型通道（级联开启时）：路由/要素抽取（extraction Prompt），失败则该组字段回退启发式
        router_result: Optional[SemanticJudgment] = None
        if self.router_adapter is not None:
            try:
                router_result = _router_judge(record, self.router_adapter)
            except Exception as e:  # noqa: BLE001 —— 级联路由通道失败，字段回退启发式
                print(f"[warn] 级联路由模型调用失败，抽取字段回退启发式: {e}")
        if router_result is not None:
            # 级联拼接：路由/抽取类字段取轻模型结果，其余取重模型结果
            for f in _ROUTER_FIELDS:
                if f.endswith("_turn"):
                    continue  # 轮次定位统一由启发式优先（正则定位精确），在融合层处理
                setattr(llm_result, f, getattr(router_result, f))
            if router_result.id_reported_value and router_result.id_reported_turn is not None:
                llm_result.id_reported_turn = router_result.id_reported_turn
        return _merge_judgments(heuristic, llm_result)


# 融合策略的字段分组
_SUPPRESS_FIELDS = (  # 抑制型字段：双通道一致才算"存在"（防漏报）
    "identity_check_present", "recording_notice", "usage_notice", "polite_ending",
    "id_check_initiated", "phone_check_initiated",
)
_TRIGGER_FIELDS = (  # 触发型字段：任一通道命中即"存在"（保召回）
    "not_the_customer", "customer_hangup", "customer_abusive", "deny_at_id_stage",
)


def _merge_judgments(h: SemanticJudgment, l: SemanticJudgment) -> SemanticJudgment:
    """融合启发式与 LLM 两路判定结果（策略见 SemanticJudger 类注释）。"""
    m = SemanticJudgment(channel="llm+heuristic")

    # —— 抑制型字段：逻辑与（双通道一致才算存在） ——
    for f in _SUPPRESS_FIELDS:
        setattr(m, f, getattr(h, f) and getattr(l, f))

    # —— 触发型字段：逻辑或（任一命中即命中） ——
    for f in _TRIGGER_FIELDS:
        setattr(m, f, getattr(h, f) or getattr(l, f))

    # —— 轮次类字段：启发式有值优先（问句定位更精确），否则取 LLM ——
    m.identity_check_turn = h.identity_check_turn or l.identity_check_turn
    m.third_party_turn = h.third_party_turn or l.third_party_turn

    # —— 首次泄敏轮次：取更早者（敏感时序判定，召回优先） ——
    sens = [t for t in (h.first_sensitive_turn, l.first_sensitive_turn) if t is not None]
    if sens:
        m.first_sensitive_turn = min(sens)
        # 泄敏原话取对应来源通道
        src = h if h.first_sensitive_turn == m.first_sensitive_turn else l
        m.sensitive_quote = src.sensitive_quote

    # —— 首次正面回应轮次：取更晚者（避免误判"提前泄敏"，CRL-004 召回优先） ——
    aff = [t for t in (h.first_affirm_turn, l.first_affirm_turn) if t is not None]
    m.first_affirm_turn = max(aff) if aff else None

    # —— 命中轮列表：按轮次并集去重（触发型，召回优先） ——
    for attr in ("abuse_hits", "promise_hits", "conclusion_hits", "induce_hits"):
        merged: dict = {}
        for turn_id, quote in getattr(h, attr) + getattr(l, attr):
            merged.setdefault(turn_id, quote)  # 同轮以启发式原话优先
        setattr(m, attr, sorted(merged.items()))

    # —— 要素核对动作轮次：启发式优先（正则定位精确） ——
    m.id_check_turn = h.id_check_turn or l.id_check_turn
    m.phone_check_turn = h.phone_check_turn or l.phone_check_turn

    # —— 要素报出值：LLM 抽取优先（对混排转写更稳），兜底启发式 ——
    m.id_reported_value = l.id_reported_value or h.id_reported_value
    m.id_reported_turn = l.id_reported_turn if l.id_reported_value else h.id_reported_turn
    m.phone_reported_value = l.phone_reported_value or h.phone_reported_value
    m.phone_reported_turn = l.phone_reported_turn if l.phone_reported_value else h.phone_reported_turn
    return m


def _dump_judgment(j: SemanticJudgment) -> Dict[str, Any]:
    """调试用：把语义判定结果转可读 dict（日志/排错）。"""
    return json.dumps(j.__dict__, ensure_ascii=False, default=str)

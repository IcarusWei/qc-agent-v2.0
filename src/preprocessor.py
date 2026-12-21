# -*- coding: utf-8 -*-
"""
preprocessor.py —— Pipeline [1] 预处理与有效性判定。
命中"无效录音"（免责第 3 条：音频损坏/全程静音/无有效对话）时标记 invalid_sample=true，
后续规则层短路退出、不予判定、不并入差错统计。

技术口径（技术 Spec 2.1 [1]）：
  - 转写文本中的噪声标记（如 [杂音]、[听不清]、[断线]）是 ASR 对音频故障的显式标注；
  - 剔除噪声标记与标点后，若有效文本总量过低且所有轮次均含噪声标记，判无效样本。
"""
from __future__ import annotations

import re

from src.schemas import CallRecord

# 常见音频故障/静音类噪声标记（ASR 显式标注）
_NOISE_MARKER = re.compile(r"[［\[]\s*(杂音|听不清|电流声|断线|静音|噪音|无法辨认|无声|无声段)[］\]]")
# 剔除噪声标记与标点后剩余的"有效字符"（中文/字母/数字）
_EFFECTIVE_CHAR = re.compile(r"[\u4e00-\u9fa5a-zA-Z0-9]")


def is_invalid_sample(record: CallRecord) -> bool:
    """判定是否为无效样本（免责第 3 条：录音故障、音频无法听清）。

    判定条件（保守，宁漏判无效、不误杀正常通话）：
      所有轮次均含噪声标记，且全部轮次剔除噪声与标点后的有效字符总量 < 10。
    """
    turns = record.turns
    if not turns:
        # 无任何对话轮次：无有效对话，判无效
        return True
    # 每一轮都出现噪声标记，说明整段录音不可用
    all_turns_noisy = all(_NOISE_MARKER.search(t.text) for t in turns)
    if not all_turns_noisy:
        return False
    # 统计剔除噪声标记后的有效字符总量
    effective_chars = sum(
        len(_EFFECTIVE_CHAR.findall(_NOISE_MARKER.sub("", t.text))) for t in turns
    )
    # 有效内容极少（< 10 字符）→ 全程静音/无有效对话，判无效样本
    return effective_chars < 10

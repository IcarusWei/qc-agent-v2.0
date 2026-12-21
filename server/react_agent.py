# -*- coding: utf-8 -*-
"""
react_agent.py —— ReAct 报告引擎（技术 Spec V2.0 第 5 章）。

ReAct = Reasoning + Acting：LLM 通过 Thought → Action（只读工具调用）→ Observation
循环自主取数，最终产出面向业务人员的质检报告（Markdown）。

设计要点（对齐 Spec 5.2）：
  1. 工具全部只读——Agent 只能查询质检结果，不能写，天然规避误操作；
  2. 事实与推理分离——报告中所有数字/call_id/规则编号必须来自工具 Observation，
     推断性结论须用“建议/可能”等措辞显式标注；
  3. 全轨迹留痕——每步 Thought/Action/Observation 记入 trace，页面可展开审计；
  4. 最大步数限制（默认 8 步）防死循环；LLM 失败由调用方降级提示（不影响质检结果页）。

两种模式：
  - batch：批次综合报告（差错分布 → 重点通话点评 → 共性问题归因 → 改进建议）
  - call：单通业务解读（≤300 字，findings 作为先验注入，工具仅补充查证）
"""
from __future__ import annotations

import json
from typing import Any, Dict, Generator, List, Optional

from src.schemas import CallRecord, InspectionReport
from src.prompts import get_prompt, active_versions
from server.rules_catalog import rule_brief, RULES_BY_ID

# —— OpenAI function calling 工具定义（全部只读查询工具） ——
TOOLS_SCHEMA = [
    {"type": "function", "function": {
        "name": "get_batch_metrics",
        "description": "获取本批次质检统计：通话总数、各风险等级数量、必审数量、无效样本数。",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "get_rule_distribution",
        "description": "获取差错规则分布：每条被命中规则的次数、等级与业务名称（按频次排序）。",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "get_worst_calls",
        "description": "获取最需要关注的通话列表（必审/高风险优先）。",
        "parameters": {"type": "object", "properties": {
            "n": {"type": "integer", "description": "返回条数，默认 5", "default": 5}},
        },
    }},
    {"type": "function", "function": {
        "name": "get_call_detail",
        "description": "获取指定通话的质检结论：风险等级、必审标记、每条命中的规则/等级/证据原话/命中轮次/免责标记。",
        "parameters": {"type": "object", "required": ["call_id"], "properties": {
            "call_id": {"type": "string", "description": "通话编号，如 TEST-001"}},
        },
    }},
    {"type": "function", "function": {
        "name": "get_dialogue",
        "description": "获取指定通话的对话原文（坐席/客户逐轮），用于引用业务话术上下文。",
        "parameters": {"type": "object", "required": ["call_id"], "properties": {
            "call_id": {"type": "string", "description": "通话编号"}},
        },
    }},
]

# Prompt 一律从 src/prompts.py 版本注册表获取（react_batch / react_call 组件）；
# 本模块不持有任何 Prompt 文本，改 Prompt 必经注册表留痕并可回滚。


class ReActAgent:
    """ReAct 报告代理：持有本批次初检结果，向 LLM 开放 5 个只读查询工具。"""

    def __init__(self, adapter, reports: List[InspectionReport],
                 records: List[CallRecord], max_steps: int = 8):
        self.adapter = adapter          # LLMAdapter（src/llm_adapter.py，含 chat 方法）
        self.reports = reports
        self.records = {r.call_id: r for r in records}
        self.max_steps = max_steps
        # 工具名 → 本地实现 的映射（全部只读）
        self._tools = {
            "get_batch_metrics": self._t_batch_metrics,
            "get_rule_distribution": self._t_rule_distribution,
            "get_worst_calls": self._t_worst_calls,
            "get_call_detail": self._t_call_detail,
            "get_dialogue": self._t_dialogue,
        }

    # ==================== 工具实现（数据来源 = 已有初检结果，无任何写操作） ====================

    def _t_batch_metrics(self, **_) -> Dict[str, Any]:
        """批次统计：总数 / 各风险等级数量 / 必审数 / 无效样本数。"""
        risk = {"high": 0, "medium": 0, "pass": 0, "n/a": 0}
        for r in self.reports:
            risk[r.call_risk_level] = risk.get(r.call_risk_level, 0) + 1
        return {
            "total": len(self.reports),
            "risk_level_counts": risk,
            "must_review_count": sum(1 for r in self.reports if r.must_review),
            "invalid_sample_count": sum(1 for r in self.reports if r.invalid_sample),
        }

    def _t_rule_distribution(self, **_) -> List[Dict[str, Any]]:
        """差错规则分布（仅统计未免责的有效命中），按频次降序。"""
        dist: Dict[str, Dict[str, Any]] = {}
        for rep in self.reports:
            for f in rep.findings:
                if f.exemption_applied:
                    continue  # 免责命中不计入差错分布
                d = dist.setdefault(f.rule_id, {
                    "rule_id": f.rule_id, "name": rule_brief(f.rule_id),
                    "severity": f.severity, "count": 0})
                d["count"] += 1
        return sorted(dist.values(), key=lambda x: -x["count"])

    def _t_worst_calls(self, n: int = 5, **_) -> List[Dict[str, Any]]:
        """重点通话：必审优先，其次高风险，返回前 n 条概要。"""
        order = {"high": 0, "medium": 1, "pass": 2, "n/a": 3}
        worst = sorted(self.reports, key=lambda r: (
            not r.must_review, order.get(r.call_risk_level, 9)))[: int(n)]
        return [{
            "call_id": r.call_id, "risk_level": r.call_risk_level,
            "must_review": r.must_review,
            "rules": [f.rule_id for f in r.findings if not f.exemption_applied],
            "exempted_rules": [f.rule_id for f in r.findings if f.exemption_applied],
        } for r in worst]

    def _t_call_detail(self, call_id: str = "", **_) -> Dict[str, Any]:
        """单通质检结论明细（含证据原话与命中轮次）。"""
        rep = next((r for r in self.reports if r.call_id == call_id), None)
        if rep is None:
            return {"error": f"未找到通话 {call_id}"}
        return {
            "call_id": rep.call_id, "risk_level": rep.call_risk_level,
            "must_review": rep.must_review, "invalid_sample": rep.invalid_sample,
            "findings": [{
                "rule": rule_brief(f.rule_id), "severity": f.severity,
                "evidence": f.evidence_quote, "turn": f.matched_turn_id,
                "exemption_applied": f.exemption_applied,
                "exemption_basis": f.exemption_basis,
                "reported_value": f.reported_value, "system_value": f.system_value,
                "value_match": f.value_match,
            } for f in rep.findings],
        }

    def _t_dialogue(self, call_id: str = "", **_) -> Any:
        """单通对话原文（坐席/客户逐轮）。"""
        rec = self.records.get(call_id)
        if rec is None:
            return {"error": f"未找到通话 {call_id}"}
        turns = [{"turn": t.turn_id, "speaker": t.speaker.value, "text": t.text}
                 for t in rec.turns]
        return {"call_id": call_id, "task_type": rec.task_type,
                "baseline": rec.system_reference.model_dump(
                    exclude_none=True) if rec.system_reference else None,
                "dialogue": turns}

    # ==================== ReAct 主循环（生成器：逐步 yield SSE 事件） ====================

    def _execute_tool(self, name: str, arguments: Dict[str, Any]) -> Any:
        """执行工具调用；入参异常时把错误作为 Observation 返回，让 LLM 自行纠正。"""
        try:
            return self._tools[name](**arguments)
        except Exception as e:  # noqa: BLE001 —— 工具报错也作为观察反馈，不中断循环
            return {"error": f"工具执行出错: {e}"}

    def run(self, mode: str, call_id: Optional[str] = None
            ) -> Generator[Dict[str, Any], None, None]:
        """执行 ReAct 循环，逐步 yield 事件：
        {"type": "action", ...} → {"type": "observation", ...} → {"type": "final", "markdown": ...}
        最终事件附带完整 trace（技术 Spec V2.0 5.3 审计要求）。"""
        # 组装初始消息：system + 任务指令（Prompt 从注册表取当前生效版本）
        spec = get_prompt("react_batch" if mode == "batch" else "react_call")
        messages: List[Dict[str, Any]] = [{"role": "system", "content": spec.system}]
        if mode == "batch":
            task = ("请对本批次全部通话的质检结果生成批次分析报告。"
                    "先调用工具了解整体统计与规则分布，再深入重点通话，最后输出报告。")
        else:
            rep = next((r for r in self.reports if r.call_id == call_id), None)
            if rep is None:
                yield {"type": "error", "message": f"未找到通话 {call_id}"}
                return
            # 单通模式：findings 结构化数据作为先验注入（Spec 5.2）
            task = (f"请生成通话 {call_id} 的业务解读。机器质检结论如下：\n"
                    + json.dumps(self._t_call_detail(call_id=call_id),
                                 ensure_ascii=False, indent=2)
                    + "\n如需核对上下文可调用工具查询对话原文。")
        messages.append({"role": "user", "content": task})

        # trace 盖版本戳：报告可追溯生成时的 Prompt 版本（Prompt 版本管理规范）
        trace: List[Dict[str, Any]] = [{
            "step": 0, "type": "meta",
            "prompt_component": "react_batch" if mode == "batch" else "react_call",
            "prompt_version": spec.version,
            "all_active_versions": active_versions(),
        }]
        for step in range(1, self.max_steps + 1):
            msg = self.adapter.chat(messages, tools=TOOLS_SCHEMA)
            tool_calls = getattr(msg, "tool_calls", None)
            if not tool_calls:
                # 无工具调用 → LLM 认为信息足够，输出最终报告
                markdown = msg.content or ""
                trace.append({"step": step, "type": "final",
                              "content": markdown[:200] + "..."})
                yield {"type": "final", "markdown": markdown, "trace": trace}
                return
            # —— Action：逐个执行工具调用 ——
            messages.append({"role": "assistant", "tool_calls":
                             [tc.model_dump() for tc in tool_calls]})
            for tc in tool_calls:
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                yield {"type": "action", "step": step, "tool": tc.function.name,
                       "args": args}
                result = self._execute_tool(tc.function.name, args)
                obs = json.dumps(result, ensure_ascii=False)
                # Observation 追加到轨迹（过长截断，防上下文膨胀）
                messages.append({"role": "tool", "tool_call_id": tc.id,
                                 "content": obs[:4000]})
                trace.append({"step": step, "type": "action",
                              "tool": tc.function.name, "args": args,
                              "observation": obs[:4000]})
                yield {"type": "observation", "step": step,
                       "summary": obs[:300]}
        # 达到最大步数仍未收敛：强制要求收尾输出
        messages.append({"role": "user",
                         "content": "已达到查询步数上限，请立即基于已有信息输出最终报告。"})
        msg = self.adapter.chat(messages)
        yield {"type": "final", "markdown": msg.content or "",
               "trace": trace}

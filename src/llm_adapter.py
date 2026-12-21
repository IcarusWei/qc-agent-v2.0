# -*- coding: utf-8 -*-
"""
llm_adapter.py —— Pipeline [3] LLM 语义判定层的可替换适配器。
通过 OpenAI 兼容接口调用任意供应商（GLM / DeepSeek / 本地 vLLM 等），
仅通过 config.yaml 的 base_url / model / api_key 切换，不改代码（技术 Spec 4.1）。

V2.1 增强（技术 Spec V2.1 §4）：
  - role 参数支持模型级联（router=轻模型路由/要素抽取；judge=重模型红线语义）；
  - Prompt Caching：术语表+规则上下文构成稳定前缀（system prompt 跨调用不变），
    叠加响应级缓存（同输入指纹直接复用本地结果，零 Token 消耗），命中缓存降成本；
  - 缓存命中统计（cache_hits / cache_misses）供可观测层读取。
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, Optional

from openai import OpenAI


class LLMAdapter:
    """OpenAI 兼容接口适配器（供应商可替换层）。

    密钥安全设计：API Key 一律从环境变量 QC_LLM_API_KEY 读取，
    配置文件中不存储密钥，避免上传 GitHub 时泄露。
    role：级联角色标记（"router" 轻模型 / "judge" 重模型），仅用于日志与缓存统计分组。
    prompt_cache：响应级缓存开关——相同 (model, system, user) 指纹的调用直接复用
    本地缓存结果，不重复请求 LLM（技术 Spec V2.1 §4 Prompt Caching 的 Demo 实现）。
    """

    def __init__(self, base_url: str, model: str,
                 timeout: int = 60, max_retries: int = 2,
                 role: str = "judge", prompt_cache: bool = False):
        # 密钥只从环境变量读取（配置文件不落盘密钥，防泄露）：
        # 优先 QC_LLM_API_KEY；未设置时兜底读取 OPENAI_API_KEY（OpenAI 兼容服务常用约定）
        key = (os.environ.get("QC_LLM_API_KEY")
               or os.environ.get("OPENAI_API_KEY") or "")
        if not key:
            # 未配置密钥时抛错，由调用方降级为启发式后端，不静默失败
            raise RuntimeError(
                "未配置环境变量 QC_LLM_API_KEY（或 OPENAI_API_KEY），无法启用 LLM 后端"
            )
        self.model = model
        self.role = role
        self.max_retries = max_retries
        self.prompt_cache_enabled = prompt_cache
        self._cache: Dict[str, Any] = {}    # 响应级缓存：指纹 → 解析后的 JSON
        self.cache_hits = 0                  # 缓存命中计数（可观测）
        self.cache_misses = 0               # 缓存未命中计数
        # 创建 OpenAI 兼容客户端；base_url 指向任意兼容服务
        self.client = OpenAI(base_url=base_url, api_key=key, timeout=timeout)

    # —— Prompt Caching：指纹 = 模型 + system + user（稳定前缀优先，同输入必同指纹）——
    def _fingerprint(self, system_prompt: str, user_prompt: str) -> str:
        raw = f"{self.model}\n{system_prompt}\n{user_prompt}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def chat_json(self, system_prompt: str, user_prompt: str) -> Dict[str, Any]:
        """调用 LLM 并解析为 JSON；失败重试 max_retries 次后抛出异常（由调用方降级）。

        prompt_cache 开启时：同指纹调用直接返回缓存结果（零 Token 消耗）。
        """
        # 响应级缓存命中：直接复用（Prompt Caching 命中降 Token）
        if self.prompt_cache_enabled:
            fp = self._fingerprint(system_prompt, user_prompt)
            if fp in self._cache:
                self.cache_hits += 1
                return self._cache[fp]
            self.cache_misses += 1
        last_err: Optional[Exception] = None
        for _ in range(self.max_retries + 1):
            try:
                resp = self.client.chat.completions.create(
                    model=self.model,
                    # 要求只输出 JSON（服务端支持则强制，不支持时以提示词约束兜底）
                    # system 作为稳定前缀放在首位（供应商上下文缓存按前缀命中）
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0,  # 质检判定需要确定性输出，温度置 0
                    response_format={"type": "json_object"},
                )
                content = resp.choices[0].message.content or ""
                parsed = json.loads(content)
                if self.prompt_cache_enabled:
                    # 写入响应级缓存，供同输入后续调用复用
                    self._cache[fp] = parsed
                return parsed
            except Exception as e:  # noqa: BLE001 —— 网络/解析失败统一走重试与降级
                last_err = e
        raise RuntimeError(f"LLM 调用失败（已重试 {self.max_retries} 次）: {last_err}")

    def chat(self, messages: list, tools: Optional[list] = None) -> Any:
        """带工具（function calling）的对话调用（ReAct 报告引擎使用，技术 Spec V2.1 §8.2）。

        与 chat_json 的区别：不强制 JSON 输出，支持 tool_calls 返回；返回原始 message 对象。
        """
        last_err: Optional[Exception] = None
        for _ in range(self.max_retries + 1):
            try:
                kwargs: Dict[str, Any] = {
                    "model": self.model,
                    "messages": messages,
                    "temperature": 0,  # 报告取数推理同样需要确定性
                }
                if tools:  # 仅在传入工具时启用 function calling
                    kwargs["tools"] = tools
                resp = self.client.chat.completions.create(**kwargs)
                return resp.choices[0].message
            except Exception as e:  # noqa: BLE001 —— 统一重试后抛出，由调用方处理
                last_err = e
        raise RuntimeError(f"LLM 调用失败（已重试 {self.max_retries} 次）: {last_err}")

    def cache_stats(self) -> Dict[str, Any]:
        """缓存命中统计（可观测层 / 指标埋点读取）。"""
        return {"role": self.role, "model": self.model,
                "enabled": self.prompt_cache_enabled,
                "hits": self.cache_hits, "misses": self.cache_misses}


def build_llm_adapter(llm_cfg: Dict[str, Any],
                     role: str = "judge") -> Optional[LLMAdapter]:
    """按配置构建适配器；llm.enabled=false 时返回 None（走纯规则降级模式）。

    role="router" 时取级联配置的轻模型（路由/要素抽取），未配置级联则与 judge 共用主模型。
    密钥缺失时同样返回 None 并提示（语义判定自动降级为启发式后端，不中断初检）。
    """
    if not llm_cfg.get("enabled", False):
        return None
    cascade = llm_cfg.get("cascade", {}) or {}
    # 级联开启时按角色取模型；否则两个角色共用主模型（级联演示不影响可用性）
    model = llm_cfg.get("model", "")
    if role == "router" and cascade.get("enabled"):
        model = cascade.get("router_model", model)
    elif role == "judge" and cascade.get("enabled"):
        model = cascade.get("judge_model", model)
    try:
        return LLMAdapter(
            base_url=llm_cfg.get("base_url", ""),
            model=model,
            timeout=int(llm_cfg.get("timeout", 60)),
            max_retries=int(llm_cfg.get("max_retries", 2)),
            role=role,
            prompt_cache=bool(llm_cfg.get("prompt_cache", False)),
        )
    except RuntimeError as e:
        print(f"[warn] {e}，语义判定降级为启发式后端")
        return None

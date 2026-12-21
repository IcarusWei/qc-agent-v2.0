# -*- coding: utf-8 -*-
"""
workflow/sampler.py —— 50% 分层抽检算法（产品 Spec V2.0 附录 A，确定性分层随机）。

算法（配置项 config.yaml:sampling）：
  1. hash = md5(salt + call_id) 取前 4 字节按 big-endian 转 int；
  2. 入样判据：int mod 10000 < ratio * 10000（默认 5000 → 50%）；
  3. 确定性：同一 (salt, call_id) 恒得同一结果——留档盐值即可复现复盘（审计要求）；
  4. 分层：hash 只依赖 call_id，与班次无关 → 各班次/各层入样率同为 50%（分层即天然成立）；
  5. 兜底：合格池全日无一命中时由 15:00 任务补抽 1 通（见 tasks/report_gen.py 调
     ensure_qualified_pool_minimum），保证「合格样本也进人工视野」。

抽检命中仅写 qc_call.sampled_review=true（不改 must_review 语义，产品 V1.9 独立字段）。
"""
from __future__ import annotations

import hashlib
import struct
from typing import Dict

import yaml
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


def _load_sampling_cfg() -> Dict:
    """读取 config.yaml:sampling 段（盐值/比例/哈希方式均为配置项）。"""
    cfg_path = _ROOT / "config.yaml"
    if not cfg_path.exists():
        return {}
    with open(cfg_path, "r", encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("sampling", {}) or {}


def is_in_sample(call_id: str, sampling_cfg: Dict | None = None) -> bool:
    """确定性入样判定：md5-first4-be(call_id+salt) mod 10000 < ratio*10000。"""
    cfg = sampling_cfg or _load_sampling_cfg()
    salt = str(cfg.get("salt", ""))
    ratio = float(cfg.get("ratio", 0.5))
    digest = hashlib.md5(f"{salt}{call_id}".encode("utf-8")).digest()
    value = struct.unpack(">I", digest[:4])[0]  # 前 4 字节 big-endian → int
    return value % 10000 < int(ratio * 10000)


def apply_sampling(call_id: str, qualified: bool,
                   sampling_cfg: Dict | None = None) -> bool:
    """仅对合格通话抽检（不合格通话 must_review 必审已覆盖人工复核）。

    返回 sampled_review 标记：合格且入样 → True；否则 False。
    """
    return qualified and is_in_sample(call_id, sampling_cfg)

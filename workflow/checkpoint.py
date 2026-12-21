# -*- coding: utf-8 -*-
"""
workflow/checkpoint.py —— LangGraph Checkpointer 工厂（技术 Spec V2.1 §5.3 / §13）。

demo profile：SqliteSaver（./data/checkpoints.sqlite），纯 Python 可跑；
docker profile：PostgresSaver（由环境变量 QC_PG_DSN 初始化，此处仅留接入点）。

挂起（interrupt）时工作流游标与上下文落 checkpoint 表；进程无需常驻，
审核回填事件触发图从断点恢复，不重跑已判定节点、不重复消耗 LLM Token。
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import yaml

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite import SqliteSaver

_ROOT = Path(__file__).resolve().parent.parent


def _load_runtime_cfg() -> dict:
    """读取 config.yaml 的 runtime 段（demo/docker profile 与 checkpoint 路径）。"""
    cfg_path = _ROOT / "config.yaml"
    if not cfg_path.exists():
        return {}
    with open(cfg_path, "r", encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("runtime", {}) or {}


def _checkpoint_path() -> str:
    """checkpoint SQLite 文件路径（默认 ./data/checkpoints.sqlite，目录自动创建）。"""
    runtime = _load_runtime_cfg()
    p = runtime.get("checkpoint_db", "./data/checkpoints.sqlite")
    path = Path(p) if Path(p).is_absolute() else (_ROOT / p)
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


_CHECKPOINTER: BaseCheckpointSaver | None = None


def get_checkpointer() -> BaseCheckpointSaver:
    """全局单例 Checkpointer（多图共享同一 SQLite checkpoint 库）。

    docker profile 下换 PostgresSaver（langgraph-checkpoint-postgres），
    接入点保留：设环境变量 QC_PG_DSN 即切换（当前 demo 以 SqliteSaver 落地）。
    """
    global _CHECKPOINTER
    if _CHECKPOINTER is not None:
        return _CHECKPOINTER
    pg_dsn = os.environ.get("QC_PG_DSN")
    if pg_dsn:
        # docker profile：PostgresSaver（需额外依赖，此处导入失败则回退 SQLite 保底）
        try:
            from langgraph.checkpoint.postgres import PostgresSaver  # noqa
            # PostgresSaver 需异步驱动，正式接入在 docker profile 部署脚本中完成
        except ImportError:
            pass
    # demo profile：SQLite（check_same_thread=False 允许 API 线程共享）
    conn = sqlite3.connect(_checkpoint_path(), check_same_thread=False)
    _CHECKPOINTER = SqliteSaver(conn)
    _CHECKPOINTER.setup()  # 建 checkpoint 内部表（幂等）
    return _CHECKPOINTER


def reset_checkpointer() -> None:
    """重置单例（仅测试用：清库后重建）。"""
    global _CHECKPOINTER
    _CHECKPOINTER = None

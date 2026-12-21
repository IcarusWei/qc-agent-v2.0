# -*- coding: utf-8 -*-
"""
tasks/inspection.py —— 单通削峰入队与消费（技术 Spec V2.1 §7.1）。

批量通话入库后，每通投一条 Celery 任务到 inspection 队列；多 Worker 并发消费，
支持每日数千通削峰。单通任务链路：入图（node2 判定→route3→node4 挂起/直通）。
"""
from __future__ import annotations

from typing import Any, Dict

from tasks.celery_app import app


@app.task(name="tasks.inspection.inspect_call", bind=True, max_retries=2)
def inspect_call(self, payload: Dict[str, Any]) -> Dict[str, Any]:
    """单通质检任务：驱动单通 LangGraph 图（node2 → route3 → node4/直通）。

    图内 interrupt（等待终审/复核挂起）不抛出——游标落 checkpoint，进程可释放，
    回填事件触发恢复（§5.3 断点续跑、Token 不重复消耗）。
    """
    from workflow import graph as graphs
    result = graphs.start_call(payload)
    # 只回传游标摘要（findings 真值已落库，不随任务结果回传大对象）
    if isinstance(result, dict):
        return {k: result.get(k) for k in ("call_id", "stage", "must_review",
                                          "sampled_review", "error")}
    return {"stage": str(result)}


def enqueue_inspection(payload: Dict[str, Any]) -> Any:
    """削峰入队入口：demo（eager）同步执行；docker 投 Redis 由 Worker 消费。"""
    return inspect_call.delay(payload)

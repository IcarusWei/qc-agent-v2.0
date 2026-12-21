# -*- coding: utf-8 -*-
"""
tasks/celery_app.py —— Celery 应用（技术 Spec V2.1 §7）。

demo profile：task_always_eager=True（同步执行，纯 Python 可跑，无 Redis 依赖）；
docker profile：Redis Broker + Worker/Beat 正式编排（环境变量 QC_CELERY_BROKER 注入）。

队列划分（§7.1）：
  - inspection：单通削峰入队（每通一条）；
  - schedule：15:00 报告生成 / 17:00 批量发布 / 每日归档（Beat 投递）。
"""
from __future__ import annotations

import os

from celery import Celery

_BROKER = os.environ.get("QC_CELERY_BROKER", "memory://")
_BACKEND = os.environ.get("QC_CELERY_BACKEND", "cache+memory://")
_IS_DEMO = not os.environ.get("QC_CELERY_BROKER")  # 未配置 Redis 即 demo profile

app = Celery(
    "qc_agent",
    broker=_BROKER,
    backend=_BACKEND,
    include=["tasks.inspection", "tasks.report_gen", "tasks.publish"],
)

app.conf.update(
    # demo：eager 同步执行（入队即执行，进程内闭环）；docker 由 compose 起 worker 消费
    task_always_eager=_IS_DEMO,
    task_eager_propagates=True,
    task_default_queue="inspection",   # 默认队列=单通削峰队列
    task_routes={
        "tasks.report_gen.generate_daily_reports": {"queue": "schedule"},
        "tasks.publish.publish_ready_batches": {"queue": "schedule"},
        "tasks.publish.archive_expired_calls": {"queue": "schedule"},
    },
    broker_connection_retry_on_startup=True,
    timezone="Asia/Shanghai",
    enable_utc=False,
)

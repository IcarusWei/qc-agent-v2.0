# -*- coding: utf-8 -*-
"""
tasks/scheduler.py —— 进程内 Beat 模拟器（demo profile，技术 Spec V2.1 §13）。

demo 无独立 Worker/Beat 进程：以守护线程按 config.yaml:schedule 的时刻表触发
  - 15:00 报告生成（tasks.report_gen）
  - 17:00 批量发布（tasks.publish，任务内查工作日历决定发布或顺延，修 P0-4）
  - 00:30 每日归档（申诉时限届满）
每任务每日只触发一次（内存去重表）；docker profile 由真实 Celery Beat 接管
（compose 中 `celery -A tasks.celery_app beat`），本模块仅在 demo 启用。
"""
from __future__ import annotations

import threading
import time
from datetime import date, datetime

import yaml
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

_FIRED: set = set()          # 当日已触发任务键（YYYYMMDD:task）
_LOCK = threading.Lock()
_STOP = threading.Event()


def _load_schedule() -> dict:
    cfg_path = _ROOT / "config.yaml"
    if not cfg_path.exists():
        return {}
    with open(cfg_path, "r", encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("schedule", {}) or {}


def _cron_hour_minute(cron: str):
    """解析 '0 15 * * *' 形态 cron（本模拟器仅支持每日固定时刻，足够 demo）。"""
    parts = cron.split()
    minute, hour = int(parts[0]), int(parts[1])
    return hour, minute


def _tick() -> None:
    """单次轮询：到点即触发对应任务（eager Celery 同步执行）。"""
    sched = _load_schedule()
    jobs = [
        ("report_gen", sched.get("report_generate", "0 15 * * *"),
         "tasks.report_gen.generate_daily_reports"),
        ("batch_publish", sched.get("batch_publish", "0 17 * * *"),
         "tasks.publish.publish_ready_batches_task"),
    ]
    now = datetime.now()
    key_date = now.strftime("%Y%m%d")
    for name, cron, task_name in jobs:
        try:
            hour, minute = _cron_hour_minute(cron)
        except (ValueError, IndexError):
            continue  # cron 配置异常时跳过该任务（不致线程崩溃）
        due = now.hour == hour and now.minute >= minute
        key = f"{key_date}:{name}"
        with _LOCK:
            if due and key not in _FIRED:
                _FIRED.add(key)
                fired = True
            else:
                fired = False
        if fired:
            _fire(name)
    # 每日归档 00:30（固定，不配置化）
    key = f"{key_date}:archive"
    with _LOCK:
        if now.hour == 0 and now.minute >= 30 and key not in _FIRED:
            _FIRED.add(key)
            fired = True
        else:
            fired = False
    if fired:
        _fire("archive")


def _fire(job: str) -> None:
    """触发任务（demo：直接函数调用同步执行；docker 由真实 Worker 消费）。"""
    from tasks.report_gen import generate_daily_reports
    from tasks.publish import publish_ready_batches, archive_expired_calls
    fn = {
        "report_gen": generate_daily_reports,
        "batch_publish": publish_ready_batches,
        "archive": archive_expired_calls,
    }.get(job)
    if fn is None:
        return
    try:
        fn()
        print(f"[scheduler] fired {job}")
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] fire {job} failed: {e}")


def _loop(interval: int = 30) -> None:
    """轮询主循环（默认 30 秒一拍）。"""
    while not _STOP.is_set():
        try:
            _tick()
        except Exception as e:  # noqa: BLE001
            print(f"[scheduler] tick error: {e}")
        _STOP.wait(interval)


def start_scheduler(daemon: bool = True) -> threading.Thread:
    """启动模拟 Beat 线程（FastAPI demo 启动事件中调用；已启动则幂等返回）。"""
    global _THREAD
    if _THREAD is not None and _THREAD.is_alive():
        return _THREAD
    _FIRED.clear()
    _STOP.clear()
    _THREAD = threading.Thread(target=_loop, name="beat-simulator", daemon=daemon)
    _THREAD.start()
    return _THREAD


def stop_scheduler() -> None:
    _STOP.set()


_THREAD: threading.Thread | None = None


def trigger_now(job: str) -> dict:
    """手动触发（demo 调试/API 入口）：report_gen / batch_publish / archive。

    demo 直接函数调用（同步返回结果）；docker profile 改投 Celery 队列由 Beat/Worker 执行。
    """
    from tasks.report_gen import generate_daily_reports
    from tasks.publish import publish_ready_batches, archive_expired_calls
    mapping = {
        "report_gen": generate_daily_reports,
        "batch_publish": publish_ready_batches,
        "archive": archive_expired_calls,
    }
    if job not in mapping:
        raise ValueError(f"未知任务：{job}")
    result = mapping[job]()
    return {"job": job, "result": result}

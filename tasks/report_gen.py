# -*- coding: utf-8 -*-
"""
tasks/report_gen.py —— 15:00 报告生成任务（技术 Spec V2.1 §7.2）。

链路：兜底抽检校验 → 节点⑤ 三段式装配（draft 落库）→ 启动节点⑥ 发布审核（interrupt
挂起，可跨天/含非工作日，人工 approve/reject 驱动循环）。
"""
from __future__ import annotations

from typing import Dict

from tasks.celery_app import app


@app.task(name="tasks.report_gen.generate_daily_reports")
def generate_daily_reports(publish_date: str | None = None) -> Dict:
    """15:00 定时：装配当日日批 draft + 进节点⑥ 人工审核。

    含兜底抽检（产品附录 A）：合格池当日无一命中抽检时补抽 1 通（保证合格样本
    也进人工视野），补抽通话标记 sampled_review=true 并恢复其单通图 node4 挂起。
    """
    from datetime import date
    from workflow import graph as graphs
    from workflow.sampler import _load_sampling_cfg, is_in_sample
    from db import QcCall, session_scope
    from db.models import REPORT_IN_REVIEW

    publish_date = publish_date or date.today().isoformat()

    # —— 兜底：合格池无一抽检命中 → 补抽 1 通（确定性取 hash 最小的合格通话）——
    with session_scope() as s:
        passed = s.query(QcCall).filter(
            QcCall.state == "passed", QcCall.sampled_review.is_(False)).all()
        sampled_any = s.query(QcCall).filter(
            QcCall.sampled_review.is_(True)).count() > 0
        top_up = None
        if passed and not sampled_any:
            import hashlib
            top_up = min(passed, key=lambda c: hashlib.md5(
                str(_load_sampling_cfg().get("salt", "") + c.call_id).encode()).digest())
            top_up.sampled_review = True
            top_up.state = "reviewed"  # 补抽入待审（node4 视角：sampled 命中即必审）

    # —— 节点⑤⑥：装配 draft → 挂起等待发布审核 ——
    result = graphs.start_batch_review(publish_date)
    return {"publish_date": publish_date,
            "draft_batch_id": result.get("publish_batch_id") if isinstance(result, dict) else None,
            "stage": result.get("stage") if isinstance(result, dict) else str(result),
            "top_up_call": top_up.call_id if top_up is not None else None}

# -*- coding: utf-8 -*-
"""
tasks/publish.py —— 17:00 批量发布 + 发布批次号 + is_current 切换 + 到期归档
（技术 Spec V2.1 §6.3/§6.4/§7.2）。

发布链路（修 P0-4：cron 每天触发，任务内查工作日历决定发布或顺延）：
  1. 非工作日 → 本轮不发布（ready_to_publish 保持缓冲，顺延至下一工作日；
     顺延批次以实际发布日编批次号，§6.4）；
  2. 工作日 → 对每份 ready_to_publish 批次：编正式批次号（常规 PUB-{YYYYMMDD}-{NN} /
     更正 PUB-{YYYYMMDD}-CORR-{NN}，两序列互不占用，修 P1-10；同发布日手动与自动
     共用序号序列）→ 占位 DRAFT 行替换为正式批次行并置 published；
  3. 常规批次：v0 结论挂 source_batch_id（v0 本就 is_current=true，首发即对外）；
  4. 更正批次：先置 v+1 结论 source_batch_id → published 落库后原子切换 is_current
     （切换与旧版本置 false 同一事务，修 P0-1，见 db.switch_current_conclusion）；
  5. 发布后按申诉时限归档（appeal_window_days，自然日）。

对外隔离：发布前 draft/in_review/ready_to_publish 仅内部可见；
published & is_current 才进对外视图 v_published_current_conclusion。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

import db
from db import QcAppeal, QcBatchReport, QcCall, QcCallConclusion, session_scope
from db.models import (
    APPEAL_PENDING, ARCHIVE_NO_APPEAL, ARCHIVE_NONE, REPORT_PUBLISHED, REPORT_READY,
)
from tasks.celery_app import app
from tasks.workdays import is_workday


def _seq_suffix(today: str, correction: bool) -> str:
    """当日序号（两位）：统计当日已发布批次数 +1。

    常规与更正序列分开（修 P1-10）；同发布日手动与自动共用同一序列（§6.4）。
    """
    with session_scope() as s:
        like = f"PUB-{today}-%"
        rows = s.query(QcBatchReport.publish_batch_id).filter(
            QcBatchReport.publish_batch_id.like(like)).all()
    if correction:
        # 更正序列：PUB-{YYYYMMDD}-CORR-{NN}
        n = sum(1 for (bid,) in rows if "-CORR-" in bid)
    else:
        # 常规序列：PUB-{YYYYMMDD}-{NN}（排除 CORR）
        n = sum(1 for (bid,) in rows if "-CORR-" not in bid)
    return f"{n + 1:02d}"


def publish_batch(draft_batch_id: str, today: str | None = None,
                  force: bool = False) -> Dict:
    """发布单份 ready_to_publish 批次（自动 17:00 与主管手动共用本入口）。

    force=True 供主管手动发布绕过工作日历（审计要求调用方记录人工指令）。
    返回 {publish_batch_id, published: bool, switched_calls: [...]}
    """
    today = today or date.today().isoformat()
    with session_scope() as s:
        draft = s.get(QcBatchReport, (draft_batch_id, 0))
        if draft is None or draft.report_status != REPORT_READY:
            return {"publish_batch_id": draft_batch_id, "published": False,
                    "reason": "批次不存在或未处于 ready_to_publish"}

    # 工作日历判定（非工作日本轮不发布，顺延；手动发布 force 可越权，留痕）
    if not force and not is_workday(date.fromisoformat(today)):
        return {"publish_batch_id": draft_batch_id, "published": False,
                "reason": f"{today} 非工作日，顺延至下一工作日发布"}

    is_correction = draft.is_correction
    compact = today.replace("-", "")  # 批次号日期取紧凑格式 YYYYMMDD（§6.4）
    nn = _seq_suffix(compact, is_correction)
    batch_id = (f"PUB-{compact}-CORR-{nn}" if is_correction else f"PUB-{compact}-{nn}")

    switched: List[str] = []
    with session_scope() as s:
        draft = s.get(QcBatchReport, (draft_batch_id, 0))
        # 占位批次行 → 正式批次行（PK 变更以删+插实现，同事务原子）
        new_row = QcBatchReport(
            publish_batch_id=batch_id, batch_report_version=0,
            publish_date=today, report_status=REPORT_PUBLISHED,
            reviewed_audio_summary=draft.reviewed_audio_summary,
            auto_passed_summary=draft.auto_passed_summary,
            aggregated_summary=draft.aggregated_summary,
            operator_report=draft.operator_report,
            qc_highrisk_report=draft.qc_highrisk_report,
            is_correction=is_correction)
        s.delete(draft)
        s.add(new_row)

        if not is_correction:
            # 常规批次：为参与本批的通话 v0 结论挂 source_batch_id
            # （批内通话清单 = 装配三段中 reviewed+auto_passed 的 call_id 并集）
            import json
            segs = []
            for col in ("reviewed_audio_summary", "auto_passed_summary"):
                if draft and getattr(draft, col):
                    segs.append(json.loads(getattr(draft, col)))
            call_ids: List[str] = []
            for seg in segs:
                if "calls" in seg:
                    call_ids += [c.get("call_id") for c in seg["calls"] if c.get("call_id")]
                call_ids += seg.get("call_ids") or []
            for cid in dict.fromkeys(call_ids):  # 去重保序
                concl = s.get(QcCallConclusion, (cid, 0))
                if concl is not None and not concl.source_batch_id:
                    concl.source_batch_id = batch_id
        else:
            # 更正批次：仅含被申诉改判的单通结论（修 P1-2）
            # —— 找到 is_current=false 的最新派生版本（申诉改判产生）挂 source ——
            pending = s.query(QcCallConclusion).filter(
                QcCallConclusion.source_batch_id.is_(None),
                QcCallConclusion.is_current.is_(False)
            ).order_by(QcCallConclusion.created_at.desc()).all()
            for concl in pending:
                if concl.call_conclusion_version == 0:
                    continue  # v0 直通批（非更正）不在此列
                concl.source_batch_id = batch_id
                break  # 一份更正发布件只对应一通（范围写死）

    if is_correction:
        # P0-1 切换时序：published 落库之后原子切换 is_current（同一事务内置 false）
        with session_scope() as s:
            row = s.query(QcCallConclusion).filter(
                QcCallConclusion.source_batch_id == batch_id,
                QcCallConclusion.is_current.is_(False)).one_or_none()
            if row is not None:
                call_id, ver = row.call_id, row.call_conclusion_version
        ok = db.switch_current_conclusion(call_id, ver, corrected_batch_id=batch_id)
        if ok:
            switched.append(call_id)

    return {"publish_batch_id": batch_id, "draft_batch_id": draft_batch_id,
            "published": True, "is_correction": is_correction,
            "switched_calls": switched}


def publish_ready_batches(today: str | None = None) -> List[Dict]:
    """17:00 定时任务：发布全部 ready_to_publish 批次（顺序处理，失败不中断后续批次）。"""
    with session_scope() as s:
        ready_ids = [bid for (bid,) in s.query(QcBatchReport.publish_batch_id).filter(
            QcBatchReport.report_status == REPORT_READY,
            QcBatchReport.batch_report_version == 0).all()]
    results = []
    for bid in ready_ids:
        try:
            results.append(publish_batch(bid, today))
        except Exception as e:  # 单批失败不阻断（可观测性层记录）
            results.append({"publish_batch_id": bid, "published": False,
                            "reason": f"发布异常：{e}"})
    return results


# ==================== 到期归档（申诉时限，§6.1 archive_status 触发） ====================

def archive_expired_calls(appeal_window_days: int = 7,
                          today: str | None = None) -> List[str]:
    """每日归档任务：发布超过申诉时限（自然日）且从未申诉的通话 → archived_no_appeal。

    appeal_pending / appeal_resolved 期间不归档（§6.1 注）；
    维持原判的归档（archived_appeal_maintained）已在 resolve_maintain 内完成。
    """
    today_d = date.fromisoformat(today) if today else date.today()
    cutoff = (today_d - timedelta(days=appeal_window_days)).isoformat()
    archived: List[str] = []
    with session_scope() as s:
        calls = s.query(QcCall).filter(QcCall.archive_status == ARCHIVE_NONE).all()
        for call in calls:
            concl = db.get_current_conclusion(s, call.call_id)
            if concl is None or not concl.source_batch_id:
                continue  # 未发布的通话不归档
            batch = s.get(QcBatchReport, (concl.source_batch_id, 0))
            if batch is None or batch.report_status != REPORT_PUBLISHED:
                continue
            if batch.publish_date > cutoff:
                continue  # 申诉时限未满
            has_appeal = s.query(QcAppeal).filter(
                QcAppeal.call_id == call.call_id).count() > 0
            if has_appeal:
                continue  # 有申诉记录（pending/resolved）期间不归档
            call.archive_status = ARCHIVE_NO_APPEAL  # 时限届满未发起申诉 → 自动归档
            archived.append(call.call_id)
    return archived


# ==================== Celery 任务注册（Beat 投递 schedule 队列，§7.2） ====================

@app.task(name="tasks.publish.publish_ready_batches_task")
def publish_ready_batches_task() -> list:
    """17:00 Beat 入口：发布全部 ready_to_publish 批次（任务内查工作日历，修 P0-4）。"""
    return publish_ready_batches()


@app.task(name="tasks.publish.archive_expired_calls_task")
def archive_expired_calls_task() -> list:
    """每日 Beat 入口：申诉时限届满归档。"""
    return archive_expired_calls()

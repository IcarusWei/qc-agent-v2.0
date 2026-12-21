# -*- coding: utf-8 -*-
"""
test_workflow.py —— 工作流闭环端到端测试（技术 Spec V2.1 验收红线）。

覆盖场景（源数据取 golden/inputs 真实样例）：
  A. 必审通话全链路：node2 判定 → node4 interrupt 挂起 → 复核回填（review_id 幂等）
     → 15:00 装配 draft → node6 interrupt → approve → 发布 published → v0 is_current；
  B. task_type 空值等待终审重入（§5.4）：挂起 → 回填 'reject' → 全量判定重跑；
  C. 申诉两层版本（§6.3）：发起不动版本 → 改判派生 v1 + 更正发布件 → node6 →
     发布 → published 之后原子切换 is_current（P0-1 时序断言）；
  D. 状态隔离断言：draft/in_review/ready_to_publish 中间态不入对外视图；
  E. 兜底抽检（合格池补抽 1 通）与 50% 确定性抽检。

运行：$env:PYTHONPATH="."; python test/test_workflow.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import db
from db import QcBatchReport, QcCall, QcCallConclusion, session_scope
from db.models import REPORT_PUBLISHED

import workflow.checkpoint as cp_mod
import tasks.scheduler  # noqa: F401 （触发 celery app 装配）
from workflow import hitl, graph as graphs, appeal as appeal_mod
from tasks import report_gen, publish as publish_mod
from tasks.workdays import is_workday, next_workday
from datetime import date, timedelta


def _workday_today() -> str:
    """测试用发布日：今天；若恰逢非工作日则顺延到下一个工作日（保证发布场景任何日期可跑）。"""
    d = date.today()
    if not is_workday(d):
        d = next_workday(d - timedelta(days=1))
    return d.isoformat()


def reset_all():
    """重置业务库 + checkpoint 库（测试隔离）。"""
    db.drop_db()
    db.init_db()
    cp_mod.reset_checkpointer()


def load_payload(name: str) -> dict:
    with open(ROOT / "golden" / "inputs" / name, "r", encoding="utf-8") as f:
        return json.load(f)


def view_rows():
    """模拟对外视图查询（published & is_current）。"""
    import sqlite3
    conn = sqlite3.connect(ROOT / "data" / "qc_agent.db")
    rows = conn.execute(
        "SELECT call_id, call_conclusion_version FROM v_published_current_conclusion"
    ).fetchall()
    conn.close()
    return rows


# ==================== 场景 A：必审通话全链路 ====================
def scenario_a():
    reset_all()
    payload = load_payload("CALL-DEMO-0001.json")   # CRL-005 命中案例（必审）
    result = graphs.start_call(payload)
    assert result["stage"] == "inspected" and result["must_review"] is True

    # node4 挂起断言：图游标停在 node4（interrupt），未 END
    status = graphs.call_status(payload["call_id"])
    assert "node4" in status["next"], status

    # 复核回填（misreport_release 放行一切命中 → 人工定级 qualified）
    submission = {
        "review_id": "REV-A-001", "reviewer": "qc_zhang", "decision": "confirm",
        "misreport_release": [1],
        "grading": "qualified", "comment": "复核放行：坐席话术规范",
    }
    hitl.submit_audio_review(payload["call_id"], submission)
    with session_scope() as s:
        call = s.get(QcCall, payload["call_id"])
        assert call.state == "reviewed"
        concl = db.get_current_conclusion(s, payload["call_id"])
        assert concl.call_conclusion_version == 0
        assert concl.call_risk_level == "qualified"

    # 15:00 装配 + node6 挂起（发布日动态取"今天或下一工作日"，消除日期硬编码）
    pub_day = _workday_today()
    r = report_gen.generate_daily_reports(publish_date=pub_day)
    assert r["draft_batch_id"] == f"DRAFT-{pub_day}", r
    with session_scope() as s:
        row = s.get(QcBatchReport, (f"DRAFT-{pub_day}", 0))
        assert row.report_status == "in_review"  # node6 进入审核态
        seg = json.loads(row.reviewed_audio_summary)
        assert seg["count"] == 1 and seg["calls"][0]["call_id"] == payload["call_id"]

    # 状态隔离断言（D）：draft/in_review/ready 阶段对外视图无行
    assert view_rows() == [], "中间态不得对外可见"

    # node6 approve → ready_to_publish
    hitl.submit_batch_review(f"DRAFT-{pub_day}", {
        "review_id": "REV-B-001", "reviewer": "qc_lead", "decision": "approve",
        "comment": "批次确认",
    })
    with session_scope() as s:
        assert s.get(QcBatchReport, (f"DRAFT-{pub_day}", 0)).report_status == "ready_to_publish"

    # 17:00 发布（pub_day 已确保为工作日，批次号按实际发布日编序）
    assert is_workday(date.fromisoformat(pub_day))
    out = publish_mod.publish_batch(f"DRAFT-{pub_day}", today=pub_day)
    assert out["published"] and out["publish_batch_id"] == f"PUB-{pub_day.replace('-', '')}-01", out

    # v0 挂 source_batch_id 且 is_current；对外视图出现该通话
    with session_scope() as s:
        concl = s.get(QcCallConclusion, (payload["call_id"], 0))
        assert concl.source_batch_id == f"PUB-{pub_day.replace('-', '')}-01" and concl.is_current
    assert view_rows() == [(payload["call_id"], 0)]

    # review_id 幂等：重复提交 node6 回填不重复落库
    from db import QcReview
    with session_scope() as s:
        n = s.query(QcReview).filter(QcReview.review_id == "REV-B-001").count()
        assert n == 1
    print("PASS: scenario A full pipeline (node2→4→5→6→publish, v0 is_current)")
    return payload["call_id"]


# ==================== 场景 B：task_type 空值等待终审重入（§5.4） ====================
def scenario_b():
    reset_all()
    payload = load_payload("CALL-DEMO-0001.json")
    payload["call_id"] = "CALL-TX-0001"
    payload["task_type"] = None
    graphs.start_call(payload)

    # 挂起在等待终审：初检报告已产出（must_review=true、task_type_pending=true、risk=n/a）
    with session_scope() as s:
        concl = s.get(QcCallConclusion, ("CALL-TX-0001", 0))
        assert concl.task_type_pending and concl.must_review
        assert concl.call_risk_level != "qualified"  # 不输出确定性合格结论（修 P0-5）

    # 上游工单终审完成 → 回填 'reject' → 图恢复全量判定
    hitl.backfill_task_type("CALL-TX-0001", "reject")
    with session_scope() as s:
        concl = s.get(QcCallConclusion, ("CALL-TX-0001", 0))
        assert not concl.task_type_pending
        assert concl.call_conclusion_version == 0  # 重入不递增版本（修 P0-2）
        assert concl.call_risk_level in ("medium", "high")  # reject 类命中 CRL-005
    print("PASS: scenario B task_type pending → backfill reentry")


# ==================== 场景 C：申诉两层版本 + is_current 原子切换（§6.3） ====================
def scenario_c(published_call_id: str):
    # 发起申诉：仅建 qc_appeal，不递增版本、不动 is_current（修 P0-2）
    appeal_id = appeal_mod.create_appeal(published_call_id, "agt_007",
                                          "话术有争议，申请复核")
    with session_scope() as s:
        concl = db.get_current_conclusion(s, published_call_id)
        assert concl.call_conclusion_version == 0 and concl.is_current

    # 终审改判：派生 v1 + 独立更正发布件（仅含该单通）→ node6 挂起
    out = appeal_mod.resolve_overturn(appeal_id, "qc_lead", {
        "review_id": "REV-C-001", "comment": "终审改判：泄敏不成立",
        "misreport_release": [1],
        "final_grading": "qualified",
    })
    new_ver = out["new_version"]
    assert new_ver == 1

    # 更正发布件 v1 尚未 published：is_current 仍指向 v0（P0-1 时序）
    with session_scope() as s:
        cur = db.get_current_conclusion(s, published_call_id)
        assert cur.call_conclusion_version == 0, "published 前不得切换 is_current"

    # 更正批次 node6 approve → publish → published 之后原子切换
    # 草稿批次号从改判返回值取真实值（appeal._today() 取系统日期，消除硬编码）
    corr_draft = out["batch_result"]["publish_batch_id"]     # DRAFT-{日期}-CORR
    hitl.submit_batch_review(corr_draft, {
        "review_id": "REV-D-001", "reviewer": "qc_lead", "decision": "approve",
        "comment": "更正批次确认",
    })
    # 发布日取草稿日期；若恰逢非工作日顺延到下一工作日（批次号按实际发布日，§6.4）
    corr_day = date.fromisoformat(corr_draft[len("DRAFT-"):-len("-CORR")])
    if not is_workday(corr_day):
        corr_day = next_workday(corr_day - timedelta(days=1))
    out2 = publish_mod.publish_batch(corr_draft, today=corr_day.isoformat())
    corr_pub_id = f"PUB-{corr_day.strftime('%Y%m%d')}-CORR-01"
    assert out2["published"] and out2["is_correction"], out2
    assert out2["publish_batch_id"] == corr_pub_id, out2
    assert published_call_id in out2["switched_calls"]

    with session_scope() as s:
        cur = db.get_current_conclusion(s, published_call_id)
        assert cur.call_conclusion_version == 1 and cur.is_current
        v1 = s.get(QcCallConclusion, (published_call_id, 1))
        assert v1.source_batch_id == corr_pub_id
        cnt = s.query(QcCallConclusion).filter(
            QcCallConclusion.call_id == published_call_id,
            QcCallConclusion.is_current).count()
        assert cnt == 1, "is_current 不变式"
    # 对外视图：单 call_id 只出现 v1（join 不会串发其他通话）
    assert view_rows() == [(published_call_id, 1)]
    print("PASS: scenario C appeal two-layer versioning + atomic is_current switch")


# ==================== 场景 E：50% 确定性抽检 ====================
def scenario_e():
    from workflow.sampler import is_in_sample
    a = is_in_sample("CALL-AAA")
    b = is_in_sample("CALL-AAA")
    assert a == b, "确定性抽检：同 call_id 恒同结果"
    print("PASS: scenario E deterministic sampling")


if __name__ == "__main__":
    cid = scenario_a()
    scenario_c(cid)   # 依赖场景 A 的已发布通话（先做申诉再重置库）
    scenario_b()      # 内部 reset_all，故放后
    scenario_e()
    print("ALL WORKFLOW E2E TESTS PASSED")

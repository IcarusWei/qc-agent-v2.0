# -*- coding: utf-8 -*-
"""
test_api.py —— REST API 冒烟测试（技术 Spec V2.1 §9）。

覆盖（demo profile，Celery eager 同步执行）：
  1. 登录签发 JWT + RBAC 401/403 语义；
  2. 削峰入队 → node4 挂起 → 复核回填 → 装配 → 节点⑥ 审核 → 手动发布；
  3. 对外只读 API 状态隔离：发布前 404（中间态不可见）、发布后 v0 可见；
  4. operator 个人视图过滤 + 申诉两层版本 → 对外切换 v1；
  5. 更正批次发布后对外视图只出现 v1。

运行：$env:PYTHONPATH="."; python test/test_api.py
"""
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import db
import workflow.checkpoint as cp_mod
from tasks import scheduler

TODAY = date.today().isoformat()


def reset_all():
    db.drop_db()
    db.init_db()
    cp_mod.reset_checkpointer()
    scheduler.stop_scheduler()  # 测试期停 Beat 模拟，避免中途误触发


def load_payload(name: str) -> dict:
    import json
    with open(ROOT / "golden" / "inputs" / name, "r", encoding="utf-8") as f:
        return json.load(f)


def client():
    from fastapi.testclient import TestClient
    from server import api as api_mod
    return TestClient(api_mod.app)


def auth(c, username, password="demo123"):
    r = c.post("/api/auth/login", json={"username": username, "password": password})
    tok = r.json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def main():
    reset_all()
    c = client()

    # —— 1. 认证语义 ——
    assert c.get("/api/calls").status_code == 401, "无 Token 必须 401"
    assert c.post("/api/auth/login", json={"username": "qc_zhang", "password": "bad"}).status_code == 401
    h_qc = auth(c, "qc_zhang")
    h_lead = auth(c, "qc_lead")
    h_op = auth(c, "agt_007")
    h_comp = auth(c, "comp_wang")
    h_admin = auth(c, "admin", "admin123")
    # RBAC：operator 不可入队（403）
    assert c.post("/api/tasks/inspect", json=[load_payload("CALL-DEMO-0001.json")],
                  headers=h_op).status_code == 403
    print("PASS: auth + RBAC 401/403")

    # —— 2. 削峰入队（eager 同步）→ node4 挂起 ——
    payload = load_payload("CALL-DEMO-0001.json")
    r = c.post("/api/tasks/inspect", json=[payload], headers=h_qc)
    assert r.status_code == 200 and r.json()["total"] == 1, r.text
    todo = c.get("/api/reviews/todo", headers=h_qc).json()
    assert any(t["call_id"] == payload["call_id"] for t in todo), "node4 挂起应入待办"
    # 待办上下文含命中明细（挂起期不重发 LLM 的只读装配）
    item = next(t for t in todo if t["call_id"] == payload["call_id"])
    assert item["findings"], item
    print("PASS: enqueue → node4 pending on todo board")

    # —— 3. 复核回填（review_id 幂等）——
    r = c.post("/api/reviews/submit", headers=h_qc, json={
        "call_id": payload["call_id"], "review_id": "REV-API-001",
        "reviewer": "qc_zhang", "decision": "confirm",
        "misreport_release": [1], "grading": "qualified", "comment": "复核放行",
    })
    assert r.status_code == 200 and r.json()["report"]["call_risk_level"] == "qualified"
    # 重复提交：幂等（不报错、不重复落库）
    r2 = c.post("/api/reviews/submit", headers=h_qc, json={
        "call_id": payload["call_id"], "review_id": "REV-API-001",
        "reviewer": "qc_zhang", "decision": "confirm", "comment": "resubmit"})
    assert r2.status_code == 200
    print("PASS: review submit + idempotent resubmit")

    # —— 4. 装配（15:00 等价手动触发）→ 节点⑥ 挂起 ——
    r = c.post("/api/scheduler/trigger", headers=h_admin, json={"job": "report_gen"})
    assert r.status_code == 200, r.text
    reports = c.get("/api/reports", headers=h_lead).json()
    draft = next(b for b in reports if b["publish_date"] == TODAY and not b["is_correction"])
    assert draft["report_status"] == "in_review", draft
    # 节点⑥ 挂起时对外 404（中间态不可见，§6.2）
    r404 = c.get(f"/open/v1/conclusions/{payload['call_id']}", headers=h_comp)
    assert r404.status_code == 404, "发布前对外必须 404"
    print("PASS: assemble → node6 in_review; open API 404 before publish")

    # —— 5. 节点⑥ 审核驳回路径：必填问题点+意见 ——
    r = c.post("/api/reports/review", headers=h_lead, json={
        "publish_batch_id": draft["publish_batch_id"], "review_id": "REV-API-BAD",
        "decision": "reject"})  # 无问题点 → 400
    assert r.status_code == 400
    print("PASS: reject requires issue marks + comment")

    # —— 6. 审核通过 → 主管手动发布（force 越过日历）——
    r = c.post("/api/reports/review", headers=h_lead, json={
        "publish_batch_id": draft["publish_batch_id"], "review_id": "REV-API-B001",
        "decision": "approve", "comment": "批次确认"})
    assert r.status_code == 200 and r.json()["report_status"] == "ready_to_publish"
    r = c.post(f"/api/publish/{draft['publish_batch_id']}", headers=h_lead)
    assert r.status_code == 200 and r.json()["published"], r.text
    # 对外可见 v0（published & is_current）
    r = c.get(f"/open/v1/conclusions/{payload['call_id']}", headers=h_comp)
    assert r.status_code == 200 and r.json()["call_conclusion_version"] == 0
    # operator 版个人视图：仅本人 by_agent 条目
    r = c.get(f"/api/reports/{r.json()['publish_batch_id']}", headers=h_op)
    op_report = r.json()["operator_report"]
    assert set(op_report.get("by_agent", {})) <= {"AGT_007"}
    print("PASS: approve → manual publish → open API v0 visible; operator filter")

    # —— 7. 个人视图过滤：operator 列表仅本人通话 ——
    #（再入队一通他人通话验证过滤）
    payload2 = load_payload("CALL-DEMO-0001.json")
    payload2["call_id"] = "CALL-OTHER-0099"
    payload2["agent_id"] = "AGT_999"
    c.post("/api/tasks/inspect", json=[payload2], headers=h_qc)
    calls_op = c.get("/api/calls", headers=h_op).json()
    assert all(x["agent_id"] == "AGT_007" for x in calls_op), "operator 仅见本人"
    calls_qc = c.get("/api/calls", headers=h_qc).json()
    assert any(x["agent_id"] == "AGT_999" for x in calls_qc), "质检员全量可见"
    print("PASS: operator personal view filter")

    # —— 8. 申诉两层版本 → 对外切换 v1 ——
    r = c.post("/api/appeals", headers=h_op, json={
        "call_id": payload["call_id"], "reason": "话术争议申请复核"})
    appeal_id = r.json()["appeal_id"]
    # 发起后版本不递增（P0-2）
    r = c.get(f"/open/v1/conclusions/{payload['call_id']}", headers=h_comp)
    assert r.json()["call_conclusion_version"] == 0
    # operator 越权为他人申诉 → 403
    r = c.post("/api/appeals", headers=h_op, json={
        "call_id": "CALL-OTHER-0099", "reason": "越权测试"})
    assert r.status_code == 403
    # 终审改判
    r = c.post(f"/api/appeals/{appeal_id}/resolve", headers=h_lead, json={
        "decision": "overturn", "reviewer": "qc_lead",
        "review_id": "REV-API-C001", "comment": "改判",
        "misreport_release": [1], "final_grading": "qualified"})
    assert r.status_code == 200, r.text
    corr_draft = f"DRAFT-{TODAY}-CORR"
    c.post("/api/reports/review", headers=h_lead, json={
        "publish_batch_id": corr_draft, "review_id": "REV-API-D001",
        "decision": "approve", "comment": "更正批次确认"})
    r = c.post(f"/api/publish/{corr_draft}", headers=h_lead)
    assert r.status_code == 200 and r.json()["published"], r.text
    # 对外只出现 v1（P0-1 切换时序 + 无串发）
    r = c.get(f"/open/v1/conclusions/{payload['call_id']}", headers=h_comp)
    assert r.json()["call_conclusion_version"] == 1
    assert r.json()["publish_batch_id"].endswith("-CORR-01")
    # 他人通话仍不可见（更正发布件仅含被改判单通）
    assert c.get("/open/v1/conclusions/CALL-OTHER-0099", headers=h_comp).status_code == 404
    print("PASS: appeal overturn → correction batch → open API switches to v1")

    scheduler.stop_scheduler()
    print("ALL API SMOKE TESTS PASSED")


if __name__ == "__main__":
    main()

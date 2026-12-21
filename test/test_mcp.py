# -*- coding: utf-8 -*-
"""test_mcp.py —— MCP 只读 server 冒烟：握手/工具发现/调用/状态隔离。"""
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import db
import workflow.checkpoint as cp_mod
from tasks import scheduler
from test_workflow import load_payload  # noqa: F401

TODAY = date.today().isoformat()


def main():
    db.drop_db()
    db.init_db()
    cp_mod.reset_checkpointer()
    scheduler.stop_scheduler()

    # 复用 test_api 的链路造一通已发布通话
    from fastapi.testclient import TestClient
    from server import api as api_mod
    c = TestClient(api_mod.app)

    def auth(u, p="demo123"):
        tok = c.post("/api/auth/login", json={"username": u, "password": p}).json()["access_token"]
        return {"Authorization": f"Bearer {tok}"}

    payload = load_payload("CALL-DEMO-0001.json")
    h_qc, h_lead, h_comp = auth("qc_zhang"), auth("qc_lead"), auth("comp_wang")
    c.post("/api/tasks/inspect", json=[payload], headers=h_qc)
    c.post("/api/reviews/submit", headers=h_qc, json={
        "call_id": payload["call_id"], "review_id": "REV-MCP-001",
        "reviewer": "qc_zhang", "decision": "confirm",
        "misreport_release": [1], "grading": "qualified", "comment": "放行"})
    c.post("/api/scheduler/trigger", headers=auth("admin", "admin123"),
           json={"job": "report_gen"})
    draft = f"DRAFT-{TODAY}"
    c.post("/api/reports/review", headers=h_lead, json={
        "publish_batch_id": draft, "review_id": "REV-MCP-B001",
        "decision": "approve", "comment": "确认"})
    c.post(f"/api/publish/{draft}", headers=h_lead)

    # —— MCP 冒烟 ——
    from mcp import server as mcp_mod
    mc = TestClient(mcp_mod.app)

    # 1. initialize 握手
    r = mc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                headers=h_comp)
    body = r.json()
    assert body["result"]["protocolVersion"] == "2025-06-18", body
    assert body["result"]["serverInfo"]["name"] == "qc-agent-open-mcp"

    # 2. notifications（无 id 通知帧受理不回执）
    assert mc.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                   headers=h_comp).json() == {}

    # 3. tools/list 发现两个只读工具
    r = mc.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers=h_comp).json()
    names = [t["name"] for t in r["result"]["tools"]]
    assert set(names) == {"get_published_conclusion", "list_published_conclusions"}, names

    # 4. tools/call：已发布通话可查
    r = mc.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                              "params": {"name": "get_published_conclusion",
                                         "arguments": {"call_id": payload["call_id"]}}},
                headers=h_comp).json()
    import json as j
    data = j.loads(r["result"]["content"][0]["text"])
    assert data["call_id"] == payload["call_id"] and data["call_conclusion_version"] == 0

    # 5. 状态隔离：中间态通话不对外
    payload2 = dict(payload)
    payload2["call_id"] = "CALL-MCP-UNPUB"
    c.post("/api/tasks/inspect", json=[payload2], headers=h_qc)
    r = mc.post("/mcp", json={"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                              "params": {"name": "get_published_conclusion",
                                         "arguments": {"call_id": "CALL-MCP-UNPUB"}}},
                headers=h_comp).json()
    assert "无已发布结论" in r["result"]["content"][0]["text"]

    # 6. 鉴权：无 Token 401
    assert mc.post("/mcp", json={"jsonrpc": "2.0", "id": 5, "method": "tools/list"}
                   ).status_code == 401

    # 7. 未知方法 → -32601
    r = mc.post("/mcp", json={"jsonrpc": "2.0", "id": 6, "method": "no/such"},
                headers=h_comp).json()
    assert r["error"]["code"] == -32601

    print("ALL MCP SMOKE TESTS PASSED")


if __name__ == "__main__":
    main()

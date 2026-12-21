# -*- coding: utf-8 -*-
"""test_db.py —— db 层冒烟测试：建表/建视图/插入/is_current 原子切换/幂等落库。"""
import sqlite3

import db
from db import QcCall, QcBatchReport, QcCallConclusion, QcReview
from db.models import REPORT_PUBLISHED

db.drop_db()
db.init_db()

# 1) 表与视图创建
with db.session_scope() as s:
    s.add(QcCall(call_id="T-DB-001", agent_id="A1"))
conn = sqlite3.connect("./data/qc_agent.db")
views = [r[0] for r in conn.execute("select name from sqlite_master where type='view'")]
assert "v_published_current_conclusion" in views, views
tables = [r[0] for r in conn.execute("select name from sqlite_master where type='table'")]
for t in ["qc_call", "qc_finding", "qc_call_conclusion", "qc_batch_report", "qc_review", "qc_appeal"]:
    assert t in tables, t
print("PASS: tables + view created")

# 2) 初检版本 v0 落库 is_current=true
with db.session_scope() as s:
    v = db.next_conclusion_version(s, "T-DB-001")
    assert v == 0
    s.add(QcCallConclusion(call_id="T-DB-001", call_conclusion_version=0,
                          is_current=True, call_risk_level="medium", must_review=True,
                          source_batch_id="PUB-20261217-01"))

# 3) 改判版本 v1：未发布前不允许切换（P0-1 时序前置校验）
with db.session_scope() as s:
    s.add(QcBatchReport(publish_batch_id="PUB-20261218-CORR-01", batch_report_version=0,
                        publish_date="2026-12-18", report_status="draft"))
    s.add(QcCallConclusion(call_id="T-DB-001", call_conclusion_version=1,
                          is_current=False, call_risk_level="qualified", must_review=False,
                          source_batch_id="PUB-20261218-CORR-01"))
ok = db.switch_current_conclusion("T-DB-001", 1)
assert ok is False, "未 published 前不允许切 is_current"
print("PASS: switch blocked before publish")

# 4) 更正批次 published 后切换成功，且同一事务旧版置 false
with db.session_scope() as s:
    b = s.get(QcBatchReport, ("PUB-20261218-CORR-01", 0))
    b.report_status = REPORT_PUBLISHED
ok = db.switch_current_conclusion("T-DB-001", 1)
assert ok is True
with db.session_scope() as s:
    cur = db.get_current_conclusion(s, "T-DB-001")
    assert cur.call_conclusion_version == 1 and cur.is_current
    cnt = s.query(QcCallConclusion).filter(QcCallConclusion.call_id == "T-DB-001",
                                            QcCallConclusion.is_current).count()
    assert cnt == 1, "is_current 不变式被破坏"
print("PASS: atomic is_current switch, invariant holds")

# 5) review_id 幂等落库
with db.session_scope() as s:
    first = db.upsert_review(s, "REV-001", node="4", call_id="T-DB-001",
                             call_conclusion_version=1, reviewer="qc1", decision="confirm")
with db.session_scope() as s:
    dup = db.upsert_review(s, "REV-001", node="4", call_id="T-DB-001",
                           call_conclusion_version=1, reviewer="qc1", decision="confirm")
assert first and not dup
print("PASS: review_id idempotent upsert")

db.drop_db()
print("ALL DB SMOKE TESTS PASSED")

# -*- coding: utf-8 -*-
"""
server/open_api.py —— 只读对外服务（技术 Spec V2.1 §9.2 / §6.2）。

状态隔离红线：**仅暴露 published 且 is_current=true 的单通结论**——
draft/in_review/ready_to_publish/appeal_pending 等中间态仅内部可见。
查询口径走只读视图 v_published_current_conclusion（§6.2 SQL 原句），
与 MCP server（mcp/）同口径。

鉴权：Bearer 只读 token（demo 复用内部 JWT；合规运营/系统管理员角色；
生产建议独立签发的只读服务账号）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from sqlalchemy import text

import db
from db import get_engine
from server.auth import (
    CurrentUser, ROLE_COMPLIANCE, ROLE_ADMIN, require_roles,
)

router = APIRouter(prefix="/open/v1", tags=["open-readonly"])

# 只读视图字段（§6.2 原句）：call_id / call_risk_level / operator_report /
# qc_highrisk_report / call_conclusion_version / publish_batch_id / publish_date
_VIEW = text(
    "SELECT call_id, call_risk_level, operator_report, qc_highrisk_report, "
    "call_conclusion_version, publish_batch_id, publish_date "
    "FROM v_published_current_conclusion WHERE call_id = :call_id"
)
_VIEW_ALL = text(
    "SELECT call_id, call_risk_level, call_conclusion_version, publish_batch_id, "
    "publish_date FROM v_published_current_conclusion ORDER BY call_id LIMIT :lim OFFSET :off"
)
_VIEW_COUNT = text("SELECT COUNT(*) FROM v_published_current_conclusion")


def _parse(row) -> Dict[str, Any]:
    import json
    return {
        "call_id": row[0],
        "call_risk_level": row[1],
        "operator_report": json.loads(row[2]) if row[2] else None,
        "qc_highrisk_report": json.loads(row[3]) if row[3] else None,
        "call_conclusion_version": row[4],
        "publish_batch_id": row[5],
        "publish_date": row[6],
    }


@router.get("/conclusions/{call_id}")
def get_published_conclusion(
    call_id: str,
    _: CurrentUser = Depends(require_roles(ROLE_COMPLIANCE, ROLE_ADMIN)),
) -> Dict:
    """按 call_id 读取对外结论（仅 published & is_current；否则 404——中间态不可见）。"""
    with get_engine().connect() as conn:
        row = conn.execute(_VIEW, {"call_id": call_id}).fetchone()
    if row is None:
        raise HTTPException(404, f"通话 {call_id} 无已发布结论（或处于中间态，对外不可见）")
    return _parse(row)


@router.get("/conclusions")
def list_published_conclusions(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _: CurrentUser = Depends(require_roles(ROLE_COMPLIANCE, ROLE_ADMIN)),
) -> Dict:
    """分页列出对外结论清单（仅 published & is_current 摘要口径）。"""
    with get_engine().connect() as conn:
        rows = conn.execute(_VIEW_ALL, {"lim": limit, "off": offset}).fetchall()
        total = conn.execute(_VIEW_COUNT).scalar()
    return {"total": total, "limit": limit, "offset": offset,
            "items": [dict(zip(("call_id", "call_risk_level", "call_conclusion_version",
                                "publish_batch_id", "publish_date"), r)) for r in rows]}

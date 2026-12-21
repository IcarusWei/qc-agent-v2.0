# -*- coding: utf-8 -*-
"""
mcp/server.py —— 轻量只读 MCP server（技术 Spec V2.1 §9.2 / §11）。

协议：MCP 2025-06-18 spec（Streamable HTTP：JSON-RPC 2.0 over POST /mcp）。
传输实现为「轻量自研」：不引官方 SDK（Demo 纯 Python 可跑），支持
initialize / notifications/initialized / tools/list / tools/call 四个核心方法，
足够 LLM 客户端（Claude Desktop / Cursor 等）发现并调用只读工具。

数据红线（§6.2）：仅暴露 published & is_current 的单通结论——
工具直接查只读视图 v_published_current_conclusion，与 REST /open/v1 同口径；
draft/in_review/ready_to_publish/appeal_pending 中间态一律不可见。

鉴权：Bearer Token（demo 复用内部 JWT；合规运营/系统管理员角色）。
启动：uvicorn mcp.server:app --port 8001（独立进程；也可由主 api 挂载）。
"""
from __future__ import annotations

import json
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from sqlalchemy import text

from db import get_engine
from server.auth import CurrentUser, ROLE_COMPLIANCE, ROLE_ADMIN, require_roles

router = APIRouter(tags=["mcp"])

# MCP 协议版本（2025-06-18 spec）
_PROTOCOL_VERSION = "2025-06-18"

# ==================== 只读工具定义（tools/list 展示） ====================

_TOOLS = [
    {
        "name": "get_published_conclusion",
        "description": "按 call_id 获取对外单通质检结论（仅 published & is_current 版本；"
                       "含风险等级/双受众报告/发布批次）。中间态不对外。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "call_id": {"type": "string", "description": "通话唯一标识"},
            },
            "required": ["call_id"],
        },
    },
    {
        "name": "list_published_conclusions",
        "description": "分页列出对外已发布结论清单（call_id/风险等级/结论版本/批次号）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "返回条数（默认 50）"},
                "offset": {"type": "integer", "description": "偏移（默认 0）"},
            },
        },
    },
]

# ==================== 工具实现（与 /open/v1 同口径，走只读视图） ====================

_Q_ONE = text(
    "SELECT call_id, call_risk_level, operator_report, qc_highrisk_report, "
    "call_conclusion_version, publish_batch_id, publish_date "
    "FROM v_published_current_conclusion WHERE call_id = :call_id")
_Q_LIST = text(
    "SELECT call_id, call_risk_level, call_conclusion_version, publish_batch_id, "
    "publish_date FROM v_published_current_conclusion "
    "ORDER BY call_id LIMIT :lim OFFSET :off")
_Q_COUNT = text("SELECT COUNT(*) FROM v_published_current_conclusion")


def _tool_get(call_id: str) -> str:
    with get_engine().connect() as conn:
        row = conn.execute(_Q_ONE, {"call_id": call_id}).fetchone()
    if row is None:
        return json.dumps({"error": f"通话 {call_id} 无已发布结论（或处于中间态）"},
                          ensure_ascii=False)
    return json.dumps({
        "call_id": row[0], "call_risk_level": row[1],
        "operator_report": json.loads(row[2]) if row[2] else None,
        "qc_highrisk_report": json.loads(row[3]) if row[3] else None,
        "call_conclusion_version": row[4],
        "publish_batch_id": row[5], "publish_date": row[6],
    }, ensure_ascii=False)


def _tool_list(limit: int = 50, offset: int = 0) -> str:
    with get_engine().connect() as conn:
        rows = conn.execute(_Q_LIST, {"lim": limit, "off": offset}).fetchall()
        total = conn.execute(_Q_COUNT).scalar()
    return json.dumps({
        "total": total,
        "items": [{"call_id": r[0], "call_risk_level": r[1],
                   "call_conclusion_version": r[2],
                   "publish_batch_id": r[3], "publish_date": r[4]} for r in rows],
    }, ensure_ascii=False)


# ==================== JSON-RPC 2.0 分发（2025-06-18 协议核心方法） ====================

def _rpc_result(req_id: Any, result: Dict) -> Dict:
    """JSON-RPC 成功响应帧。"""
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> Dict:
    """JSON-RPC 错误响应帧（-32601 方法不存在 / -32602 参数无效 / -32603 内部错误）。"""
    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": code, "message": message}}


@router.post("/mcp")
def mcp_endpoint(
    body: Dict = Body(...),
    user: CurrentUser = Depends(require_roles(ROLE_COMPLIANCE, ROLE_ADMIN)),
) -> Dict:
    """Streamable HTTP 传输入口（单条 JSON-RPC 帧；Bearer 只读授权）。"""
    method = body.get("method")
    req_id = body.get("id")
    params = body.get("params") or {}

    # —— initialize：协议握手 ——
    if method == "initialize":
        return _rpc_result(req_id, {
            "protocolVersion": _PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {
                "name": "qc-agent-open-mcp",
                "title": "电话审核质检 Agent · 对外只读 MCP",
                "version": "2.1",
            },
        })
    # —— notifications（无 id 的通知帧，协议要求受理不回执）——
    if method == "notifications/initialized":
        return {}

    # —— tools/list：工具发现 ——
    if method == "tools/list":
        return _rpc_result(req_id, {"tools": _TOOLS})

    # —— tools/call：工具调用（结果以 content[0].text 返回 JSON 字符串）——
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            if name == "get_published_conclusion":
                text_out = _tool_get(str(args.get("call_id", "")))
            elif name == "list_published_conclusions":
                text_out = _tool_list(int(args.get("limit", 50)),
                                      int(args.get("offset", 0)))
            else:
                return _rpc_error(req_id, -32601, f"未知工具：{name}")
        except Exception as e:  # noqa: BLE001
            return _rpc_error(req_id, -32603, f"工具执行异常：{e}")
        return _rpc_result(req_id, {
            "content": [{"type": "text", "text": text_out}],
            "isError": False,
        })

    return _rpc_error(req_id, -32601, f"方法不存在：{method}")


# 独立进程启动入口（与主 API 同库不同端口，也可以由主 app include）
from fastapi import FastAPI  # noqa: E402

app = FastAPI(title="qc-agent-open-mcp", version="2.1")
app.include_router(router)

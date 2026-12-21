# -*- coding: utf-8 -*-
"""
server/auth.py —— 认证与 RBAC（技术 Spec V2.1 §9.3）。

demo_jwt 模式：本地用户字典 + HS256 JWT（python-jose），生产预留 oidc（§18）。
RBAC 五角色（对齐产品 V2.0 §14 权限矩阵）：
  operator    业务员：个人视图（仅本人通话/报告），可发起申诉；
  qc          质检员：复核工作台（节点④回填）；
  qc_lead     质检主管：节点⑥发布审核 + 手动发布 + 申诉终审；
  compliance  合规运营：全量只读 + 对外只读 API；
  admin       系统管理员：全部权限（含用户管理预留）。

个人视图过滤：operator 仅可见 agent_id=本人 的数据（§9.1 个人视图）；
session_id 隔离：每用户每会话独立 session_id，JWT 内携带，日志/审计按会话留痕。
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta
from typing import Optional

from jose import jwt, JWTError  # python-jose（已装）
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.cli import load_config

# ==================== 角色常量 ====================

ROLE_OPERATOR = "operator"        # 业务员
ROLE_QC = "qc"                    # 质检员
ROLE_QC_LEAD = "qc_lead"          # 质检主管
ROLE_COMPLIANCE = "compliance"    # 合规运营
ROLE_ADMIN = "admin"              # 系统管理员

# ==================== demo 本地用户字典（生产换 OIDC / LDAP，§18） ====================

USERS: dict = {
    "agt_007": {"password": "demo123", "role": ROLE_OPERATOR, "agent_id": "AGT_007",
                "display_name": "业务员·AGT_007"},
    "qc_zhang": {"password": "demo123", "role": ROLE_QC, "agent_id": None,
                 "display_name": "质检员·张"},
    "qc_lead": {"password": "demo123", "role": ROLE_QC_LEAD, "agent_id": None,
                "display_name": "质检主管·李"},
    "comp_wang": {"password": "demo123", "role": ROLE_COMPLIANCE, "agent_id": None,
                  "display_name": "合规运营·王"},
    "admin": {"password": "admin123", "role": ROLE_ADMIN, "agent_id": None,
              "display_name": "系统管理员"},
}

_SECRET = (load_config().get("auth", {}) or {}).get("secret", "qc-demo-secret-change-me")
_TOKEN_TTL_MIN = int(os.environ.get("QC_JWT_TTL_MIN", "480"))  # Demo 8h
_bearer = HTTPBearer(auto_error=False)


def issue_token(username: str, password: str) -> dict:
    """签发 JWT（含 session_id，§9.3 会话隔离）。

    demo 明文比对本地字典；生产换 OIDC / passlib bcrypt（§18 预留）。
    """
    user = USERS.get(username)
    if user is None or user["password"] != password:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "用户名或密码错误")
    session_id = uuid.uuid4().hex[:12]
    now = datetime.utcnow()
    payload = {
        "sub": username, "role": user["role"], "sid": session_id,
        "iat": now, "exp": now + timedelta(minutes=_TOKEN_TTL_MIN),
    }
    token = jwt.encode(payload, _SECRET, algorithm="HS256")
    return {"access_token": token, "token_type": "bearer",
            "role": user["role"], "session_id": session_id,
            "display_name": user["display_name"]}


class CurrentUser:
    """请求级用户上下文（含个人视图过滤所需字段）。"""
    def __init__(self, username: str, role: str, session_id: str,
                 agent_id: Optional[str], display_name: str):
        self.username = username
        self.role = role
        self.session_id = session_id
        self.agent_id = agent_id  # operator 绑定坐席工号；其余角色 None
        self.display_name = display_name

    # —— 个人视图过滤（§9.1）：业务员仅见本人数据 ——
    def visible_agent_ids(self) -> Optional[list]:
        """operator → [本人 agent_id]；其他角色 → None（不过滤，全量可见）。"""
        return [self.agent_id] if self.role == ROLE_OPERATOR and self.agent_id else None


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> CurrentUser:
    """JWT 解析 → CurrentUser（401 语义：缺失/过期/非法）。"""
    if credentials is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "未提供 Bearer Token")
    try:
        payload = jwt.decode(credentials.credentials, _SECRET, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token 已过期")
    except JWTError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "非法 Token")
    username = payload.get("sub")
    user = USERS.get(username)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "用户不存在")
    return CurrentUser(username, user["role"], payload.get("sid", ""),
                      user["agent_id"], user["display_name"])


def require_roles(*roles: str):
    """角色守卫工厂：依赖注入 require_roles(ROLE_QC, ROLE_QC_LEAD)(...) → 403 语义。"""
    def _dep(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                f"角色 {user.role} 无权访问（需 {'/'.join(roles)}）")
        return user
    return _dep

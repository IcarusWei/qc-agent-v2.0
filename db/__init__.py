# -*- coding: utf-8 -*-
"""
db/__init__.py —— 持久化层入口：引擎/会话工厂/建表/对外视图 + 关键不变式辅助。

技术 Spec V2.1 §6 关键约束的落库实现：
  - is_current 不变式（修 P0-1）：同一 call_id 仅一条 qc_call_conclusion.is_current=true；
    原子切换必须发生在更正发布件 report_status 落为 published 之后，
    切换与旧版本置 false 在同一事务内完成；
  - 状态隔离（§6.2）：对外仅 published & is_current；v_published_current_conclusion 视图
    仅授予对外服务/MCP（demo 单库无权限隔离，以查询口径等价实现）；
  - review_id 幂等（修 P1-2）：重复提交只落一次。
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Optional

import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from db.models import (
    ARCHIVE_MAINTAINED,
    ARCHIVE_NONE,
    ARCHIVE_NO_APPEAL,
    ARCHIVE_WINDOW_CLOSED,
    REPORT_PUBLISHED,
    Base,
    QcAppeal,
    QcBatchReport,
    QcCall,
    QcCallConclusion,
    QcFinding,
    QcReview,
)


def _load_config() -> dict:
    """读取项目根 config.yaml（失败时回退 demo 默认值，保证脚本独立可跑）。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg_path = os.path.join(root, "config.yaml")
    defaults = {
        "runtime": {"profile": "demo",
                    "database_url": "sqlite:///./data/qc_agent.db",
                    "data_dir": "./data"},
    }
    if not os.path.exists(cfg_path):
        return defaults
    with open(cfg_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or defaults


_CFG = _load_config()
_RUNTIME = _CFG.get("runtime", {}) or {}

# docker profile 经环境变量 QC_PG_DSN 覆盖 DSN（本地 config 不存敏感信息）
_DATABASE_URL = os.environ.get("QC_PG_DSN") or _RUNTIME.get(
    "database_url", "sqlite:///./data/qc_agent.db")
_DATA_DIR = _RUNTIME.get("data_dir", "./data")

# SQLite 需先建 data 目录（PG 无需）；url 为相对路径时相对项目根
if _DATABASE_URL.startswith("sqlite:///./"):
    _rel = _DATABASE_URL[len("sqlite:///./"):]
    _abs = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), _rel)
    os.makedirs(os.path.dirname(_abs) or ".", exist_ok=True)
    _DATABASE_URL = f"sqlite:///{_abs}"

# check_same_thread=False：FastAPI 多线程访问同一 SQLite 连接（demo profile 单进程）
_IS_SQLITE = _DATABASE_URL.startswith("sqlite")

_engine = create_engine(
    _DATABASE_URL,
    echo=False,
    future=True,
    connect_args={"check_same_thread": False} if _IS_SQLITE else {},
)

SessionFactory = sessionmaker(bind=_engine, expire_on_commit=False, future=True)


def get_engine():
    """返回全局引擎（供 alembic / 测试复用）。"""
    return _engine


@contextmanager
def session_scope():
    """事务作用域：提交或回滚，保证多行更新（如 is_current 原子切换）在同一事务内。"""
    s: Session = SessionFactory()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


# ==================== 对外只读视图（§6.2，SQLite 与 PG 同语法，等价落地） ====================

_VIEW_SQL = text(
    """
    CREATE VIEW IF NOT EXISTS v_published_current_conclusion AS
    SELECT c.call_id,
           c.call_risk_level,
           c.operator_report,
           c.qc_highrisk_report,
           c.call_conclusion_version,
           b.publish_batch_id,
           b.publish_date
    FROM qc_call_conclusion c
    JOIN qc_batch_report b
      ON b.publish_batch_id = c.source_batch_id
     AND b.report_status = 'published'
    WHERE c.is_current = 1
    """
)


def init_db(create_view: bool = True) -> None:
    """建表（demo 用 create_all；docker 用 alembic 迁移）+ 建对外只读视图。

    SQLite 与 PostgreSQL 的 CREATE VIEW 语法在本文本上等价（is_current 用 1/TRUE 均可），
    故 demo 直接以 Spec 原句建视图，对外 API/视图同口径。
    """
    Base.metadata.create_all(_engine)
    if create_view:
        with _engine.begin() as conn:
            conn.execute(_VIEW_SQL)


def drop_db() -> None:
    """删除全部业务表与视图（仅测试/重置用，非业务接口）。"""
    with _engine.begin() as conn:
        conn.execute(text("DROP VIEW IF EXISTS v_published_current_conclusion"))
    Base.metadata.drop_all(_engine)


# ==================== is_current 原子切换（修 P0-1 时序，写死实现） ====================

def switch_current_conclusion(call_id: str, new_version: int,
                              corrected_batch_id: Optional[str] = None) -> bool:
    """更正发布件 published 之后的 is_current 原子切换（§6.3，修 P0-1）。

    前置校验（不满足即拒绝切换，保证视图 join 恒成立、无空窗）：
      1. 新版本行存在且 is_current=false；
      2. 若指定 corrected_batch_id，该更正批次必须已 published；
      3. 若结论已带 source_batch_id，其指向的批次必须已 published。
    切换与旧版本置 false 在同一事务内完成。
    返回 True=切换成功；False=前置条件不满足（调用方应保持 ready_to_publish 等待）。
    """
    with session_scope() as s:
        new_row = s.get(QcCallConclusion, (call_id, new_version))
        if new_row is None or new_row.is_current:
            return False
        # 校验新版本 source 批次（若已落）必须 published，否则不允许切换
        if new_row.source_batch_id:
            batch = s.get(QcBatchReport, (new_row.source_batch_id, 0))
            if batch is None or batch.report_status != REPORT_PUBLISHED:
                return False
        if corrected_batch_id and corrected_batch_id != new_row.source_batch_id:
            batch = s.get(QcBatchReport, (corrected_batch_id, 0))
            if batch is None or batch.report_status != REPORT_PUBLISHED:
                return False
        # 同一事务：旧版本全部置 false → 新版本置 true
        for old in s.query(QcCallConclusion).filter(
                QcCallConclusion.call_id == call_id,
                QcCallConclusion.is_current).all():
            old.is_current = False
        new_row.is_current = True
        # 同步通话主表当前口径（供内部列表快查）
        call = s.get(QcCall, call_id)
        if call is not None:
            call.call_risk_level = new_row.call_risk_level
            call.must_review = new_row.must_review
            call.updated_at = __import__("datetime").datetime.utcnow()
        return True


def get_current_conclusion(s: Session, call_id: str) -> Optional[QcCallConclusion]:
    """按 call_id 取当前 is_current=true 的结论版本（不存在返回 None）。"""
    return s.query(QcCallConclusion).filter(
        QcCallConclusion.call_id == call_id,
        QcCallConclusion.is_current).one_or_none()


def next_conclusion_version(s: Session, call_id: str) -> int:
    """结论版本号生成：当前最大版本 +1（初检=0；申诉改判才递增，修 P0-2）。"""
    row = s.query(QcCallConclusion.call_conclusion_version).filter(
        QcCallConclusion.call_id == call_id
    ).order_by(QcCallConclusion.call_conclusion_version.desc()).first()
    return (row[0] + 1) if row else 0


def upsert_review(s: Session, review_id: str, **fields) -> bool:
    """qc_review 幂等落库（修 P1-2）：同一 review_id 已存在则不重复落（返回 False）。"""
    existing = s.get(QcReview, review_id)
    if existing is not None:
        return False
    s.add(QcReview(review_id=review_id, **fields))
    return True


# ==================== 归档四态触发（§6.1 注，供 17:00 后定时归档任务调用） ====================

def archive_call(s: Session, call_id: str, status: str) -> None:
    """按枚举落归档态；归档后当前 is_current 版本冻结不再变更（由调用方不再写该结论保证）。"""
    assert status in (ARCHIVE_NO_APPEAL, ARCHIVE_WINDOW_CLOSED, ARCHIVE_MAINTAINED)
    call = s.get(QcCall, call_id)
    if call is not None and call.archive_status == ARCHIVE_NONE:
        call.archive_status = status


def dump_report(obj) -> str:
    """报告对象 → JSON 落库序列化辅助（JSONB 列以 TEXT 存于 SQLite）。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


__all__ = [
    "init_db", "drop_db", "get_engine", "session_scope", "SessionFactory",
    "switch_current_conclusion", "get_current_conclusion",
    "next_conclusion_version", "upsert_review", "archive_call", "dump_report",
    "Base", "QcCall", "QcFinding", "QcCallConclusion", "QcBatchReport",
    "QcReview", "QcAppeal",
]

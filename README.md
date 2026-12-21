# 电话审核全量质检 Agent V2.1

基于《电话审核全量质检Agent技术Spec_V2.1》对旧项目 `full_inspection_agent` 的全量架构重构：
判定内核零漂移复用 + 两层版本库 + LangGraph HITL 工作流 + Celery 削峰调度 + FastAPI 双受众 API + 只读对外服务（REST + MCP）。

## 目录结构

```
src/          判定内核（六阶段 Pipeline，V2.0 增量增强；golden/evaluate 回归全过）
db/           SQLAlchemy 两层版本表（qc_call/qc_finding/qc_call_conclusion/
              qc_batch_report/qc_review/qc_appeal）+ v_published_current_conclusion 视图
workflow/     LangGraph 图（节点②③④⑤⑥ + interrupt 挂起 + task_type 重入 + 申诉两层版本）
              + 三段式装配 + 双受众发布件 + 50% 确定性抽检
tasks/        Celery（demo eager / docker Worker+Beat）+ 15:00 报告生成 +
              17:00 发布（工作日历顺延）+ 归档 + 进程内 Beat 模拟器
server/       FastAPI 内部业务 API（RBAC + 个人视图）+ /open/v1 只读对外 + ReAct 解读层
mcp/          轻量只读 MCP server（2025-06-18 协议，JSON-RPC over HTTP）
frontend/     免构建 Vue3 SPA（复核工作台/看板/日批发布件/申诉/规则速查）
golden/       样例级 golden（inputs + expected，脱敏演示样例）
SourceData/   27 通业务测评集（不入库；本地自备后 evaluate 可跑）
test/         db / workflow E2E / API / MCP 工程测试（数据源为 golden/，不依赖业务测评集）
config.yaml   全量配置（LLM 级联/抽检盐值/调度/认证等）
config/workdays.yaml  工作日历（节假日；发布顺延判定）
```

## Demo 快速启动（纯 Python，无外部依赖）

```powershell
# Python 3.11 虚拟环境
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 方式一：CLI 回归（判定内核 + 27 通测评集）
python -m src.cli evaluate
python -m src.cli golden

# 方式二：Web 工作台（SQLite + eager Celery + 进程内 Beat）
uvicorn server.api:app --host 127.0.0.1 --port 8000
# 浏览器打开 http://127.0.0.1:8000
# Demo 账号（密码见登录页）：qc_zhang 质检员 / qc_lead 质检主管 / agt_007 业务员 /
#                        comp_wang 合规运营 / admin 系统管理员
```

## 典型链路（Demo 演示脚本）

1. **质检员**登录 → `POST /api/tasks/inspect` 批量入队（Celery 削峰）；
2. 必审通话（must_review / 抽检命中 / 等待终审）在**节点④** `interrupt` 挂起 → 复核工作台待办；
3. 质检员回填（候选择一/误报放行/补充免责/人工定级）→ `qc_finding` 更新 + 图恢复（review_id 幂等）；
4. 15:00（或 `/api/scheduler/trigger`）：三段式装配 draft → **节点⑥** 挂起等质检主管审核；
5. 主管 approve → `ready_to_publish` 缓冲区 → 17:00（或手动发布）→ `published`；
6. 对外仅 `published & is_current`（`/open/v1` REST + `:8001` MCP 同口径）；
7. 业务员对已发布通话**发起申诉**（版本不动）→ 主管**终审改判** → v+1 + 更正发布件重过节点⑥
   → 发布后**原子切换 is_current**（P0-1 时序）→ 申诉时限届满自动归档。

## Docker profile（正式编排）

```powershell
# .env 提供 QC_LLM_API_KEY / QC_PG_PASSWORD（密钥不入库）
docker compose up -d --build
# postgres / redis / api:8000 / worker / beat / mcp:8001
```

## 测试与验收

```powershell
$env:PYTHONPATH="."
python test/test_db.py         # 两层版本不变式 + is_current 原子切换 + 幂等
python test/test_workflow.py    # 工作流闭环：挂起恢复/终审重入/申诉两层版本/状态隔离
python test/test_api.py        # REST 全链路 + RBAC + 个人视图 + 对外状态隔离
python test/test_mcp.py        # MCP 握手/工具/隔离
python -m src.cli golden       # golden 2/2
python -m src.cli evaluate     # 27 通测评集 8 项指标
```

验收红线（技术 Spec V2.1 §17）：发布自动率 0%（节点⑥无自动旁路）、must_review 人工覆盖 100%、
对外仅 `published & is_current`、CS-001 登记保留位不输出 finding。

## 安全约定

- LLM API Key 一律环境变量 `QC_LLM_API_KEY`，config.yaml 不存密钥；
- demo JWT secret 为占位值（`config.yaml:auth.secret`），生产注入强密钥或切 OIDC；
- 对外 API / MCP 仅只读授权（合规运营/系统管理员），中间态一律不可见。

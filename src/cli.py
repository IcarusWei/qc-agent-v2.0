# -*- coding: utf-8 -*-
"""
cli.py —— CLI 批处理入口（技术 Spec 第 6 章命令设计）。

子命令：
  inspect  批量初检：读输入目录/文件 → 执行六阶段 Pipeline → 输出初检报告 JSON
  golden   回归测试：跑 golden/ 样例 A/B，与期望输出逐字段比对（Phase 1 验收）
  evaluate 全量评测：跑测评集 inputs，与 labels 比对并输出 8 项指标报告（Phase 2 验收）

用法示例（项目根目录、虚拟环境激活后执行）：
  python -m src.cli inspect --inputs SourceData/.../inputs
  python -m src.cli golden
  python -m src.cli evaluate
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List

import yaml

from src.schemas import CallRecord, InspectionReport, LabelFile
from src.input_loader import load_call, load_calls
from src.llm_adapter import build_llm_adapter
from src.llm_judger import SemanticJudger
from src.aggregator import run_inspection
from src import evaluator

# 项目根目录（cli.py 位于 src/ 下，根为上一级）
ROOT = Path(__file__).resolve().parent.parent


def load_config(config_path: str = "config.yaml") -> Dict:
    """加载配置文件（LLM 参数、路径、规则开关）。"""
    path = Path(config_path)
    if not path.is_absolute():
        path = ROOT / path
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def build_judger(config: Dict) -> SemanticJudger:
    """按配置构建语义判定器（LLM 启用/禁用，供应商可替换；V2.1 支持模型级联）。"""
    adapter = build_llm_adapter(config.get("llm", {}), role="judge")
    # 级联开启时构建轻模型路由通道；级联关闭/未启用 LLM 时为 None（单通道兼容路径）
    cascade = (config.get("llm", {}) or {}).get("cascade", {}) or {}
    router_adapter = build_llm_adapter(config.get("llm", {}), role="router") \
        if cascade.get("enabled") else None
    return SemanticJudger(adapter, router_adapter)


def inspect_cmd(args, config: Dict) -> int:
    """批量初检：输出初检报告到 reports/ 目录。"""
    judger = build_judger(config)
    inputs = Path(args.inputs)
    if inputs.is_absolute() is False:
        inputs = ROOT / inputs
    # 支持单文件或目录批量
    records: List[CallRecord] = [load_call(inputs)] if inputs.is_file() else load_calls(str(inputs))
    reports_dir = ROOT / config.get("paths", {}).get("reports_dir", "reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    ok = 0
    for rec in records:
        report = run_inspection(rec, config, judger)
        out = reports_dir / f"{rec.call_id}.json"
        with open(out, "w", encoding="utf-8") as f:
            f.write(report.model_dump_json(indent=2))
        print(f"[inspect] {rec.call_id}: risk={report.call_risk_level} "
              f"findings={[f.rule_id for f in report.findings]} -> {out.name}")
        ok += 1
    print(f"[inspect] 完成 {ok} 通初检，报告目录: {reports_dir}")
    return 0


def _golden_compare(report: InspectionReport, expected: Dict) -> List[str]:
    """Golden 样例比对（技术 Spec V2.1 验收项 1：候选全列/组号/前提字段闭环断言）。

    比对维度：
      1. 风险等级（pass↔qualified 归一）/ 必审 / 无效标记 / 抽检标记；
      2. 命中规则集与等级（含候选全列：期望文件中列出的候选条目必须逐条出现）；
      3. 候选结构断言（样例 A 专项）：is_candidate / candidate_group_id / is_final_hit /
         precondition_met / value_match 与期望逐字段一致（产品 Spec V2.0 14.2/14.5）。
    """
    diffs: List[str] = []

    def norm(level: str) -> str:
        # V1.x 期望文件的 "pass" 与 V2.0 输出 "qualified" 归一（复审 P0-2）
        return "qualified" if level == "pass" else level

    if norm(report.call_risk_level) != norm(expected.get("call_risk_level")):
        diffs.append(f"call_risk_level 期望 {expected.get('call_risk_level')} 实际 {report.call_risk_level}")
    if report.must_review != expected.get("must_review"):
        diffs.append(f"must_review 期望 {expected.get('must_review')} 实际 {report.must_review}")
    if report.invalid_sample != expected.get("invalid_sample", False):
        diffs.append(f"invalid_sample 期望 {expected.get('invalid_sample')} 实际 {report.invalid_sample}")
    if report.sampled_review != expected.get("sampled_review", False):
        diffs.append(f"sampled_review 期望 {expected.get('sampled_review')} 实际 {report.sampled_review}")

    # 命中规则集比对（含候选全列）：期望的每条（含候选）都应在实际输出中出现
    exp_items = {f["rule_id"]: f for f in expected.get("findings", [])}
    act_items = {f.rule_id: f for f in report.findings}
    if set(exp_items) != set(act_items):
        diffs.append(f"命中规则集 期望 {sorted(exp_items)} 实际 {sorted(act_items)}")
    # 逐条比对等级与候选结构字段（V2.0 候选全列机制专项断言）
    for rid in set(exp_items) & set(act_items):
        exp_f, act_f = exp_items[rid], act_items[rid]
        if exp_f.get("severity") != act_f.severity:
            diffs.append(f"{rid} 等级 期望 {exp_f.get('severity')} 实际 {act_f.severity}")
        # 候选结构断言（产品 Spec V2.0 11.2 新增字段，golden 必须逐字段一致）
        for field in ("is_candidate", "candidate_group_id", "is_final_hit",
                      "precondition_met", "value_match"):
            if field in exp_f and exp_f[field] != getattr(act_f, field):
                diffs.append(f"{rid}.{field} 期望 {exp_f[field]} 实际 {getattr(act_f, field)}")
        if exp_f.get("candidate_reason") and not act_f.candidate_reason:
            diffs.append(f"{rid}.candidate_reason 期望非空 实际为空")
    return diffs


def golden_cmd(args, config: Dict) -> int:
    """Phase 1 验收：跑通产品 Spec 第 9 章 Golden Sample A/B 并逐字段比对。"""
    golden_dir = ROOT / config.get("paths", {}).get("golden_dir", "golden")
    judger = build_judger(config)
    all_pass = True
    for inp in sorted((golden_dir / "inputs").glob("*.json")):
        record = load_call(inp)
        report = run_inspection(record, config, judger)
        exp_path = golden_dir / "expected" / f"{record.call_id}.json"
        with open(exp_path, "r", encoding="utf-8") as f:
            expected = json.load(f)
        diffs = _golden_compare(report, expected)
        status = "PASS" if not diffs else "FAIL"
        all_pass &= not diffs
        print(f"[golden] {record.call_id}: {status}")
        for d in diffs:
            print(f"    - {d}")
        # 顺带输出实际报告便于人工核对
        print(f"    findings={[f.rule_id for f in report.findings]}")
    print(f"[golden] 回归结果: {'全部通过' if all_pass else '存在失败用例'}")
    return 0 if all_pass else 1


def evaluate_cmd(args, config: Dict) -> int:
    """Phase 2 验收：27 通测评集全量评测，输出 8 项指标报告。"""
    paths = config.get("paths", {})
    inputs_dir = args.inputs or paths.get("inputs_dir")
    labels_dir = args.labels or paths.get("labels_dir")
    judger = build_judger(config)
    records = load_calls(str(ROOT / inputs_dir) if not Path(inputs_dir).is_absolute() else inputs_dir)
    # 仅评测 TEST-* 样本（inputs 目录中的"输入示例.json"等非测评样本不纳入）
    records = [r for r in records if "TEST" in r.call_id]
    reports: List[InspectionReport] = []
    for rec in records:
        reports.append(run_inspection(rec, config, judger))
    metrics, per_sample = evaluator.evaluate(records, reports, str(ROOT / labels_dir))

    # —— 控制台输出摘要 ——
    print("\n===== 逐通比对明细 =====")
    all_pass = True
    for s in per_sample:
        status = "PASS" if s["pass"] else "FAIL"
        all_pass &= s["pass"]
        print(f"{s['sample_id']}: {status}  场景={s['scene_desc'] or '-'}")
        if not s["pass"]:
            print(f"    gt={s['gt_rules']} agent={s['agent_rules']}")
            for d in s["diffs"]:
                print(f"    - {d}")
    print("\n===== 验收指标（口径：DATA-QC-001 第四章） =====")
    for name, m in metrics.items():
        print(f"{name}: {m['value']}  ({m.get('target', '')}, 优先级 {m.get('priority', '')})")

    # —— 指标报告落盘（JSON + 人读 Markdown） ——
    reports_dir = ROOT / paths.get("reports_dir", "reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    with open(reports_dir / "metrics_report.json", "w", encoding="utf-8") as f:
        json.dump({"metrics": metrics, "per_sample": per_sample}, f, ensure_ascii=False, indent=2)
    lines = ["# 质检 Agent 全量评测指标报告（DATA-QC-001 口径）", "",
             "| 指标 | 结果 | 目标 |", "| ---- | ---- | ---- |"]
    for name, m in metrics.items():
        lines.append(f"| {name} | {m['value']} | {m.get('target', '')} |")
    lines += ["", "## 逐通明细", "", "| 样本 | 结果 | GT 命中 | Agent 命中 |", "| ---- | ---- | ---- | ---- |"]
    for s in per_sample:
        lines.append(f"| {s['sample_id']} | {'PASS' if s['pass'] else 'FAIL'} "
                     f"| {', '.join(s['gt_rules']) or '-'} | {', '.join(s['agent_rules']) or '-'} |")
        for d in s["diffs"]:
            lines.append(f"  - {d}")
    with open(reports_dir / "metrics_report.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"\n[evaluate] 指标报告已输出: {reports_dir / 'metrics_report.json'} / metrics_report.md")
    return 0 if all_pass else 1


def main(argv=None) -> int:
    """CLI 入口：子命令分发。"""
    parser = argparse.ArgumentParser(prog="qc-agent", description="电话审核全量质检 Agent CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="批量初检：读输入 → 出初检报告")
    p_inspect.add_argument("--inputs", required=True, help="输入 JSON 文件或目录")
    p_inspect.add_argument("--config", default="config.yaml", help="配置文件路径")

    p_golden = sub.add_parser("golden", help="Golden Sample A/B 回归测试（Phase 1 验收）")
    p_golden.add_argument("--config", default="config.yaml", help="配置文件路径")

    p_eval = sub.add_parser("evaluate", help="27 通测评集全量评测（Phase 2 验收）")
    p_eval.add_argument("--inputs", default=None, help="覆盖 inputs 目录")
    p_eval.add_argument("--labels", default=None, help="覆盖 labels 目录")
    p_eval.add_argument("--config", default="config.yaml", help="配置文件路径")

    args = parser.parse_args(argv)
    config = load_config(args.config)
    if args.command == "inspect":
        return inspect_cmd(args, config)
    if args.command == "golden":
        return golden_cmd(args, config)
    if args.command == "evaluate":
        return evaluate_cmd(args, config)
    return 2


if __name__ == "__main__":
    sys.exit(main())

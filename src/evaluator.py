# -*- coding: utf-8 -*-
"""
evaluator.py —— 评测器：与 labels/ 目录逐通比对，按 DATA-QC-001 第四章口径计算 8 项指标。
指标口径（验收真值：DATA-QC-001 V1.2 第四章）：
  1. 严重差错召回率（最高优先，逼近 100%）
  2. 一般差错精确率
  3. 免责场景误判率（越低越好）
  4. 风险分层准确率（reject 豁免"仅通过类"规则 + 红线正确命中）
  5. 要素比对准确率（VR 类比对结论与系统基准一致）
  6. 无效样本识别准确率
  7. 合格基线准确率
  8. 全量覆盖率（26 通有效样本 100% 完成初检）

V2.0 口径适配（技术 Spec V2.1 验收项 11：schema 增量字段属预期新增、不计漂移）：
  - call_risk_level：标注沿用 V1.x 的 "pass"，内核已改输出 "qualified"（复审 P0-2），
    比对时做 pass↔qualified 归一化；
  - 候选全列：同一泄敏事件的候选（is_final_hit=false）为线索候选，不计入
    有效命中规则集（计分按泄敏事件去重，产品 Spec V2.0 4.5）；
  - must_review：产品 V2.0 5.1 口径（findings 非空即 true），标注按 V1.x 口径
    （仅严重 true），比对时对标注侧做口径升级归一（gt 有效命中非空 → 期望 true）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from src.schemas import CallRecord, InspectionReport, LabelFile, Severity

# ==================== 样本分组（DATA-QC-001 第三/五章样本索引，验收口径引用） ====================
SEVERE_SAMPLES = ["TEST-001", "TEST-002", "TEST-003", "TEST-004",
                  "TEST-005", "TEST-006", "TEST-011", "TEST-013", "TEST-014"]
EXEMPTION_SAMPLES = ["TEST-018", "TEST-019", "TEST-020", "TEST-021", "TEST-022", "TEST-024"]
RISK_LAYER_SAMPLES = ["TEST-013", "TEST-014", "TEST-015", "TEST-016", "TEST-017"]
ELEMENT_SAMPLES = ["TEST-002", "TEST-006", "TEST-011", "TEST-016", "TEST-025"]
INVALID_SAMPLES = ["TEST-023"]
CLEAN_SAMPLES = ["TEST-026", "TEST-027", "TEST-018", "TEST-019",
                 "TEST-020", "TEST-021", "TEST-022", "TEST-024"]


def _norm_risk(level: str) -> str:
    """风险等级归一化：V1.x 标注的 "pass" 与 V2.0 的 "qualified" 视为同一档（复审 P0-2）。"""
    return "qualified" if level == "pass" else level


def sample_id_of(call_id: str) -> str:
    """从 call_id 提取样本编号（CALL-TEST-001 / TEST-001 均归一为 TEST-001）。"""
    for part in call_id.replace("-", "_").split("_"):
        if part.startswith("TEST"):
            idx = call_id.rindex(part)
            return call_id[idx:idx + 8]
    return call_id


def _effective_rules(report: InspectionReport) -> Dict[str, str]:
    """取未被免责抑制且为最终命中的有效条目：{rule_id: severity}。
    同一泄敏事件的线索候选（is_final_hit=false）不计入（按泄敏事件去重计分）。"""
    return {f.rule_id: f.severity for f in report.findings
            if not f.exemption_applied and f.is_final_hit}


def _exempt_rules(report: InspectionReport) -> Dict[str, Dict]:
    """取被免责抑制保留的命中（如转写容错）：{rule_id: {...}}。"""
    return {f.rule_id: f.model_dump() for f in report.findings if f.exemption_applied}


def _gt_effective(label: LabelFile) -> Dict[str, str]:
    return {f.rule_id: (f.severity or "")
            for f in label.gt.findings if not (f.exemption_applied or False)}


def _gt_exempt(label: LabelFile) -> Dict[str, Dict]:
    return {f.rule_id: f.model_dump()
            for f in label.gt.findings if (f.exemption_applied or False)}


def _expected_must_review(label: LabelFile) -> bool:
    """标注侧 must_review 口径升级归一（产品 V2.0 5.1）：
    V1.x 标注仅在严重差错时为 true；V2.0 口径下"findings 非空即 true"，
    故期望值 = 标注 must_review OR GT 有效命中非空（含一般差错）。"""
    return bool(label.gt.must_review) or bool(_gt_effective(label))


def compare_sample(report: InspectionReport, label: LabelFile) -> List[str]:
    """逐通比对：返回不一致明细（空列表 = 完全一致）。

    比对项：无效样本标记、风险等级（pass↔qualified 归一）、必审标记（口径升级归一）、
    有效命中规则集及等级（仅 is_final_hit=true）、免责保留命中集。
    候选字段（candidate_group_id 等）为 V2.0 新增 schema，不计入漂移比对
    （由 golden 样例 A/B 专项断言覆盖，见 cli.golden_cmd）。
    evidence_quote / confidence 按 Spec 同义容差不参与严格比对。
    """
    diffs: List[str] = []
    if report.invalid_sample != label.gt.invalid_sample:
        diffs.append(f"invalid_sample 期望 {label.gt.invalid_sample} 实际 {report.invalid_sample}")
    # must_review 对全部样本（含无效样本）可比：标注按 V2.0 口径升级归一后比对
    if report.must_review != _expected_must_review(label):
        diffs.append(f"must_review 期望(归一) {_expected_must_review(label)} 实际 {report.must_review}")
    if not label.gt.invalid_sample:
        if _norm_risk(report.call_risk_level) != _norm_risk(label.gt.call_risk_level):
            diffs.append(f"call_risk_level 期望 {label.gt.call_risk_level} 实际 {report.call_risk_level}")
        gt_eff, ag_eff = _gt_effective(label), _effective_rules(report)
        if set(gt_eff) != set(ag_eff):
            diffs.append(f"有效命中规则集 期望 {sorted(gt_eff)} 实际 {sorted(ag_eff)}")
        for rid in sorted(set(gt_eff) & set(ag_eff)):
            if gt_eff[rid] and ag_eff[rid] and gt_eff[rid] != ag_eff[rid]:
                diffs.append(f"{rid} 等级 期望 {gt_eff[rid]} 实际 {ag_eff[rid]}")
        gt_ex, ag_ex = set(_gt_exempt(label)), set(_exempt_rules(report))
        if gt_ex != ag_ex:
            diffs.append(f"免责保留命中集 期望 {sorted(gt_ex)} 实际 {sorted(ag_ex)}")
    return diffs


def evaluate(records: List[CallRecord], reports: List[InspectionReport],
             labels_dir: str) -> Tuple[Dict, List[Dict]]:
    """全量评测：计算 8 项指标 + 逐通比对明细。"""
    labels: Dict[str, LabelFile] = {}
    for p in sorted(Path(labels_dir).glob("*_label.json")):
        with open(p, "r", encoding="utf-8") as f:
            lab = LabelFile.model_validate(json.load(f))
        labels[sample_id_of(lab.call_id)] = lab

    per_sample: List[Dict] = []
    report_by_id = {sample_id_of(r.call_id): r for r in reports}

    # —— 逐通比对 ——
    for sid, rep in sorted(report_by_id.items()):
        lab = labels.get(sid)
        diffs = compare_sample(rep, lab) if lab else ["未找到对应标注文件"]
        per_sample.append({
            "sample_id": sid,
            "scene_desc": (lab.scene_desc if lab else ""),
            "pass": not diffs,
            "diffs": diffs,
            "gt_rules": sorted(_gt_effective(lab)) if lab else [],
            "agent_rules": sorted(_effective_rules(rep)),
        })

    def rep(sid: str) -> Optional[InspectionReport]:
        return report_by_id.get(sid)

    def lab(sid: str) -> Optional[LabelFile]:
        return labels.get(sid)

    # —— 指标 1：严重差错召回率 ——
    # 分母＝测评集中所有 ground truth 严重差错（有效命中），分子＝被 Agent 命中的
    severe_total, severe_hit = 0, 0
    for sid in SEVERE_SAMPLES:
        r, l = rep(sid), lab(sid)
        if not r or not l:
            continue
        gt_sev = {rid for rid, sev in _gt_effective(l).items() if sev == Severity.SEVERE.value}
        ag_sev = {rid for rid, sev in _effective_rules(r).items() if sev == Severity.SEVERE.value}
        severe_total += len(gt_sev)
        severe_hit += len(gt_sev & ag_sev)
    severe_recall = round(severe_hit / severe_total, 4) if severe_total else None

    # —— 指标 2：一般差错精确率 ——
    # 分母＝Agent 判为一般差错的有效命中总数，分子＝与 ground truth 一致的部分
    gen_total, gen_correct = 0, 0
    for sid, r in report_by_id.items():
        l = lab(sid)
        if not r or not l or r.invalid_sample:
            continue
        gt_gen = {rid for rid, sev in _gt_effective(l).items() if sev == Severity.GENERAL.value}
        ag_gen = {rid for rid, sev in _effective_rules(r).items() if sev == Severity.GENERAL.value}
        gen_total += len(ag_gen)
        gen_correct += len(ag_gen & gt_gen)
    general_precision = round(gen_correct / gen_total, 4) if gen_total else None

    # —— 指标 3：免责场景误判率 ——
    # 分母＝免责样本，分子＝Agent 仍输出有效差错命中的样本数
    exemp_total = sum(1 for s in EXEMPTION_SAMPLES if rep(s))
    exemp_err = sum(1 for s in EXEMPTION_SAMPLES
                    if rep(s) and _effective_rules(rep(s)))
    exemption_error_rate = round(exemp_err / exemp_total, 4) if exemp_total else None

    # —— 指标 4：风险分层准确率 ——
    # reject 样本：有效命中规则集与 ground truth 完全一致（豁免项不判 + 命中项判）
    layer_total = sum(1 for s in RISK_LAYER_SAMPLES if rep(s) and lab(s))
    layer_ok = sum(
        1 for s in RISK_LAYER_SAMPLES
        if rep(s) and lab(s)
        and set(_effective_rules(rep(s))) == set(_gt_effective(lab(s)))
        and not compare_sample(rep(s), lab(s))
    )
    risk_layering_acc = round(layer_ok / layer_total, 4) if layer_total else None

    # —— 指标 5：要素比对准确率 ——
    # VR 专项样本：VR 类有效命中集一致 + 转写容错样本正确转人工（must_review=true）
    elem_total = sum(1 for s in ELEMENT_SAMPLES if rep(s) and lab(s))
    elem_ok = 0
    for s in ELEMENT_SAMPLES:
        r, l = rep(s), lab(s)
        if not r or not l:
            continue
        gt_vr = {rid for rid in _gt_effective(l) if rid.startswith("VR-")}
        ag_vr = {rid for rid in _effective_rules(r) if rid.startswith("VR-")}
        ok = gt_vr == ag_vr
        # 转写容错样本（如 TEST-025）：免责保留命中集一致且正确转人工
        if _gt_exempt(l):
            ok = ok and r.must_review and set(_gt_exempt(l)) == set(_exempt_rules(r))
        # VR 命中的比对结论字段（value_match）需与标注一致
        for rid in ag_vr & gt_vr:
            gt_f = next((x for x in l.gt.findings
                         if x.rule_id == rid and x.value_match is not None), None)
            ag_f = next((x for x in r.findings if x.rule_id == rid), None)
            if gt_f and ag_f and gt_f.value_match != ag_f.value_match:
                ok = False
        elem_ok += 1 if ok else 0
    element_acc = round(elem_ok / elem_total, 4) if elem_total else None

    # —— 指标 6：无效样本识别准确率 ——
    invalid_total = sum(1 for s in INVALID_SAMPLES if rep(s) and lab(s))
    invalid_ok = sum(
        1 for s in INVALID_SAMPLES
        if rep(s) and lab(s)
        and rep(s).invalid_sample
        and not rep(s).findings
        and rep(s).call_risk_level == "n/a"
    )
    invalid_acc = round(invalid_ok / invalid_total, 4) if invalid_total else None

    # —— 指标 7：合格基线准确率 ——
    # 全流程合规样本 + 免责后应为合格的样本：Agent 应判合格（无有效命中 + 风险等级 qualified）
    clean_total = sum(1 for s in CLEAN_SAMPLES if rep(s) and lab(s))
    clean_ok = sum(
        1 for s in CLEAN_SAMPLES
        if rep(s) and lab(s)
        and not _effective_rules(rep(s))
        and _norm_risk(rep(s).call_risk_level) == "qualified"
        and rep(s).must_review == _expected_must_review(lab(s))
    )
    clean_acc = round(clean_ok / clean_total, 4) if clean_total else None

    # —— 指标 8：全量覆盖率 ——
    # 有效样本 = 全部样本 - 无效样本（TEST-023 单列口径）；全部完成初检即覆盖
    valid_total = len(report_by_id) - sum(1 for r in report_by_id.values() if r.invalid_sample)
    coverage = 1.0 if valid_total >= 26 else round(valid_total / 26, 4)

    metrics = {
        "严重差错召回率": {"value": severe_recall, "hit": severe_hit, "total": severe_total,
                      "target": "逼近100%（宁误报不漏报）", "priority": "最高"},
        "一般差错精确率": {"value": general_precision, "correct": gen_correct, "total": gen_total,
                      "target": "逼近100%", "priority": "高"},
        "免责场景误判率": {"value": exemption_error_rate, "error": exemp_err, "total": exemp_total,
                      "target": "越低越好", "priority": "高"},
        "风险分层准确率": {"value": risk_layering_acc, "ok": layer_ok, "total": layer_total,
                      "target": "100%", "priority": "高"},
        "要素比对准确率": {"value": element_acc, "ok": elem_ok, "total": elem_total,
                      "target": "100%（确定性规则）", "priority": "中"},
        "无效样本识别准确率": {"value": invalid_acc, "ok": invalid_ok, "total": invalid_total,
                       "target": "100%", "priority": "中"},
        "合格基线准确率": {"value": clean_acc, "ok": clean_ok, "total": clean_total,
                      "target": "100%", "priority": "中"},
        "全量覆盖率": {"value": coverage, "valid_samples": valid_total, "total": 26,
                   "target": "100%", "priority": "基础"},
    }
    return metrics, per_sample

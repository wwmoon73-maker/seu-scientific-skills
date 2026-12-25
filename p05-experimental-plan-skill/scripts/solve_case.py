#!/usr/bin/env python3
"""One-command entry point for the experimental-plan generation/refinement Skill.

Usage:
    python3 /skills/weekly-skill/scripts/solve_case.py \
        --input /input/case.json --task /input/task.md --out /app/output --work /app/work

The script always writes a structured result (even on partial input) and never
raises away the evidence: parse failures are reported as status="failed".
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import plan_engine as engine  # noqa: E402


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _fmt(value: Any, max_len: int = 240) -> str:
    if value is None:
        return "—"
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)
    text = text.replace("\n", " ")
    return text if len(text) <= max_len else text[: max_len - 1] + "…"


def render_markdown(result: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append(f"# Experimental Plan Result / 实验方案结果 — {result.get('case_id')}")
    lines.append("")
    lines.append(f"- **Status**: `{result.get('status')}`")
    lines.append(f"- **Engine**: `{result.get('skill_engine_version')}`")
    lines.append(f"- **Summary**: {result.get('summary')}")
    lines.append(f"- **Goal**: {result.get('goal')}")
    lines.append("")

    lines.append("## 1. Hypothesis and variables / 假设与变量")
    lines.append("")
    for h in result.get("hypotheses", []):
        lines.append(f"- **{h.get('hypothesis_id', 'H')}**: {h.get('statement')}")
        if h.get("null_hypothesis"):
            lines.append(f"  - Null: {h.get('null_hypothesis')}")
        if h.get("falsification_criterion"):
            lines.append(f"  - Falsification: {h.get('falsification_criterion')}")
        if h.get("needs_expert_confirmation"):
            lines.append("  - Status: derived draft; needs expert confirmation.")
    lines.append("")
    lines.append("| Variable | Role | Value / levels | Unit | Domain | Operational definition |")
    lines.append("|---|---|---|---|---|---|")
    for v in result.get("variables", []):
        if not isinstance(v, dict):
            continue
        lines.append(
            "| "
            + " | ".join(
                _fmt(x, 120).replace("|", "/")
                for x in (
                    v.get("name"),
                    v.get("role"),
                    v.get("value_or_levels", v.get("levels")),
                    v.get("unit"),
                    v.get("allowed_domain"),
                    v.get("operational_definition"),
                )
            )
            + " |"
        )
    lines.append("")

    lines.append("## 2. Controls / 对照")
    lines.append("")
    for c in result.get("controls", []):
        lines.append(f"- **{c.get('control_type')}** — {c.get('purpose')} Excludes: {_fmt(c.get('excludes'))}. Status: `{c.get('status')}`")
    lines.append("")

    lines.append("## 3. Candidate evaluation and selection / 候选方案评估与选择")
    lines.append("")
    lines.append("| Candidate | Version | Feasible | Cost | Duration (h) | Hard violations | Rank |")
    lines.append("|---|---|---|---|---|---|---|")
    for ev in result.get("candidate_analysis", []):
        lines.append(
            f"| {ev.get('candidate_id')} | {ev.get('version')} | {ev.get('feasible')} | "
            f"{ev.get('cost', {}).get('final_total')} | {ev.get('duration', {}).get('final_hours')} | "
            f"{len(ev.get('hard_violations', []))} | {ev.get('rank_score')} |"
        )
    lines.append("")
    selected = result.get("selected_plan") or {}
    lines.append(f"**Initial selected candidate**: `{selected.get('candidate_id')}` (feasible={selected.get('feasible')})")
    lines.append("")

    lines.append("## 4. Selected and revised plan / 选定与修订方案")
    lines.append("")
    revised = result.get("revised_plan") or {}
    lines.append(f"- **Final/revised candidate**: `{revised.get('candidate_id')}` (version `{revised.get('version')}`, feasible `{revised.get('feasible')}`)")
    lines.append(f"- **Cost**: {_fmt((revised.get('cost') or {}).get('final_total'))} {(revised.get('cost') or {}).get('currency') or ''} (basis: {(revised.get('cost') or {}).get('basis')})")
    lines.append(f"- **Duration**: {_fmt((revised.get('duration') or {}).get('final_hours'))} h (basis: {(revised.get('duration') or {}).get('basis')})")
    lines.append(f"- **Selection rationale**: {revised.get('selection_rationale')}")
    lines.append("")
    lines.append("### Parameters / 参数")
    lines.append("")
    lines.append("| Parameter | Value | Unit | Allowed domain | Source |")
    lines.append("|---|---|---|---|---|")
    for p in result.get("parameters", []):
        lines.append(
            f"| {_fmt(p.get('parameter'), 100)} | {_fmt(p.get('value'), 120)} | {_fmt(p.get('unit'), 40)} | {_fmt(p.get('allowed_domain'), 160)} | {_fmt(p.get('source'), 120)} |"
        )
    lines.append("")
    lines.append("### Steps / 步骤")
    lines.append("")
    for idx, s in enumerate(result.get("steps", []), start=1):
        dur = s.get("duration_min")
        duration_text = f"{dur} min" if dur is not None else "duration not specified"
        lines.append(f"{idx}. **{s.get('name')}** ({duration_text}) — {_fmt(s.get('description'), 300)}")
    lines.append("")
    lines.append("### Resources / 资源")
    lines.append("")
    lines.append("| Resource | Qty | Unit | Unit price | Cost | Available / remaining | Substitute | Source |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for r in result.get("resources", []):
        lines.append(
            f"| {_fmt(r.get('name'), 100)} | {_fmt(r.get('quantity'), 50)} | {_fmt(r.get('unit'), 40)} | {_fmt(r.get('unit_price'), 50)} | {_fmt(r.get('cost'), 50)} | {_fmt(r.get('capacity_or_remaining'), 50)} | {_fmt(r.get('substitutes'), 80)} | {_fmt(r.get('source'), 100)} |"
        )
    lines.append("")

    resource_schedule = (result.get("schedule") or {}).get("resource_schedule") if isinstance(result.get("schedule"), dict) else None
    if isinstance(resource_schedule, dict):
        lines.append("### Capacity schedule / 容量排程")
        lines.append("")
        lines.append(f"- **Status**: `{resource_schedule.get('status')}` (valid={resource_schedule.get('valid')}, mode={resource_schedule.get('mode')}, nodes={((resource_schedule.get('search') or {}).get('nodes_explored'))})")
        if resource_schedule.get("message"):
            lines.append(f"- **Message**: {resource_schedule.get('message')}")
        if resource_schedule.get("schedule"):
            lines.append("")
            lines.append("| Job | Start | End | Demand | Locked | Changed |")
            lines.append("|---|---:|---:|---|---|---|")
            for entry in resource_schedule.get("schedule", []):
                lines.append(f"| {entry.get('job_id')} | {entry.get('start')} | {entry.get('end')} | {_fmt(entry.get('demand'), 80)} | {entry.get('locked')} | {entry.get('changed')} |")
        for conflict in resource_schedule.get("conflicts", []):
            lines.append(f"- **Conflict `{conflict.get('code')}`** interval={_fmt(conflict.get('interval'), 100)} tasks={_fmt(conflict.get('tasks'), 100)} excess={conflict.get('excess')}: {conflict.get('message')} Suggestion: {conflict.get('suggestion')}")
        lines.append("")

    lines.append("### Decision criteria / 判读标准")
    lines.append("")
    for c in result.get("decision_criteria", []):
        lines.append(f"- {c.get('criterion')} (threshold: {_fmt(c.get('threshold'))}; type: {c.get('type')})")
    lines.append("")

    lines.append("## 5. Revision and impact on conclusion scope / 修订与结论范围影响")
    lines.append("")
    for c in result.get("change_log", []):
        lines.append(f"- **{c.get('change_id')} · {c.get('field')}**: `{_fmt(c.get('from'))}` → `{_fmt(c.get('to'))}` — {c.get('reason')} Impact: {c.get('impact')}")
    impact = result.get("impact_on_conclusion_scope", {})
    lines.append("")
    lines.append(f"- **Change summary**: {_fmt(impact.get('change_summary'), 600)}")
    lines.append(f"- **Quantified deltas**: {_fmt(impact.get('quantified_deltas'), 600)}")
    for label, key in (
        ("Supported", "supported_claims"),
        ("Weakened / unsupported", "weakened_or_unsupported_claims"),
        ("Not testable", "not_testable_within_revised_plan"),
        ("Follow-up", "required_follow_up"),
    ):
        for item in impact.get(key, []):
            lines.append(f"- **{label}**: {item}")
    lines.append("")

    lines.append("## 6. Arithmetic trace / 算术与校验依据")
    lines.append("")
    for a in result.get("arithmetic", []):
        expr = a.get("expression")
        lines.append(f"- **{a.get('id')} · {a.get('name')}**: `{expr}` → **{a.get('value')} {a.get('unit') or ''}** (inputs: {_fmt(a.get('inputs'), 160)})")
    lines.append("")

    lines.append("## 7. Evidence, risks, and confirmations / 依据、风险与确认项")
    lines.append("")
    for s in result.get("sources", []):
        lines.append(f"- **{s.get('source_id')}**: {s.get('title')} — locator: `{s.get('locator')}`; text status: `{s.get('text_extraction_status', 'not_attempted')}`")
    lines.append("")
    for r in result.get("risks", [])[:20]:
        lines.append(f"- **{r.get('risk_id')} · {r.get('category')}**: {r.get('failure_mode')} Trigger: {_fmt(r.get('threshold_or_trigger'), 160)} Response: {_fmt(r.get('contingency') or r.get('immediate_response'), 220)}")
    lines.append("")
    for c in result.get("confirmations", []):
        lines.append(f"- **{c.get('confirmation_id')} · {c.get('domain')}**: {c.get('item')} Status: `{c.get('status')}`")
    lines.append("")

    lines.append("## 8. Assumptions, uncertainties, and missing information / 假设、不确定性与缺失项")
    lines.append("")
    for a in result.get("assumptions", []):
        lines.append(f"- Assumption: {_fmt(a.get('assumption') if isinstance(a, dict) else a, 300)}")
    for u in result.get("uncertainties", []):
        lines.append(f"- Uncertainty: {_fmt(u.get('item') if isinstance(u, dict) else u, 300)}")
    for m in result.get("missing_information", []):
        lines.append(f"- Missing: {m}")
    lines.append("")

    lines.append("## 9. Self-check / 自检")
    lines.append("")
    for c in result.get("self_check", []):
        lines.append(f"- [{'x' if c.get('passed') else ' '}] {c.get('rubric_zh')} / {c.get('rubric_en')}: {c.get('evidence')}")
    lines.append("")
    return "\n".join(lines)


def build_validation_report(result: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "case_id": result.get("case_id"),
        "status": result.get("status"),
        "engine_version": result.get("skill_engine_version"),
        "hard_constraints_passed": (result.get("validation") or {}).get("hard_constraints_passed"),
        "contract_required_fields": result.get("contract_required_fields"),
        "contract_field_status": result.get("contract_field_status"),
        "missing_information": result.get("missing_information"),
        "selected_validation": (result.get("validation") or {}).get("selected_validation"),
        "candidate_feasibility": [
            {
                "candidate_id": c.get("candidate_id"),
                "feasible": c.get("feasible"),
                "hard_violation_codes": [v.get("code") for v in c.get("hard_violations", [])],
                "warnings": [w.get("code") for w in c.get("warnings", [])],
            }
            for c in result.get("candidate_analysis", [])
        ],
        "revised_candidate_feasibility": [
            {
                "candidate_id": c.get("candidate_id"),
                "feasible": c.get("feasible"),
                "hard_violation_codes": [v.get("code") for v in c.get("hard_violations", [])],
                "warnings": [w.get("code") for w in c.get("warnings", [])],
            }
            for c in result.get("candidate_analysis_under_revision", [])
        ],
        "resource_schedule": None if not isinstance((result.get("schedule") or {}).get("resource_schedule"), dict) else {
            "status": result["schedule"]["resource_schedule"].get("status"),
            "valid": result["schedule"]["resource_schedule"].get("valid"),
            "mode": result["schedule"]["resource_schedule"].get("mode"),
            "objective": result["schedule"]["resource_schedule"].get("objective"),
            "conflict_count": len(result["schedule"]["resource_schedule"].get("conflicts", [])),
            "search": result["schedule"]["resource_schedule"].get("search"),
        },
        "self_check": result.get("self_check"),
        "honesty_note": "Planning scenarios are prospective; no live lab, vendor quote, booking, safety approval, ethics approval, or measured future response is asserted.",
    }


def make_failed_result(case_id: str, error: str, input_path: Optional[Path], task_present: bool) -> Dict[str, Any]:
    return {
        "case_id": case_id,
        "task_type": "generate_and_revise_plan",
        "status": "failed",
        "summary": f"Failed to parse or process case.json: {error}",
        "goal": None,
        "skill_engine_version": engine.ENGINE_VERSION,
        "hypotheses": [],
        "variables": [],
        "controls": [],
        "steps": [],
        "parameters": [],
        "resources": [],
        "decision_criteria": [],
        "risks": [],
        "contingencies": [],
        "confirmations": [],
        "candidate_analysis": [],
        "candidate_analysis_under_revision": [],
        "selected_plan": None,
        "revised_plan": None,
        "revision": None,
        "change_log": [],
        "impact_on_conclusion_scope": {},
        "budget_and_cost": {},
        "schedule": {},
        "arithmetic": [],
        "validation": {"hard_constraints_passed": False},
        "sources": [],
        "evidence": [],
        "assumptions": [],
        "uncertainties": [{"item": error, "kind": "parse_or_runtime_failure"}],
        "missing_information": [error],
        "traceability": {
            "input_file": str(input_path.resolve()) if input_path else None,
            "task_md_present": task_present,
            "engine_version": engine.ENGINE_VERSION,
            "generated_at_utc": engine.now_iso(),
        },
        "self_check": [],
        "contract_required_fields": [],
        "contract_field_status": {},
        "contract_values": {},
        "output_contract_echo": None,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Generate and revise a constrained experimental plan from case.json.")
    parser.add_argument("--input", default="/input/case.json", help="Path to case.json")
    parser.add_argument("--task", default="/input/task.md", help="Path to task.md")
    parser.add_argument("--out", default="/app/output", help="Output directory")
    parser.add_argument("--work", default="/app/work", help="Working directory for intermediate traces")
    parser.add_argument("--pretty", action="store_true", help="Print full JSON summary instead of a compact summary")
    parser.add_argument("--strict", action="store_true", help="Exit nonzero when result status is failed")
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    task_path = Path(args.task)
    out_dir = Path(args.out)
    work_dir = Path(args.work)
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    task_md = ""
    if task_path.exists():
        try:
            task_md = task_path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            print(f"WARNING: could not read task.md: {exc}", file=sys.stderr)

    case_obj: Dict[str, Any]
    try:
        if not input_path.exists():
            raise FileNotFoundError(f"Input file not found: {input_path}")
        raw = input_path.read_text(encoding="utf-8-sig")
        loaded = json.loads(raw)
        if not isinstance(loaded, dict):
            raise ValueError("case.json must be a JSON object")
        case_obj = loaded
    except Exception as exc:
        failed = make_failed_result("unknown-case", f"{type(exc).__name__}: {exc}", input_path, bool(task_md))
        _write_json(out_dir / "result.json", failed)
        _write_json(out_dir / "validation_report.json", build_validation_report(failed))
        (out_dir / "result.md").write_text(render_markdown(failed), encoding="utf-8")
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1 if args.strict else 0

    try:
        result = engine.solve_case(case_obj, task_md=task_md, input_file=str(input_path))
    except Exception as exc:  # defensive: preserve evidence even on engine bug
        tb = traceback.format_exc()
        failed = make_failed_result(engine.extract_case_id(case_obj), f"{type(exc).__name__}: {exc}", input_path, bool(task_md))
        failed["traceback"] = tb
        _write_json(out_dir / "result.json", failed)
        _write_json(out_dir / "validation_report.json", build_validation_report(failed))
        (out_dir / "result.md").write_text(render_markdown(failed), encoding="utf-8")
        print(f"FAILED: {exc}\n{tb}", file=sys.stderr)
        return 1 if args.strict else 0

    # Primary result and companion artifacts.
    _write_json(out_dir / "result.json", result)
    _write_json(out_dir / "validation_report.json", build_validation_report(result))
    _write_json(out_dir / "evidence.json", {"case_id": result.get("case_id"), "sources": result.get("sources"), "evidence": result.get("evidence")})
    _write_json(out_dir / "arithmetic_trace.json", {"case_id": result.get("case_id"), "arithmetic": result.get("arithmetic")})
    _write_json(out_dir / "change_log.json", {"case_id": result.get("case_id"), "change_log": result.get("change_log"), "impact_on_conclusion_scope": result.get("impact_on_conclusion_scope")})
    _write_json(
        work_dir / "candidate_analysis.json",
        {
            "case_id": result.get("case_id"),
            "original": result.get("candidate_analysis"),
            "under_revision": result.get("candidate_analysis_under_revision"),
        },
    )
    (out_dir / "result.md").write_text(render_markdown(result), encoding="utf-8")

    summary = {
        "status": result.get("status"),
        "case_id": result.get("case_id"),
        "selected_candidate": (result.get("selected_plan") or {}).get("candidate_id"),
        "revised_candidate": ((result.get("revised_plan") or {}).get("candidate_id") if isinstance(result.get("revised_plan"), dict) else None),
        "final_feasible": ((result.get("revised_plan") or {}).get("feasible") if isinstance(result.get("revised_plan"), dict) else None),
        "hard_violations": len(((result.get("revised_plan") or {}).get("hard_violations") or []) if isinstance(result.get("revised_plan"), dict) else []),
        "arithmetic_entries": len(result.get("arithmetic", [])),
        "resource_schedule_status": ((result.get("schedule") or {}).get("resource_schedule") or {}).get("status") if isinstance(result.get("schedule"), dict) else None,
        "missing_information": result.get("missing_information"),
        "outputs": {
            "result_json": str((out_dir / "result.json").resolve()),
            "result_md": str((out_dir / "result.md").resolve()),
            "validation_report": str((out_dir / "validation_report.json").resolve()),
            "evidence": str((out_dir / "evidence.json").resolve()),
        },
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2 if args.pretty else None))
    if args.strict and result.get("status") == "failed":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

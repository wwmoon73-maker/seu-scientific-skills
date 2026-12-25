#!/usr/bin/env python3
"""Audit result.json against case.json and the Skill's hard output contract.

Usage:
    python3 /skills/weekly-skill/scripts/plan_audit.py \
        --case /input/case.json --result /app/output/result.json \
        --task /input/task.md --out /app/work/audit_report.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import plan_engine as engine  # noqa: E402
import resource_scheduler as scheduler  # noqa: E402

PLACEHOLDER_MARKERS = ("TODO", "TBD", "FIXME", "[derive]", "lorem ipsum")


def walk_strings(obj: Any, path: str = "") -> List[tuple[str, str]]:
    out: List[tuple[str, str]] = []
    if isinstance(obj, str):
        out.append((path, obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            out.extend(walk_strings(v, f"{path}.{k}" if path else str(k)))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.extend(walk_strings(v, f"{path}[{i}]"))
    return out


def approx_equal(a: Any, b: Any, tol: float = 1e-5) -> bool:
    try:
        if any(isinstance(v, bool) or not math.isfinite(float(v)) for v in (a, b)):
            return False
        return abs(float(a) - float(b)) <= tol * max(1.0, abs(float(a)), abs(float(b)))
    except Exception:
        return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", default="/input/case.json")
    parser.add_argument("--result", default="/app/output/result.json")
    parser.add_argument("--task", default="/input/task.md")
    parser.add_argument("--out", default="/app/work/audit_report.json")
    args = parser.parse_args()
    case_path = Path(args.case)
    result_path = Path(args.result)
    report: Dict[str, Any] = {"checks": [], "failures": [], "warnings": [], "passed": True}

    def check(name: str, passed: bool, detail: Any = None, severity: str = "failure") -> None:
        entry = {"name": name, "passed": bool(passed), "detail": detail, "severity": severity}
        report["checks"].append(entry)
        if not passed:
            if severity == "failure":
                report["failures"].append(entry)
                report["passed"] = False
            else:
                report["warnings"].append(entry)

    if not case_path.exists():
        check("case_file_exists", False, str(case_path))
        report["passed"] = False
    if not result_path.exists():
        check("result_file_exists", False, str(result_path))
        report["passed"] = False
    if report["failures"]:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1

    case = json.loads(case_path.read_text(encoding="utf-8-sig"))
    result = json.loads(result_path.read_text(encoding="utf-8-sig"))
    check("result_is_object", isinstance(result, dict), type(result).__name__)
    if not isinstance(result, dict):
        result = {}

    expected_case_id = engine.extract_case_id(case)
    check("case_id_matches", str(result.get("case_id")) == str(expected_case_id), {"expected": expected_case_id, "actual": result.get("case_id")})
    check("status_valid", result.get("status") in {"complete", "partial", "failed"}, result.get("status"))

    # Output contract fields.
    contract = engine.extract_output_contract(case)
    required_fields = engine.extract_required_field_names(contract)
    missing_fields = []
    unpopulated = []
    empty_but_allowed = []
    for field in required_fields:
        if field not in result:
            missing_fields.append(field)
        else:
            value = result.get(field)
            if isinstance(value, dict) and value.get("status") == "unpopulated":
                unpopulated.append(field)
            elif value is None or value == "":
                unpopulated.append(field)
            elif value in ([], {}):
                empty_but_allowed.append(field)
    check("output_contract_fields_present", not missing_fields, {"required": required_fields, "missing": missing_fields})
    check("output_contract_fields_populated", not unpopulated, {"unpopulated": unpopulated})

    # Six-element coverage.
    required_sections = {
        "hypotheses": result.get("hypotheses"),
        "variables": result.get("variables"),
        "controls": result.get("controls"),
        "steps": result.get("steps"),
        "parameters": result.get("parameters"),
        "resources": result.get("resources"),
        "decision_criteria": result.get("decision_criteria"),
        "risks": result.get("risks"),
        "confirmations": result.get("confirmations"),
    }
    empty_sections = [k for k, v in required_sections.items() if not v]
    check("six_elements_present", not empty_sections, {"empty": empty_sections})

    # Candidate coverage.
    candidates = engine.extract_candidates(case)
    expected_ids = [str(c.get("_candidate_id")) for c in candidates]
    analyzed_ids = [str(c.get("candidate_id")) for c in result.get("candidate_analysis", []) if isinstance(c, dict)]
    missing_candidates = [cid for cid in expected_ids if cid not in analyzed_ids]
    check("all_candidates_analyzed", not missing_candidates, {"expected": expected_ids, "analyzed": analyzed_ids, "missing": missing_candidates})

    # Arithmetic recomputation.
    arithmetic = result.get("arithmetic", [])
    check("arithmetic_nonempty", isinstance(arithmetic, list) and bool(arithmetic), len(arithmetic) if isinstance(arithmetic, list) else type(arithmetic).__name__)
    bad_arith = []
    if isinstance(arithmetic, list):
        for entry in arithmetic:
            if not isinstance(entry, dict):
                bad_arith.append({"entry": entry, "reason": "not an object"})
                continue
            expr = entry.get("expression")
            inputs = entry.get("inputs", {})
            value = entry.get("value")
            if not isinstance(inputs, dict):
                bad_arith.append({"id": entry.get("id"), "reason": "inputs must be an object"})
                continue
            if expr == "sum(step durations; parallel group uses max)":
                # The engine stores the maximum for each parallel group.
                groups = inputs.get("parallel_groups")
                durations = [inputs.get("serial_minutes")]
                if isinstance(groups, dict):
                    durations.extend(groups.values())
                if (not isinstance(groups, dict)
                        or not all(engine.is_number(x) and x >= 0 for x in durations)
                        or not engine.is_number(value)
                        or not math.isclose(math.fsum(durations), value, rel_tol=0,
                                            abs_tol=0.0005 * (len(durations) + 1) + 1e-9)):
                    bad_arith.append({"id": entry.get("id"), "reason": "invalid duration breakdown or total"})
                continue
            if not expr or value is None:
                bad_arith.append({"id": entry.get("id"), "reason": "missing expression or value"})
                continue
            # Re-evaluate only single-line expressions whose variables are numeric inputs.
            if "\n" not in str(expr) and all(engine.to_number(v) is not None for v in inputs.values() if not isinstance(v, (dict, list))):
                recomputed = engine.safe_eval_expression(str(expr), {k: v for k, v in inputs.items() if engine.to_number(v) is not None})
                if recomputed is not None and not approx_equal(recomputed, value, 1e-4):
                    bad_arith.append({"id": entry.get("id"), "expression": expr, "inputs": inputs, "recorded": value, "recomputed": recomputed})
    check("arithmetic_recomputes", not bad_arith, bad_arith)

    # Cost breakdown sums and budget checks.
    bad_costs = []
    for ev in result.get("candidate_analysis", []):
        if not isinstance(ev, dict):
            continue
        cost = ev.get("cost") or {}
        breakdown = cost.get("breakdown") or []
        amounts = [engine.to_number(line.get("amount")) for line in breakdown if isinstance(line, dict)]
        if amounts and all(a is not None for a in amounts):
            total = sum(amounts)
            recorded = cost.get("final_total")
            if recorded is not None and (not engine.is_number(recorded) or not math.isclose(total, recorded, rel_tol=0, abs_tol=0.005 * (len(amounts) + 1) + 1e-9)):
                bad_costs.append({"candidate_id": ev.get("candidate_id"), "breakdown_sum": round(total, 4), "final_total": cost.get("final_total")})
    check("cost_breakdown_sums_match", not bad_costs, bad_costs)

    # Source grounding.
    case_sources = engine.extract_sources(case, case_path.resolve().parent)
    result_sources = result.get("sources")
    if case_sources:
        check("sources_preserved", bool(result_sources), {"case_sources": len(case_sources), "result_sources": len(result_sources or [])})
    elif result.get("status") == "complete":
        check("source_gap_explicit", bool(result.get("uncertainties")), "Input declares no sources; complete status should carry explicit source uncertainty.", severity="warning")

    # Placeholder scan.
    found_placeholders = []
    for path, text in walk_strings(result):
        for marker in PLACEHOLDER_MARKERS:
            if marker.lower() in text.lower():
                found_placeholders.append({"path": path, "marker": marker})
    check("no_placeholder_markers", not found_placeholders, found_placeholders)

    # Final feasibility.
    revised = result.get("revised_plan") or {}
    if isinstance(revised, dict) and revised.get("feasible") is False:
        check("final_plan_feasibility", False, "revised/final plan still violates a hard constraint; status must be partial and decision must be explicit.", severity="warning")
    else:
        check("final_plan_feasibility", True, revised.get("feasible") if isinstance(revised, dict) else None)

    # Optional capacity-schedule verification: revalidate feasible schedules and diagnostics.
    resource_schedule = None
    if isinstance(result.get("schedule"), dict):
        resource_schedule = result["schedule"].get("resource_schedule")
    if resource_schedule is None and isinstance(revised, dict):
        resource_schedule = revised.get("resource_schedule")
    if resource_schedule is not None:
        schedule_audit = scheduler.audit_schedule_report(resource_schedule)
        check("resource_schedule_recomputes", schedule_audit.get("passed") is True, schedule_audit.get("failures") or schedule_audit.get("checks"))

    # Task.md source read note.
    task_path = Path(args.task)
    check("task_md_available", task_path.exists(), str(task_path), severity="warning")

    report["case_id"] = expected_case_id
    report["result_status"] = result.get("status")
    report["summary"] = {
        "checks": len(report["checks"]),
        "failures": len(report["failures"]),
        "warnings": len(report["warnings"]),
        "passed": report["passed"],
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

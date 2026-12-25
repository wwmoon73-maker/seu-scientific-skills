#!/usr/bin/env python3
"""Inspect an arbitrary case.json and print the parts that drive the plan workflow.

Usage:
    python3 /skills/weekly-skill/scripts/schema_probe.py --input /input/case.json --out /app/work/schema_summary.md
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import plan_engine as engine  # noqa: E402


def summarize(value: Any, depth: int = 2, max_items: int = 8) -> Any:
    if depth < 0:
        return f"<{type(value).__name__}>"
    if isinstance(value, dict):
        return {str(k): summarize(v, depth - 1, max_items) for k, v in list(value.items())[:max_items]}
    if isinstance(value, list):
        return [summarize(v, depth - 1, max_items) for v in value[:max_items]] + (
            [f"... ({len(value) - max_items} more)"] if len(value) > max_items else []
        )
    if isinstance(value, str) and len(value) > 300:
        return value[:300] + "…"
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default="/input/case.json")
    parser.add_argument("--task", default="/input/task.md")
    parser.add_argument("--out", default="/app/work/schema_summary.md")
    args = parser.parse_args()
    input_path = Path(args.input)
    out_path = Path(args.out)
    case = json.loads(input_path.read_text(encoding="utf-8-sig"))
    task_path = Path(args.task)
    task_text = task_path.read_text(encoding="utf-8-sig", errors="replace") if task_path.exists() else ""
    case_id = engine.extract_case_id(case)
    contract = engine.extract_output_contract(case)
    required_fields = engine.extract_required_field_names(contract)
    candidates = engine.extract_candidates(case)
    resources = engine.extract_resources(case)
    domains = engine.extract_domains(case, candidates)
    revision_blocks = engine.extract_revision_blocks(case)
    schedule_contract = engine.extract_schedule_contract(case)
    state = engine.merge_revision_state(case)
    sources = engine.extract_sources(case, input_path.resolve().parent)
    files = engine.discover_input_files(input_path)

    lines: List[str] = []
    lines.append(f"# Case schema probe — {case_id}")
    lines.append("")
    lines.append("## Top-level keys")
    for key, value in case.items():
        typ = type(value).__name__
        size = len(value) if isinstance(value, (dict, list, str)) else ""
        lines.append(f"- `{key}` — {typ}{f' (len={size})' if size != '' else ''}")
    lines.append("")
    lines.append("## Goal")
    lines.append(engine.extract_goal(case))
    lines.append("")
    lines.append("## Task file")
    lines.append(f"- Path: `{args.task}`")
    lines.append(f"- Exists: `{task_path.exists()}` | characters: `{len(task_text)}`")
    if task_text:
        excerpt = "\n".join(task_text.splitlines()[:12])
        lines.append("```text")
        lines.append(excerpt[:1200])
        lines.append("```")
    lines.append("")
    lines.append("## Output contract")
    lines.append(f"- Raw type: `{type(contract).__name__ if contract is not None else 'missing'}`")
    lines.append(f"- Parsed required fields: {required_fields if required_fields else '[] (inspect raw contract)'}")
    lines.append("```json")
    lines.append(json.dumps(summarize(contract, depth=3), ensure_ascii=False, indent=2))
    lines.append("```")
    lines.append("")
    lines.append(f"## Candidate plans ({len(candidates)})")
    for idx, cand in enumerate(candidates, start=1):
        cid, ver = engine._candidate_identity(cand, None, idx)
        lines.append(f"### Candidate {idx}: `{cid}` (version `{ver}`)")
        lines.append("```json")
        lines.append(json.dumps(summarize({k: v for k, v in cand.items() if not str(k).startswith("_")}, depth=2), ensure_ascii=False, indent=2))
        lines.append("```")
    lines.append("")
    lines.append(f"## Resource / price / booking contract ({len(resources)} items)")
    for r in resources:
        lines.append(
            f"- `{r.get('resource_id')}` | {r.get('name')} | unit={r.get('unit')} | price={r.get('unit_price')} "
            f"| currency={r.get('currency')} | remaining={r.get('remaining')} | available={r.get('available')} "
            f"| substitutes={r.get('substitutes')} | path=`{r.get('_path')}`"
        )
    lines.append("")
    lines.append(f"## Finite parameter domains ({len(domains)} keys)")
    lines.append("```json")
    lines.append(json.dumps(summarize(domains, depth=2), ensure_ascii=False, indent=2))
    lines.append("```")
    lines.append("")
    lines.append("## Budget and time constraints")
    lines.append(f"- Base budget: {json.dumps(state.get('base_budget'), ensure_ascii=False)}")
    lines.append(f"- Revised budget: {json.dumps(state.get('revised_budget'), ensure_ascii=False)}")
    lines.append(f"- Base time limit: {json.dumps(state.get('base_time_limit'), ensure_ascii=False)}")
    lines.append(f"- Revised time limit: {json.dumps(state.get('revised_time_limit'), ensure_ascii=False)}")
    lines.append(f"- Unavailable resources: {state.get('unavailable')}")
    lines.append(f"- Domain updates: {json.dumps(state.get('domain_updates'), ensure_ascii=False)}")
    lines.append("")
    lines.append(f"## Revision blocks ({len(revision_blocks)})")
    for block in revision_blocks:
        lines.append(f"### `{block.get('path')}`")
        lines.append("```json")
        lines.append(json.dumps(summarize(block.get("data"), depth=3), ensure_ascii=False, indent=2))
        lines.append("```")
    lines.append("")
    lines.append("## Capacity schedule contract (optional)")
    lines.append(f"- Present: `{schedule_contract is not None}`")
    if schedule_contract is not None:
        lines.append("```json")
        lines.append(json.dumps(summarize(schedule_contract, depth=3), ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("- Fixed job times are locked unless allow_reschedule/auto_stagger or task-level adjustable=true explicitly permits rescheduling.")
        lines.append("- Inspect resource concurrent_capacity/booking_windows and task demands before relying on any schedule result.")
    lines.append("")
    lines.append(f"## Declared sources ({len(sources)})")
    for s in sources:
        lines.append(
            f"- `{s.get('source_id')}` | {s.get('title')} | locator=`{s.get('locator')}` | exists=`{s.get('file_exists')}` | resolved=`{s.get('resolved_path')}`"
        )
    lines.append("")
    lines.append("## Sibling input files")
    for f in files:
        lines.append(f"- `{f['path']}` ({f['bytes']} bytes, {f['suffix']})")
    lines.append("")
    lines.append("## Extracted values to verify against task.md and sources")
    lines.append("- Candidate count, IDs, versions, parameter units, resource IDs, prices, capacities, currency, and revision trigger semantics.")
    lines.append("- Any field not mapped above must be added by the Agent when filling `output_contract` fields.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"case_id": case_id, "required_fields": required_fields, "candidates": len(candidates), "resources": len(resources), "domains": len(domains), "revision_blocks": len(revision_blocks), "sources": len(sources), "sibling_files": len(files), "out": str(out_path.resolve())}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

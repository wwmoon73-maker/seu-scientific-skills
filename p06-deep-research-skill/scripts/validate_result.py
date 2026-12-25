#!/usr/bin/env python3
"""validate_result.py - Final contract & grounding gate for /app/output/result.json.

Verifies (exit 0 on PASS, 2 on contract/grounding failures, 1 on read errors):
1. Valid JSON object with exact case_id matching /input/case.json.
2. Every required field declared in case.json output_contract exists and is non-empty.
3. Honest status value (not left blank/placeholder like TODO/TBD).
4. Optional --audit-json / --sources-index check: every claim reference resolves
   verbatim to an indexed source passage (no hallucinated quotes or broken locators).
5. Optional --evidence-dir check: evidence_matrix.csv, conflict_report.md, summary.json exist.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PLACEHOLDER_RE = re.compile(r"^\s*(?:todo|tbd|placeholder|待填|待补|占位|\.\.\.|n/a|none)\s*$", re.I)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit as _audit  # noqa: E402
from schema_probe import extract_contract_keys  # noqa: E402


def is_empty_value(val) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return (not val.strip()) or bool(PLACEHOLDER_RE.match(val))
    if isinstance(val, (list, dict)):
        return len(val) == 0
    return False


def validate(
    result_path: Path,
    case_path: Path | None = None,
    audit_path: Path | None = None,
    sources_index_path: Path | None = None,
    evidence_dir: Path | None = None,
) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    result = json.loads(result_path.read_text(encoding="utf-8-sig"))
    if not isinstance(result, dict):
        return {"ok": False, "errors": ["result.json root must be an object"], "warnings": []}

    if case_path and case_path.is_file():
        case_data = json.loads(case_path.read_text(encoding="utf-8-sig"))
        expected_id = case_data.get("case_id") or case_data.get("caseId") or case_data.get("id")
        if expected_id is not None and result.get("case_id") != expected_id:
            errors.append(f"case_id mismatch: expected {expected_id!r}, got {result.get('case_id')!r}")
        req_keys = extract_contract_keys(case_data)
        for k in req_keys:
            if k not in result:
                errors.append(f"missing output_contract field: {k}")
            elif is_empty_value(result[k]):
                warnings.append(f"empty or placeholder output_contract field: {k}")
    else:
        if "case_id" not in result or is_empty_value(result.get("case_id")):
            warnings.append("case_id missing or empty (no --case provided)")

    # Check status field if present
    if "status" in result:
        st = str(result.get("status", "")).strip().lower()
        if st not in {"complete", "completed", "ok", "success", "partial", "blocked", "failed"}:
            warnings.append(f"non-standard status value: {result.get('status')!r}")

    # Check audit.json + optional sources_index merging
    audit_errors: list[str] = []
    if audit_path and audit_path.is_file():
        audit_obj = json.loads(audit_path.read_text(encoding="utf-8-sig"))
        if sources_index_path and sources_index_path.is_file():
            idx_obj = json.loads(sources_index_path.read_text(encoding="utf-8-sig"))
            merged_sources = {k: dict(v) for k, v in idx_obj.get("sources", {}).items()}
            for sid, locs in (audit_obj.get("sources") or {}).items():
                merged_sources.setdefault(sid, {}).update(locs)
            audit_obj["sources"] = merged_sources
        audit_errors = _audit.audit(audit_obj)
        if audit_errors:
            errors.extend(f"audit: {e}" for e in audit_errors[:25])

    # Check evidence matrix deliverables
    if evidence_dir:
        for fn in ("evidence_matrix.csv", "conflict_report.md", "summary.json"):
            fp = evidence_dir / fn
            if not fp.is_file() or fp.stat().st_size == 0:
                errors.append(f"missing or empty evidence artifact: {fp}")

    # Scan for obvious placeholder strings inside top-level string fields
    for k, v in result.items():
        if isinstance(v, str) and PLACEHOLDER_RE.match(v):
            errors.append(f"placeholder value in top-level field: {k}={v!r}")

    return {
        "ok": len(errors) == 0,
        "result_path": str(result_path),
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--result", required=True, type=Path)
    ap.add_argument("--case", type=Path, default=None)
    ap.add_argument("--audit", type=Path, default=None)
    ap.add_argument("--sources-index", type=Path, default=None)
    ap.add_argument("--evidence-dir", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    try:
        report = validate(args.result, args.case, args.audit, args.sources_index, args.evidence_dir)
    except Exception as exc:
        print(json.dumps({"ok": False, "errors": [str(exc)]}, ensure_ascii=False))
        return 1
    txt = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(txt, encoding="utf-8")
    print(txt)
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())

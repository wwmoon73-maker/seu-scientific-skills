#!/usr/bin/env python3
"""schema_probe.py - Step 1 inspector for Deep Research Skill (std-lib only).

Reads /input/case.json, /input/task.md, and lists all mounted materials under
the input directory so the agent saves early exploration turns and captures the
exact case_id and output_contract fields verbatim.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def extract_contract_keys(obj) -> list[str]:
    if not isinstance(obj, dict):
        return []
    for k in ("output_contract", "outputContract", "required_fields", "output_schema"):
        val = obj.get(k)
        if isinstance(val, dict):
            # Support schema objects with "properties" or "required"
            if isinstance(val.get("required"), list) and val["required"]:
                return [str(x) for x in val["required"]]
            if isinstance(val.get("properties"), dict) and val["properties"]:
                return [str(x) for x in val["properties"].keys()]
            if isinstance(val.get("fields"), list):
                out = []
                for item in val["fields"]:
                    if isinstance(item, str):
                        out.append(item)
                    elif isinstance(item, dict) and item.get("name"):
                        out.append(str(item["name"]))
                if out:
                    return out
            if isinstance(val.get("fields"), dict):
                return [str(x) for x in val["fields"].keys()]
            return [str(x) for x in val.keys()]
        if isinstance(val, list):
            out = []
            for item in val:
                if isinstance(item, str):
                    out.append(item)
                elif isinstance(item, dict) and item.get("name"):
                    out.append(str(item["name"]))
            return out
    return []


def collect_materials(root: Path, skip_names: set[str]) -> list[dict]:
    items = []
    if not root.is_dir():
        return items
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(root).as_posix()
        if p.name in skip_names and p.parent == root:
            continue
        ext = p.suffix.lower()
        kind = (
            "pdf" if ext == ".pdf"
            else "table" if ext in {".csv", ".tsv", ".xlsx"}
            else "json" if ext in {".json", ".jsonl"}
            else "text" if ext in {".md", ".txt", ".tex", ".rst", ".html", ".xml", ".bib", ".ris"}
            else "other"
        )
        items.append({
            "rel_path": rel,
            "abs_path": str(p),
            "bytes": p.stat().st_size,
            "ext": ext,
            "kind": kind,
            "sha256_16": sha256_file(p),
        })
    return items


def probe(case_path: Path, task_path: Path | None, input_dir: Path | None) -> dict:
    case_data = {}
    case_error = None
    if case_path.is_file():
        try:
            case_data = json.loads(case_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            case_error = str(exc)
    else:
        case_error = f"missing case file: {case_path}"

    task_text = ""
    if task_path and task_path.is_file():
        task_text = task_path.read_text(encoding="utf-8-sig", errors="replace")

    root = input_dir if input_dir else case_path.parent
    materials = collect_materials(root, {case_path.name, task_path.name if task_path else ""})
    case_id = case_data.get("case_id") or case_data.get("caseId") or case_data.get("id")
    contract_keys = extract_contract_keys(case_data)
    top_keys = sorted(case_data.keys()) if isinstance(case_data, dict) else []

    # Pull helpful question/constraint previews without fabricating missing fields
    question = None
    for qk in ("question", "research_question", "prompt", "objective", "goal", "topic", "task"):
        v = case_data.get(qk)
        if isinstance(v, str) and v.strip():
            question = v.strip()[:600]
            break

    return {
        "case_path": str(case_path),
        "case_error": case_error,
        "case_id": case_id,
        "top_keys": top_keys,
        "contract_keys": contract_keys,
        "output_contract_raw": case_data.get("output_contract") or case_data.get("outputContract"),
        "question_preview": question,
        "task_md_bytes": len(task_text.encode("utf-8")) if task_text else 0,
        "task_md_preview": task_text[:600].strip() if task_text else "",
        "input_dir": str(root),
        "material_count": len(materials),
        "materials": materials,
    }


def render_md(info: dict) -> str:
    lines = [
        "# Input Schema & Material Probe",
        "",
        f"- **case_id**: `{info['case_id']}`" if info["case_id"] is not None else "- **case_id**: *(MISSING — inspect case.json manually)*",
        f"- **case_path**: `{info['case_path']}`",
        f"- **input_dir**: `{info['input_dir']}`",
        f"- **materials**: `{info['material_count']}` file(s)",
    ]
    if info["case_error"]:
        lines.append(f"- **case_error**: `{info['case_error']}`")
    lines += [
        "",
        "## case.json Top-Level Keys",
        ", ".join(f"`{k}`" for k in info["top_keys"]) or "*(none)*",
        "",
        "## Required `output_contract` Keys",
    ]
    if info["contract_keys"]:
        for k in info["contract_keys"]:
            lines.append(f"- `{k}`")
    else:
        lines.append("*(not explicitly declared under standard keys — read case.json & task.md verbatim)*")
    if info["question_preview"]:
        lines += ["", "## Research Question Preview", info["question_preview"]]
    lines += [
        "",
        "## Mounted Materials",
        "| # | rel_path | kind | bytes | sha256_16 |",
        "|---:|---|---|---:|---|",
    ]
    for i, m in enumerate(info["materials"], 1):
        lines.append(f"| {i} | `{m['rel_path']}` | {m['kind']} | {m['bytes']} | `{m['sha256_16']}` |")
    if not info["materials"]:
        lines.append("| — | *(no companion files found)* | — | — | — |")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, type=Path, help="Path to case.json")
    ap.add_argument("--task", type=Path, default=None, help="Path to task.md")
    ap.add_argument("--input-dir", type=Path, default=None, help="Directory holding materials (default: case.json parent)")
    ap.add_argument("--out", type=Path, default=None, help="Output Markdown summary path")
    ap.add_argument("--json-out", type=Path, default=None, help="Optional JSON summary path")
    args = ap.parse_args()

    info = probe(args.input, args.task, args.input_dir)
    md = render_md(info)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(md, encoding="utf-8")
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print(md)
    return 0 if not info["case_error"] else 1


if __name__ == "__main__":
    sys.exit(main())

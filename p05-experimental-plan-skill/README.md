# Experimental Plan Generator & Optimizer Skill (`v6`)

Reusable, stdlib-only Agent Skill for structured scientific experimental planning (`generate_and_revise_plan`): turns research goals, scientific sources, and resource/budget/time constraints into auditable, schedulable, revision-tracked experimental protocols.

## Quick Start

```bash
# 1. Inspect input schema and index mounted PDF/text sources (no manual copy-paste)
python3 scripts/schema_probe.py --input /input/case.json --task /input/task.md --out /app/work/schema_summary.md
python3 scripts/ingest_sources.py --input-dir /input --out /app/work/sources_index.json

# 2. Run deterministic evaluation, arithmetic, candidate ranking, and revision engine
python3 scripts/solve_case.py --input /input/case.json --task /input/task.md --out /app/output --work /app/work --pretty

# 3. Search verbatim passages to ground remaining fields without hallucinating citations
python3 scripts/ingest_sources.py --index /app/work/sources_index.json --search "control reagent" --top 10

# 4. Run independent post-generation audit
python3 scripts/plan_audit.py --case /input/case.json --result /app/output/result.json --task /input/task.md --out /app/work/audit_report.json
```

## What Changed in `v6`
- **Slimmer entry prompt (`SKILL.md`: 16.5 KB -> ~5.1 KB)**: Moved optional `schedule_contract` syntax and search details into `references/scheduling_spec.md` (loaded only on demand) so the Agent focuses squarely on the six scientific elements, exact arithmetic, revision lineage, and source grounding.
- **Deterministic source indexing (`scripts/ingest_sources.py`)**: Extracts page/section-level verbatim passages from PDFs (`pdftotext -layout`) and text/CSV/JSON files with `--search` and `--get` CLI lookup.
- **Leaner package footprint**: Removed the 131 KB `minimal_result.json` dump and moved the test suite outside the Skill package so the Agent cannot accidentally consume huge example artifacts in context.

## Layout
- `SKILL.md` — Concise 6-step execution workflow for bounded-budget Agent runs
- `scripts/` — Pure Python 3.9+ stdlib tools (`schema_probe.py`, `ingest_sources.py`, `solve_case.py`, `plan_engine.py`, `resource_scheduler.py`, `plan_audit.py`)
- `references/` — Workflow, output contract, validation rules, evidence & safety boundaries, rubric checklist, and on-demand `scheduling_spec.md`
- `examples/` — Explicitly labeled synthetic minimal inputs & scheduling vectors
- `SUBMISSION.md` — Structured task / design / validation summary

## Limitations
- Does not replace real laboratory safety, ethics, procurement, or equipment booking approvals; all confirmation fields remain `not_confirmed`.
- Requires `pdftotext` for direct PDF text extraction (scanned PDFs are marked `blocked` unless OCR is provided by the host environment).

# Scientific Agent Skills (Deep Research & Experimental Protocol)

Reusable, **stdlib-only Python 3.9+** Agent Skills built for structured, verifiable scientific workflows under bounded request/time budgets. Zero external API keys, zero network calls required, zero hidden test answers included.

## Included Skills

| Directory | Task | Key Capabilities |
|---|---|---|
| [`p06-deep-research-skill/`](./p06-deep-research-skill/) | Deep Research & Literature Evidence Synthesis (`v4`) | 5-step budget-aware workflow, `schema_probe.py`, `ingest_sources.py` (page/section verbatim index + keyword search), `audit.py`, `matrix.py --sources-index` (deduped evidence matrix CSV + conflict report MD), `validate_result.py` |
| [`p05-experimental-plan-skill/`](./p05-experimental-plan-skill/) | Experimental Plan Generation & Optimization (`v6`) | 6-step workflow covering hypotheses/variables, controls, equipment/materials, exact budget/duration arithmetic, parameter bounds, FMEA risks, revision lineage, verbatim source indexing (`ingest_sources.py`), optional multi-device scheduling (`resource_scheduler.py`), and independent `plan_audit.py` |

## Usage

Install either directory as your Agent Skill root (each contains a standalone `SKILL.md` with YAML frontmatter, `scripts/`, `references/`, and `SUBMISSION.md`), then follow the step-by-step CLI commands inside `SKILL.md`.

## Safety & License

- No credentials, API keys, personal data, or private datasets are stored in this repository.
- Planning outputs keep all safety, ethics, procurement, and booking approvals explicitly marked `not_confirmed`.
- Released under the [MIT License](./LICENSE).

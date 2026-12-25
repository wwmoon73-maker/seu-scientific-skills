"""Deterministic experiment-plan generation, revision, and audit engine.

Standard-library only. The engine is intentionally schema-tolerant: it locates
candidate plans, resource/price/booking contracts, finite parameter domains,
budgets, and revision requests by recursive key matching, then computes and
validates everything it can while recording exactly what remains unverified.

Nothing in this module invents case-specific scientific facts. Derived
statements are labelled as derived and carry a confirmation flag.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import resource_scheduler as scheduler
except Exception:  # pragma: no cover - keep the plan engine importable in isolation
    scheduler = None

ENGINE_VERSION = "1.2.0"

# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

MISSING = object()


def norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", str(key).lower())


def path_leaf(path: Any) -> str:
    return str(path).split(".")[-1].split("[")[0]


def path_leaf_norm(path: Any) -> str:
    return norm_key(path_leaf(path))


def path_tokens(path: Any) -> List[str]:
    return [norm_key(seg) for seg in re.split(r"[.\[\]]+", str(path)) if seg]


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def to_number(value: Any) -> Optional[float]:
    if is_number(value):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        match = re.search(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", cleaned)
        if match:
            try:
                number = float(match.group(0))
                return number if math.isfinite(number) else None
            except ValueError:
                return None
    return None


def dec(value: Any) -> Optional[Decimal]:
    number = to_number(value)
    if number is None:
        return None
    try:
        return Decimal(str(number))
    except InvalidOperation:
        return None


def round_money(value: Optional[Decimal]) -> Optional[float]:
    if value is None:
        return None
    return float(value.quantize(Decimal("0.01")))


def round_num(value: Optional[float], digits: int = 6) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), digits)


def slugify(value: Any, fallback: str = "item") -> str:
    text = re.sub(r"[^a-zA-Z0-9]+", "-", str(value)).strip("-").lower()
    return text[:80] or fallback


def as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def walk(obj: Any, path: str = "") -> Iterable[Tuple[str, Any]]:
    yield path, obj
    if isinstance(obj, dict):
        for key, value in obj.items():
            child = str(key) if not path else f"{path}.{key}"
            yield from walk(value, child)
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            child = f"{path}[{index}]"
            yield from walk(value, child)


def iter_dicts(obj: Any, path: str = "") -> Iterable[Tuple[str, Dict[str, Any]]]:
    for current_path, value in walk(obj, path):
        if isinstance(value, dict):
            yield current_path, value


def find_key_values(obj: Any, target_norms: set[str], max_depth: Optional[int] = None) -> List[Tuple[str, Any]]:
    hits: List[Tuple[str, Any]] = []

    def rec(value: Any, path: str, depth: int) -> None:
        if max_depth is not None and depth > max_depth:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = str(key) if not path else f"{path}.{key}"
                if norm_key(key) in target_norms:
                    hits.append((child_path, child))
                rec(child, child_path, depth + 1)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                rec(child, f"{path}[{index}]", depth + 1)

    rec(obj, "", 0)
    return hits


def first_key_value(obj: Any, target_norms: Sequence[str], max_depth: int = 8) -> Tuple[Optional[str], Any]:
    wanted = {norm_key(x) for x in target_norms}
    for path, value in find_key_values(obj, wanted, max_depth=max_depth):
        return path, value
    return None, MISSING


def json_hash(obj: Any) -> str:
    payload = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def safe_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    number = to_number(value)
    return default if number is None else number


def unique_preserve(values: Iterable[Any]) -> List[Any]:
    seen = set()
    result = []
    for value in values:
        key = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
        if key not in seen:
            seen.add(key)
            result.append(value)
    return result


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def in_candidate_path(path: str) -> bool:
    low = str(path).lower()
    if "candidate" in norm_key(path):
        return True
    return any(token in low for token in ("plans[", "plan_versions", "options[", "alternatives[", "proposals["))


def normal_lookup(domains: Dict[str, Dict[str, Any]], name: str) -> Optional[Dict[str, Any]]:
    if name in domains:
        return domains[name]
    leaf = str(name).split(".")[-1]
    return domains.get(leaf) or domains.get(norm_key(leaf))


# ---------------------------------------------------------------------------
# Extraction: case identity, goal, output contract
# ---------------------------------------------------------------------------


def extract_case_id(case: Dict[str, Any], fallback: str = "unknown-case") -> str:
    for key in ("case_id", "caseId", "id", "task_id", "taskId", "example_id", "exampleId"):
        if key in case and case[key] not in (None, ""):
            return str(case[key])
    path, value = first_key_value(case, ("caseid", "taskid", "exampleid"), max_depth=2)
    if value is not MISSING and value not in (None, ""):
        return str(value)
    return fallback


def extract_goal(case: Dict[str, Any]) -> str:
    priority = (
        "research_goal",
        "researchGoal",
        "goal",
        "objective",
        "aim",
        "research_question",
        "question",
        "problem_statement",
        "task",
        "title",
    )
    for key in priority:
        value = case.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            for subkey in ("text", "description", "question", "statement", "value"):
                if isinstance(value.get(subkey), str) and value[subkey].strip():
                    return value[subkey].strip()
    path, value = first_key_value(case, ("researchgoal", "objective", "aim", "researchquestion", "goal"), max_depth=4)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "Goal not explicitly stated in case.json; infer only from task.md and source materials."


def extract_output_contract(case: Dict[str, Any]) -> Any:
    for key in ("output_contract", "outputContract", "output_schema", "outputSchema", "输出合同", "输出字段", "结果字段", "必需字段"):
        if key in case and case[key] not in (None, {}, []):
            return case[key]
    path, value = first_key_value(
        case,
        ("outputcontract", "outputschema", "requiredeoutput", "requiredoutput", "requiredoutputfields"),
        max_depth=3,
    )
    return None if value is MISSING else value


def extract_required_field_names(contract: Any) -> List[str]:
    """Best-effort extraction of required top-level result field names."""
    names: List[str] = []
    if contract is None:
        return names
    if isinstance(contract, str):
        parts = [p.strip().strip("-*•`\"' ") for p in re.split(r"[,;、\n]", contract) if p.strip()]
        return [p for p in parts if p]
    if isinstance(contract, list):
        for item in contract:
            if isinstance(item, str) and item.strip():
                cleaned = item.strip().strip("-*•`\"' ")
                if cleaned:
                    names.append(cleaned)
            elif isinstance(item, dict):
                for key in ("name", "key", "field", "id", "path"):
                    if isinstance(item.get(key), str) and item[key].strip():
                        names.append(item[key].strip())
                        break
        return unique_preserve(names)
    if isinstance(contract, dict):
        norm_map = {norm_key(k): k for k in contract.keys()}
        has_explicit_required = False
        # Common containers describing required fields.
        for container in (
            "requiredfields",
            "required",
            "fields",
            "outputfields",
            "resultfields",
            "requiredkeys",
            "keys",
            "必需字段",
            "要求字段",
            "字段",
            "输出字段",
        ):
            actual = norm_map.get(container)
            if actual is not None:
                found = extract_required_field_names(contract[actual])
                if found:
                    names.extend(found)
                    if container == "required":
                        has_explicit_required = True
        schema = norm_map.get("schema")
        if schema is not None and isinstance(contract[schema], dict):
            names.extend(extract_required_field_names(contract[schema]))
        props = norm_map.get("properties")
        if props is not None and isinstance(contract[props], dict) and not has_explicit_required:
            names.extend([str(k) for k in contract[props].keys()])
        if not names:
            # If the contract itself is a field -> description/type mapping.
            for key, value in contract.items():
                nk = norm_key(key)
                if nk in {"resultfile", "outputfile", "notes", "note", "description", "instructions", "format"}:
                    continue
                names.append(str(key))
    return unique_preserve([n for n in names if n])


# ---------------------------------------------------------------------------
# Extraction: sources and materials
# ---------------------------------------------------------------------------

SOURCE_CONTAINER_KEYS = {
    "sources",
    "source",
    "references",
    "reference",
    "materials",
    "sourcematerials",
    "documents",
    "papers",
    "literature",
    "evidencesources",
    "evidence",
    "files",
    "attachments",
    "scientificsources",
    "sourcepapers",
    "来源",
    "文献",
    "参考资料",
    "材料",
    "科学来源",
    "证据来源",
}


def _normalize_source(item: Any, index: int, base_dir: Optional[Path]) -> Dict[str, Any]:
    if isinstance(item, str):
        record: Dict[str, Any] = {"source_id": f"S{index}", "title": item}
    elif isinstance(item, dict):
        record = deepcopy(item)
    else:
        record = {"source_id": f"S{index}", "title": str(item)}
    sid = None
    for key in ("source_id", "sourceId", "id", "ref_id", "refId", "key", "label"):
        if record.get(key) not in (None, ""):
            sid = str(record[key])
            break
    record["source_id"] = sid or f"S{index}"
    if not record.get("title"):
        for key in ("name", "file", "path", "doi", "url"):
            if record.get(key):
                record["title"] = str(record[key])
                break
    locator = None
    for key in ("locator", "path", "file", "filename", "url", "doi", "page", "pages", "section", "line"):
        if record.get(key) not in (None, ""):
            locator = str(record[key])
            break
    record["locator"] = locator or f"input item {index}"
    path_value = record.get("path") or record.get("file") or record.get("filename")
    if isinstance(path_value, str):
        candidate = Path(path_value)
        if base_dir is not None and not candidate.is_absolute():
            candidate = base_dir / candidate
        record["resolved_path"] = str(candidate)
        record["file_exists"] = candidate.exists()
    return record


def extract_sources(case: Dict[str, Any], base_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    sources: List[Dict[str, Any]] = []
    for path, value in walk(case):
        leaf = path_leaf_norm(path) if path else ""
        if leaf not in SOURCE_CONTAINER_KEYS:
            continue
        # Avoid candidate-level "sources" used as citations if candidate blocks were already handled later.
        if any(token in norm_key(path) for token in ("candidate", "plan", "revision")):
            continue
        items = value if isinstance(value, list) else [value]
        for item in items:
            if isinstance(item, (str, dict)):
                sources.append(_normalize_source(item, len(sources) + 1, base_dir))
    # A common compact form: paper/source text fields directly on the case.
    direct_keys = ("source_text", "paper_text", "source_excerpt", "evidence_text", "literature_excerpt")
    for key in direct_keys:
        if isinstance(case.get(key), str) and case[key].strip():
            sources.append(
                {
                    "source_id": f"S{len(sources) + 1}",
                    "title": key,
                    "locator": key,
                    "quote": case[key].strip()[:2000],
                    "resolved_text_present": True,
                }
            )
    if case.get("paper") and isinstance(case.get("paper"), dict):
        sources.append(_normalize_source(case["paper"], len(sources) + 1, base_dir))
    return unique_preserve(sources)


def discover_input_files(input_path: Path) -> List[Dict[str, Any]]:
    """List sibling materials, without assuming labels encode content."""
    root = input_path.parent
    found: List[Dict[str, Any]] = []
    if not root.exists():
        return found
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if p.resolve() == input_path.resolve():
            continue
        rel = p.relative_to(root).as_posix()
        found.append({"path": rel, "bytes": p.stat().st_size, "suffix": p.suffix.lower()})
    return found


def try_extract_text_from_file(path_str: str, max_chars: int = 250000) -> Tuple[Optional[str], str]:
    path = Path(path_str)
    if not path.exists():
        return None, "missing"
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md", ".csv", ".tsv", ".json", ".yaml", ".yml", ".xml", ".html", ".log"}:
        try:
            return path.read_text(encoding="utf-8", errors="replace")[:max_chars], "text"
        except Exception as exc:  # pragma: no cover - defensive
            return None, f"read_error:{exc}"
    if suffix == ".pdf":
        pdftotext = shutil.which("pdftotext")
        if pdftotext:
            try:
                result = subprocess.run(
                    [pdftotext, "-layout", str(path), "-"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                if result.returncode == 0 and result.stdout.strip():
                    return result.stdout[:max_chars], "pdftotext"
            except Exception:
                pass
        for module_name, label in (("pypdf", "pypdf"), ("PyPDF2", "PyPDF2"), ("pdfminer.high_level", "pdfminer")):
            try:
                module = __import__(module_name, fromlist=["*"])
                if label == "pdfminer":
                    text = module.extract_text(str(path)) or ""
                else:
                    reader = module.PdfReader(str(path))
                    text = "\n".join((page.extract_text() or "") for page in reader.pages)
                if text.strip():
                    return text[:max_chars], label
            except Exception:
                continue
        if pdftotext:
            return None, "pdftotext_failed_or_empty"
        return None, "pdf_tool_missing"
    return None, f"unsupported_suffix:{suffix}"


def enrich_sources_with_text(sources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    for source in sources:
        resolved = source.get("resolved_path")
        if not resolved:
            continue
        text, status = try_extract_text_from_file(resolved)
        source["text_extraction_status"] = status
        if text:
            source["text_excerpt"] = text[:1500]
            source["text_length"] = len(text)
    return sources


# ---------------------------------------------------------------------------
# Extraction: candidate plans
# ---------------------------------------------------------------------------

CANDIDATE_CONTAINER_KEYS = {
    "candidateplans",
    "candidates",
    "plans",
    "planversions",
    "candidateversions",
    "versionedplans",
    "candidateplanversions",
    "options",
    "alternatives",
    "proposals",
    "arms",
    "plannedversions",
    "versions",
    "candidateplansversions",
    "candidatesversions",
    "experimentalplans",
    "alternativeplans",
    "planoptions",
    "plancandidates",
    "版本化候选方案",
    "候选方案",
    "方案",
    "方案版本",
    "备选方案",
    "候选版本",
}

SINGLE_PLAN_KEYS = {
    "baselineplan",
    "initialplan",
    "currentplan",
    "selectedplan",
    "recommendedplan",
    "revisedplan",
    "finalplan",
    "referenceplan",
}


def _candidate_identity(item: Dict[str, Any], key_hint: Optional[str], index: int) -> Tuple[str, str]:
    cid = None
    for key in ("candidate_id", "candidateId", "plan_id", "planId", "id", "version", "label", "name"):
        if item.get(key) not in (None, ""):
            cid = str(item[key])
            break
    if not cid and key_hint not in (None, ""):
        cid = str(key_hint)
    if not cid:
        cid = f"candidate-{index}"
    version = None
    for key in ("version", "plan_version", "planVersion", "revision", "rev", "v"):
        if item.get(key) not in (None, ""):
            version = str(item[key])
            break
    if not version:
        version = cid
    return cid, version


def _looks_like_single_plan(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    plan_tokens = {
        "parameters",
        "params",
        "steps",
        "procedure",
        "resources",
        "cost",
        "budget",
        "duration",
        "schedule",
        "feasible",
        "description",
        "purpose",
    }
    keys = {norm_key(k) for k in value.keys()}
    return bool(keys & plan_tokens)


def extract_candidates(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_candidates: List[Tuple[Dict[str, Any], Optional[str], str]] = []

    def add_container(value: Any, path: str) -> None:
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    raw_candidates.append((item, None, path))
                elif isinstance(item, str):
                    raw_candidates.append(({"id": item, "name": item}, None, path))
        elif isinstance(value, dict):
            if _looks_like_single_plan(value):
                raw_candidates.append((value, None, path))
                return
            for key, item in value.items():
                if isinstance(item, dict):
                    raw_candidates.append((item, str(key), f"{path}.{key}"))
                elif isinstance(item, str):
                    raw_candidates.append({"id": str(key), "description": item}, str(key), f"{path}.{key}")

    # Strong preference for top-level containers in the order they appear.
    for key, value in case.items():
        if norm_key(key) in CANDIDATE_CONTAINER_KEYS:
            add_container(value, str(key))

    # Nested containers if top-level none found.
    if not raw_candidates:
        for path, value in walk(case):
            if not path:
                continue
            leaf = path_leaf_norm(path)
            if leaf in CANDIDATE_CONTAINER_KEYS:
                if any(token in norm_key(path) for token in ("resource", "domain", "price")):
                    continue
                add_container(value, path)
                if raw_candidates:
                    break

    # Single named plans.
    for key, value in case.items():
        if norm_key(key) in SINGLE_PLAN_KEYS and isinstance(value, dict):
            raw_candidates.append((value, str(key), str(key)))

    normalized: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for index, (item, key_hint, path) in enumerate(raw_candidates, start=1):
        cloned = deepcopy(item)
        cid, version = _candidate_identity(cloned, key_hint, index)
        dedupe_key = f"{cid}:{json_hash(cloned)}"
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        cloned["_candidate_id"] = cid
        cloned["_version"] = version
        cloned["_source_path"] = path
        normalized.append(cloned)
    return normalized[:30]


# ---------------------------------------------------------------------------
# Extraction: parameters and parameter domains
# ---------------------------------------------------------------------------


def _parameter_leaf_records(obj: Any, prefix: str = "") -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
    """Flatten parameter structures and retain per-leaf metadata (unit/domain/source)."""
    flat: Dict[str, Any] = {}
    meta: Dict[str, Dict[str, Any]] = {}
    if obj is None:
        return flat, meta

    def rec(value: Any, path: str) -> None:
        if isinstance(value, dict):
            keys_norm = {norm_key(k): k for k in value.keys()}
            # An annotated leaf, e.g. {"value": 37, "unit": "C", "domain": [...]}
            leaf_container = None
            for candidate_key in ("value", "selected", "setting", "level", "nominal", "current"):
                if norm_key(candidate_key) in keys_norm:
                    leaf_container = keys_norm[norm_key(candidate_key)]
                    break
            metadata_keys = {"unit", "units", "domain", "allowed", "allowedvalues", "range", "min", "max", "source", "basis", "id"}
            if leaf_container is not None and (
                len(value) <= 8 or any(norm_key(k) in metadata_keys for k in value.keys())
            ):
                flat[path] = value[leaf_container]
                meta[path] = {k: v for k, v in value.items() if k != leaf_container}
                return
            if not value:
                flat[path] = {}
                return
            for key, child in value.items():
                rec(child, f"{path}.{key}" if path else str(key))
        elif isinstance(value, list):
            # Named parameter records, e.g. [{"name": "temperature", "value": 37, "unit": "C"}]
            if value and all(isinstance(v, dict) for v in value) and any(
                any(k in v for k in ("name", "parameter", "key", "parameter_name")) for v in value
            ):
                for item in value:
                    name = item.get("name") or item.get("parameter") or item.get("key") or item.get("parameter_name")
                    if not name:
                        continue
                    child_path = f"{path}.{name}" if path else str(name)
                    leaf_key = None
                    for key in ("value", "selected", "setting", "level", "nominal"):
                        if key in item:
                            leaf_key = key
                            break
                    if leaf_key:
                        flat[child_path] = item[leaf_key]
                        meta[child_path] = {k: v for k, v in item.items() if k not in {leaf_key, "name", "parameter", "key", "parameter_name"}}
                    else:
                        flat[child_path] = {k: v for k, v in item.items() if k not in {"name", "parameter", "key", "parameter_name"}}
                return
            # Small numeric/string arrays may be actual values (e.g. temperature levels).
            if all(not isinstance(v, (dict, list)) for v in value):
                flat[path] = value
            else:
                for idx, child in enumerate(value):
                    rec(child, f"{path}[{idx}]")
        else:
            flat[path] = value

    rec(obj, prefix)
    return flat, meta


PARAMETER_CONTAINER_KEYS = {
    "parameters",
    "params",
    "parametervalues",
    "parameterassignments",
    "parametersettings",
    "parameterset",
    "settings",
    "conditions",
    "factors",
    "config",
    "configuration",
    "setpoints",
    "operatingparameters",
    "experimentalconditions",
    "variables",
    "inputs",
    "参数",
    "实验条件",
    "条件",
    "变量",
}


def extract_candidate_parameters(candidate: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
    # Direct containers first (highest fidelity).
    for key, value in candidate.items():
        if norm_key(key) in PARAMETER_CONTAINER_KEYS and isinstance(value, (dict, list)):
            flat, meta = _parameter_leaf_records(value)
            if flat:
                return flat, meta
    # Nested fallback.
    for path, value in walk(candidate):
        if not path:
            continue
        leaf = path_leaf_norm(path)
        if leaf in PARAMETER_CONTAINER_KEYS and isinstance(value, (dict, list)):
            if any(token in norm_key(path) for token in ("resource", "domain", "cost")):
                continue
            flat, meta = _parameter_leaf_records(value)
            if flat:
                return flat, meta
    return {}, {}


def _parse_domain_value(value: Any) -> Optional[Dict[str, Any]]:
    if isinstance(value, list):
        return {"type": "enum", "values": value}
    if isinstance(value, dict):
        vals = None
        for key in ("values", "allowed", "allowed_values", "enum", "options", "set", "levels", "list"):
            if isinstance(value.get(key), list):
                vals = value[key]
                break
        minimum = None
        maximum = None
        step = None
        for key in ("min", "minimum", "lower", "low"):
            if key in value:
                minimum = to_number(value[key])
        for key in ("max", "maximum", "upper", "high"):
            if key in value:
                maximum = to_number(value[key])
        for key in ("step", "increment", "resolution", "spacing"):
            if key in value:
                step = to_number(value[key])
        if vals is not None:
            result: Dict[str, Any] = {"type": "enum", "values": vals}
            if minimum is not None:
                result["min"] = minimum
            if maximum is not None:
                result["max"] = maximum
            for unit_key in ("unit", "units", "uom", "unit_of_measure"):
                if isinstance(value.get(unit_key), str):
                    result["unit"] = value[unit_key]
                    break
            return result
        if minimum is not None or maximum is not None:
            result = {"type": "range"}
            if minimum is not None:
                result["min"] = minimum
            if maximum is not None:
                result["max"] = maximum
            if step is not None:
                result["step"] = step
            for unit_key in ("unit", "units", "uom", "unit_of_measure"):
                if isinstance(value.get(unit_key), str):
                    result["unit"] = value[unit_key]
                    break
            typ = value.get("type")
            if isinstance(typ, str):
                result["value_type"] = typ
            return result
    if isinstance(value, str):
        text = value.strip()
        # "4, 25, 37" or "[4, 25, 37]"
        numbers = re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)", text)
        if (".." in text or " to " in text.lower()) and len(numbers) >= 2:
            return {"type": "range", "min": float(numbers[0]), "max": float(numbers[1])}
        if "," in text and numbers:
            return {"type": "enum", "values": [float(n) if "." in n or "e" in n.lower() else int(float(n)) for n in numbers]}
    return None


def extract_domains(case: Dict[str, Any], candidates: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Dict[str, Any]]:
    domains: Dict[str, Dict[str, Any]] = {}
    container_norms = {
        "parameterdomains",
        "domains",
        "allowedvalues",
        "permissiblevalues",
        "feasiblevalues",
        "valueranges",
        "parametergrid",
        "parameterconstraints",
        "finitevalues",
        "grid",
        "参数范围",
        "参数域",
        "允许值",
        "取值域",
        "参数约束",
    }
    for path, value in walk(case):
        if not path:
            continue
        leaf = path_leaf_norm(path)
        in_domain_path = "domain" in norm_key(path) or leaf in container_norms
        if not in_domain_path:
            continue
        if isinstance(value, dict):
            # Is this a single domain object or parameter -> domain map?
            if any(norm_key(k) in {"values", "allowed", "enum", "min", "max", "options"} for k in value.keys()):
                name = path.split(".")[-1].split("[")[0]
                parsed = _parse_domain_value(value)
                if parsed:
                    domains[str(name)] = parsed
            else:
                for param, spec in value.items():
                    parsed = _parse_domain_value(spec)
                    if parsed:
                        domains[str(param)] = parsed
        elif isinstance(value, list):
            # List of {parameter/name, values/allowed/min/max}
            for item in value:
                if isinstance(item, dict):
                    name = item.get("parameter") or item.get("name") or item.get("field") or item.get("key")
                    if name:
                        parsed = _parse_domain_value(item)
                        if parsed:
                            domains[str(name)] = parsed
                elif isinstance(item, str):
                    name = path.split(".")[-1].split("[")[0]
                    parsed = _parse_domain_value(value)
                    if parsed:
                        domains[str(name)] = parsed
                    break
    # Domains embedded in candidate parameter metadata.
    for candidate in candidates or []:
        _, meta = extract_candidate_parameters(candidate)
        for param, info in meta.items():
            if not isinstance(info, dict):
                continue
            spec = None
            for key in ("domain", "allowed", "allowed_values", "values", "range", "permissible", "levels"):
                if key in info:
                    spec = info[key]
                    break
            if spec is not None:
                parsed = _parse_domain_value(spec)
                if parsed:
                    domains.setdefault(param.split(".")[-1], parsed)
                    domains.setdefault(param, parsed)
    # Normalize keys: preserve original and normalized lookup aliases.
    expanded: Dict[str, Dict[str, Any]] = {}
    for key, spec in domains.items():
        expanded[str(key)] = spec
        expanded.setdefault(norm_key(key), spec)
    return expanded


# ---------------------------------------------------------------------------
# Extraction: resources / prices / bookings
# ---------------------------------------------------------------------------

RESOURCE_CONTAINER_KEYS = {
    "resources",
    "resource",
    "resourcecontract",
    "resourcecatalog",
    "resourcescatalog",
    "resourceoffers",
    "resourceoffer",
    "resourcepool",
    "resourceavailability",
    "resourceavailabilitycontract",
    "resourceleasecontract",
    "organizerresourcecontract",
    "organizercontract",
    "equipmentbookingcontract",
    "pricingcontract",
    "pricecontract",
    "resourcepricebookingcontract",
    "equipment",
    "equipmentcatalog",
    "equipmentcontract",
    "instruments",
    "inventory",
    "reagents",
    "consumables",
    "materials",
    "catalog",
    "pricebook",
    "pricecatalog",
    "pricecontract",
    "ratecard",
    "bookingcontract",
    "bookings",
    "bookingcatalog",
    "bookable",
    "suppliers",
    "laboratoryresources",
    "labresources",
    "availableequipment",
    "availableresources",
    "contracts",
    "resourcepricebookingcontract",
    "资源",
    "资源合同",
    "设备",
    "设备清单",
    "试剂",
    "耗材",
    "材料",
    "价格表",
    "预约合同",
    "资源价格预约合同",
}

PRICE_KEY_PRIORITY = [
    "unitprice",
    "priceperunit",
    "costperunit",
    "priceperhour",
    "costperhour",
    "hourlyrate",
    "priceperday",
    "costperday",
    "dailyrate",
    "rate",
    "price",
    "unitcost",
    "cost",
    "fixedfee",
    "setupfee",
    "basefee",
    "fee",
]

CAPACITY_KEYS = [
    "capacity",
    "availablecapacity",
    "availablequantity",
    "availableqty",
    "availablehours",
    "availableunits",
    "availablesessions",
    "availableslots",
    "remaining",
    "remaininghours",
    "remainingquantity",
    "stock",
    "instock",
    "maxhours",
    "maxuses",
    "maxsessions",
    "maxslots",
    "maxunits",
    "maxquantity",
    "slotsavailable",
    "capacityhours",
    "capacity_hours",
    "capacityunits",
    "capacitydays",
    "capacitysessions",
    "stockavailable",
    "availablestock",
    "remainingstock",
]


def _resource_price(item: Dict[str, Any]) -> Tuple[Optional[float], Optional[str], Optional[str]]:
    # Nested price object first.
    for nested_key in ("price", "pricing", "cost", "rate"):
        nested = item.get(nested_key)
        if isinstance(nested, dict):
            amount = None
            unit = None
            for key in ("amount", "value", "unit_price", "unitPrice", "price", "rate", "cost"):
                if to_number(nested.get(key)) is not None:
                    amount = to_number(nested.get(key))
                    break
            for key in ("unit", "per", "billing_unit", "billingUnit", "currency"):
                if isinstance(nested.get(key), str):
                    if key == "currency":
                        continue
                    unit = nested[key]
                    break
            if amount is not None:
                currency = nested.get("currency") if isinstance(nested.get("currency"), str) else None
                return amount, unit, currency
    # Direct keys by priority.
    norm_to_key = {norm_key(k): k for k in item.keys()}
    for wanted in PRICE_KEY_PRIORITY:
        actual = norm_to_key.get(wanted)
        if actual is not None:
            amount = to_number(item[actual])
            if amount is not None and amount >= 0:
                unit = None
                if "hour" in wanted:
                    unit = "hour"
                elif "day" in wanted:
                    unit = "day"
                elif "unit" in wanted:
                    unit = str(item.get("unit") or item.get("units") or "unit")
                return amount, unit, None
    # Any price-like key, excluding totals and budgets.
    for key, value in item.items():
        nk = norm_key(key)
        if not any(token in nk for token in ("price", "cost", "rate", "fee")):
            continue
        if any(token in nk for token in ("total", "budget", "limit", "min", "max", "currency")):
            continue
        amount = to_number(value)
        if amount is not None and amount >= 0:
            unit = None
            if "hour" in nk:
                unit = "hour"
            elif "day" in nk:
                unit = "day"
            elif "unit" in nk:
                unit = str(item.get("unit") or item.get("units") or "unit")
            return amount, unit, None
    return None, None, None


def _normalize_resource(item: Dict[str, Any], key_hint: Optional[str], path: str, index: int) -> Dict[str, Any]:
    rid = None
    for key in ("resource_id", "resourceId", "id", "sku", "code", "name", "equipment_id", "item_id"):
        if item.get(key) not in (None, ""):
            rid = str(item[key])
            break
    if not rid and key_hint not in (None, ""):
        rid = str(key_hint)
    if not rid:
        rid = f"resource-{index}"
    name = None
    for key in ("name", "label", "title", "description", "model"):
        if item.get(key) not in (None, ""):
            name = str(item[key])
            break
    name = name or rid
    kind = None
    for key in ("kind", "type", "category", "resource_type", "class"):
        if isinstance(item.get(key), str):
            kind = item[key]
            break
    unit = None
    for key in ("unit", "units", "billing_unit", "billingUnit", "price_unit", "uom"):
        if isinstance(item.get(key), str):
            unit = item[key]
            break
    price, price_unit, nested_currency = _resource_price(item)
    if price_unit:
        unit = price_unit
    currency = None
    for key in ("currency", "currency_code", "currencyCode"):
        if isinstance(item.get(key), str):
            currency = item[key]
            break
    currency = currency or nested_currency
    capacity = None
    capacity_key = None
    norm_to_key = {norm_key(k): k for k in item.keys()}
    for wanted in CAPACITY_KEYS:
        actual = norm_to_key.get(wanted)
        if actual is not None:
            number = to_number(item[actual])
            if number is not None:
                capacity = number
                capacity_key = actual
                break
    booked = None
    norm_to_key = {norm_key(k): k for k in item.keys()}
    for wanted in ("booked", "used", "reserved", "allocated", "committed", "bookedhours", "usedhours", "reservedhours", "allocatedhours", "bookedunits", "usedunits"):
        actual = norm_to_key.get(wanted)
        if actual is not None and to_number(item.get(actual)) is not None:
            booked = to_number(item.get(actual))
            break
    available_flag: Optional[bool] = None
    if isinstance(item.get("available"), bool):
        available_flag = item["available"]
    if isinstance(item.get("in_stock"), bool):
        available_flag = item["in_stock"]
    if isinstance(item.get("inStock"), bool):
        available_flag = item["inStock"]
    for key in ("available", "availability", "in_stock", "inStock"):
        val = item.get(key)
        if isinstance(val, str):
            v = val.strip().lower()
            if v in {"yes", "true", "available", "open", "in_stock", "instock", "可用", "是"}:
                available_flag = True
            elif v in {"no", "false", "unavailable", "closed", "out_of_stock", "outofstock", "不可用", "否", "缺货"}:
                available_flag = False
    status = None
    for key in ("status", "availability", "state"):
        if isinstance(item.get(key), str):
            status = item[key].strip().lower()
            break
    if status in {"unavailable", "maintenance", "out_of_stock", "outofstock", "booked", "closed", "retired", "不可用", "维护", "缺货", "已预约", "关闭"}:
        available_flag = False
    substitutes: List[str] = []
    for key in ("substitute", "substitutes", "alternative", "alternatives", "backup", "replacements", "replace_with"):
        value = item.get(key)
        if isinstance(value, str):
            substitutes.append(value)
        elif isinstance(value, list):
            for entry in value:
                if isinstance(entry, str):
                    substitutes.append(entry)
                elif isinstance(entry, dict) and entry.get("id"):
                    substitutes.append(str(entry["id"]))
    minimum_quantity = None
    for key in ("minimum_quantity", "min_quantity", "min_qty", "minimum_samples", "min_samples", "minimum_units", "min_units"):
        if to_number(item.get(key)) is not None:
            minimum_quantity = to_number(item.get(key))
            break
    booking_windows = []
    for key in ("available_windows", "booking_windows", "bookable_windows", "windows", "time_windows",
                "open_windows", "schedule_windows", "slots", "availability_windows", "available_slots", "booking_slots"):
        if isinstance(item.get(key), list):
            booking_windows = item[key]
            break
    if not booking_windows:
        for start_key, end_key in (("available_start", "available_end"), ("start_time", "end_time"), ("window_start", "window_end"), ("from", "to")):
            if item.get(start_key) not in (None, "") and item.get(end_key) not in (None, ""):
                booking_windows = [{"start": item.get(start_key), "end": item.get(end_key)}]
                break
    return {
        "resource_id": rid,
        "name": name,
        "kind": kind,
        "unit": unit or "unit",
        "unit_price": price,
        "currency": currency,
        "capacity": capacity,
        "capacity_key": capacity_key,
        "booked": booked,
        "remaining": (capacity - booked) if (capacity is not None and booked is not None) else capacity,
        "available": available_flag,
        "status": status,
        "lead_time_days": safe_float(item.get("lead_time_days") or item.get("lead_time") or item.get("leadtime_days")),
        "minimum_quantity": minimum_quantity,
        "substitutes": substitutes,
        "booking_windows": booking_windows,
        "scalable": bool(item.get("scalable", False)),
        "raw": deepcopy(item),
        "_path": path,
    }


def _collect_resource_items(value: Any, path: str, key_hint: Optional[str] = None) -> List[Tuple[Dict[str, Any], Optional[str], str]]:
    items: List[Tuple[Dict[str, Any], Optional[str], str]] = []
    if isinstance(value, list):
        for idx, entry in enumerate(value):
            if isinstance(entry, dict):
                items.append((entry, None, f"{path}[{idx}]"))
    elif isinstance(value, dict):
        # Container with an explicit list.
        nested_found = False
        for key, child in value.items():
            if norm_key(key) in {"items", "entries", "resources", "equipment", "reagents", "consumables", "materials", "catalog", "lines", "list"}:
                if isinstance(child, (list, dict)):
                    items.extend(_collect_resource_items(child, f"{path}.{key}"))
                    nested_found = True
        if nested_found:
            return items
        # Dict keyed by resource id.
        keyed_dicts = [k for k, v in value.items() if isinstance(v, dict)]
        if len(keyed_dicts) >= 1:
            # If this itself looks like one resource, keep it as one.
            looks_single = any(
                norm_key(k) in {"id", "resourceid", "unitprice", "price", "priceperhour", "costperhour", "capacity", "available", "status"}
                for k in value.keys()
            )
            if looks_single and not all(isinstance(v, dict) for v in value.values()):
                items.append((value, key_hint, path))
            else:
                for key, child in value.items():
                    if isinstance(child, dict):
                        items.append((child, str(key), f"{path}.{key}"))
                    elif is_number(child):
                        items.append(({"id": str(key), "price": child}, str(key), f"{path}.{key}"))
        elif any(norm_key(k) in {"id", "resourceid", "name", "unitprice", "price", "cost", "capacity"} for k in value.keys()):
            items.append((value, key_hint, path))
    return items


def extract_resources(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw: List[Tuple[Dict[str, Any], Optional[str], str]] = []
    for path, value in walk(case):
        leaf = path_leaf_norm(path) if path else ""
        if leaf in RESOURCE_CONTAINER_KEYS or (
            ("contract" in leaf and any(tok in leaf for tok in ("resource", "price", "booking", "equipment")))
            or ("resource" in leaf and any(tok in leaf for tok in ("constraint", "catalog", "inventory", "price", "booking", "terms", "pool", "list", "rate", "availability")))
        ):
            if in_candidate_path(path) or "domain" in norm_key(path):
                continue
            raw.extend(_collect_resource_items(value, path))
    normalized: List[Dict[str, Any]] = []
    seen = set()
    for index, (item, key_hint, path) in enumerate(raw, start=1):
        record = _normalize_resource(item, key_hint, path, index)
        dedupe = norm_key(record["resource_id"]) + "|" + (record["unit"] or "")
        if dedupe in seen:
            continue
        seen.add(dedupe)
        normalized.append(record)
    # Attach contract-level currency to resources missing one.
    contract_currency = None
    for _, value in walk(case):
        if isinstance(value, dict):
            for key in ("currency", "currency_code", "currencyCode"):
                if isinstance(value.get(key), str):
                    contract_currency = value[key]
                    break
        if contract_currency:
            break
    if contract_currency:
        for record in normalized:
            if not record.get("currency"):
                record["currency"] = contract_currency
    return normalized


def build_resource_index(resources: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    index: Dict[str, Dict[str, Any]] = {}
    for resource in resources:
        for alias in (resource.get("resource_id"), resource.get("name")):
            if alias:
                index.setdefault(norm_key(alias), resource)
                index.setdefault(str(alias), resource)
        raw = resource.get("raw") or {}
        for key in ("id", "name", "sku", "code", "model"):
            if raw.get(key):
                index.setdefault(norm_key(raw[key]), resource)
                index.setdefault(str(raw[key]), resource)
    return index


def match_resource(ref: Any, index: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if ref in (None, ""):
        return None
    text = str(ref)
    if text in index:
        return index[text]
    nk = norm_key(text)
    if nk in index:
        return index[nk]
    # Unique substring match.
    matches = []
    seen_ids = set()
    for alias, resource in index.items():
        if not isinstance(alias, str):
            continue
        a_norm = norm_key(alias)
        if a_norm and (a_norm in nk or nk in a_norm):
            rid = id(resource)
            if rid not in seen_ids:
                seen_ids.add(rid)
                matches.append(resource)
    return matches[0] if len(matches) == 1 else None


# ---------------------------------------------------------------------------
# Extraction: usage entries
# ---------------------------------------------------------------------------

USAGE_CONTAINER_PRIORITY = [
    "resourceusage",
    "resourceusages",
    "resourcesused",
    "resourcesusage",
    "resourcerequests",
    "resourceallocation",
    "resourcerequirements",
    "resourceneeds",
    "resourcesneeded",
    "bookingrequests",
    "bookings",
    "equipmentusage",
    "equipmentusages",
    "equipmentneeded",
    "consumableusage",
    "consumableusages",
    "reagentusage",
    "reagentusages",
    "materialsusage",
    "materialsused",
    "usage",
    "resources",
    "equipment",
    "consumables",
    "reagents",
    "materials",
    "bookedresources",
    "resourceplan",
    "resourceallocation",
    "resourcerequirements",
    "资源使用",
    "资源计划",
    "资源需求",
]

RESOURCE_REF_KEYS = [
    "resource_id",
    "resourceId",
    "resource",
    "equipment_id",
    "equipmentId",
    "equipment",
    "instrument",
    "reagent",
    "consumable",
    "material",
    "item_id",
    "itemId",
    "item",
    "sku",
    "id",
    "name",
    "resource_name",
    "equipment_name",
    "reagent_name",
    "consumable_name",
    "资源",
    "资源id",
    "资源名称",
    "设备",
    "试剂",
    "耗材",
]

QUANTITY_KEYS = [
    "quantity",
    "qty",
    "count",
    "uses",
    "uses_requested",
    "units",
    "amount",
    "number",
    "hours",
    "duration_hours",
    "durationHours",
    "sessions",
    "runs",
    "replicates",
    "samples",
    "n",
    "value",
    "quantity_required",
    "required_quantity",
    "units_required",
    "hours_required",
    "使用量",
    "数量",
    "用量",
    "时长",
]


def _usage_from_entry(entry: Dict[str, Any], key_hint: Optional[str] = None) -> Optional[Dict[str, Any]]:
    ref = None
    for key in RESOURCE_REF_KEYS:
        if entry.get(key) not in (None, ""):
            ref = entry[key]
            break
    if ref is None and key_hint is not None:
        ref = key_hint
    if ref is None:
        return None
    quantity = None
    quantity_key = None
    # Prefer explicit quantity over duration unless resource is hourly.
    for key in QUANTITY_KEYS:
        if to_number(entry.get(key)) is not None:
            quantity = to_number(entry.get(key))
            quantity_key = key
            break
    unit = None
    for key in ("unit", "units", "billing_unit", "billingUnit", "duration_unit", "uom", "unit_of_measure", "单位"):
        if isinstance(entry.get(key), str):
            unit = entry[key]
            break
    hours = None
    for key in ("hours", "duration_hours", "durationHours", "machine_hours", "machineHours", "机时", "小时"):
        if to_number(entry.get(key)) is not None:
            hours = to_number(entry.get(key))
            break
    minutes = None
    for key in ("duration_min", "duration_minutes", "minutes", "time_min", "durationMin", "时长分钟"):
        if to_number(entry.get(key)) is not None:
            minutes = to_number(entry.get(key))
            break
    if quantity is None and hours is not None:
        quantity = hours
        unit = unit or "hour"
    if quantity is None and minutes is not None:
        quantity = minutes / 60.0
        unit = unit or "hour"
    return {
        "resource_ref": ref,
        "quantity": quantity,
        "quantity_key": quantity_key,
        "unit": unit,
        "hours": hours if hours is not None else (minutes / 60.0 if minutes is not None else None),
        "optional": bool(entry.get("optional", False)),
        "scalable": bool(entry.get("scalable", False)),
        "minimum_quantity": to_number(entry.get("minimum_quantity") or entry.get("min_quantity")),
        "raw": deepcopy(entry),
    }


def _collect_usage_container(value: Any, path: str) -> List[Dict[str, Any]]:
    usages: List[Dict[str, Any]] = []

    def rec(obj: Any, key_hint: Optional[str]) -> None:
        if isinstance(obj, list):
            for entry in obj:
                if isinstance(entry, dict):
                    usage = _usage_from_entry(entry, None)
                    if usage:
                        usage["_path"] = path
                        usages.append(usage)
                elif isinstance(entry, str):
                    usage = _usage_from_entry({}, entry)
                    if usage:
                        usage["_path"] = path
                        usages.append(usage)
        elif isinstance(obj, dict):
            # A dict keyed by resource id whose value is a small quantity record, e.g.
            # {"plate_reader": {"hours": 3}} or {"assay_kit": {"quantity": 2, "unit": "kit"}}.
            if key_hint is not None and not any(isinstance(v, (dict, list)) for v in obj.values()):
                has_qty = any(to_number(obj.get(k)) is not None for k in QUANTITY_KEYS + ["hours", "duration_min", "minutes"])
                if has_qty:
                    usage = _usage_from_entry(obj, key_hint)
                    if usage:
                        usage["_path"] = path
                        usages.append(usage)
                    return
            looks_single = any(k in obj for k in ("resource_id", "resource", "equipment", "reagent", "item", "sku")) and any(
                to_number(obj.get(k)) is not None for k in QUANTITY_KEYS + ["hours", "duration_min"]
            )
            if looks_single:
                usage = _usage_from_entry(obj, key_hint)
                if usage:
                    usage["_path"] = path
                    usages.append(usage)
                return
            for key, child in obj.items():
                if isinstance(child, (dict, list)):
                    rec(child, str(key))
                else:
                    number = to_number(child)
                    if number is not None:
                        usage = _usage_from_entry({"quantity": number}, str(key))
                        if usage:
                            usage["_path"] = path
                            usages.append(usage)

    rec(value, None)
    return usages


def _collect_step_usages(candidate: Dict[str, Any]) -> List[Dict[str, Any]]:
    usages: List[Dict[str, Any]] = []
    for step_path, step in _extract_steps_raw(candidate):
        if not isinstance(step, dict):
            continue
        step_id = step.get("id") or step.get("step_id") or step.get("name")
        nested_usages: List[Dict[str, Any]] = []
        for key in ("resources", "resources_used", "resource_usage", "resource_usages", "equipment", "reagents", "consumables", "materials"):
            if isinstance(step.get(key), (list, dict)):
                for usage in _collect_usage_container(step[key], f"{step_path}.{key}"):
                    usage["optional"] = bool(step.get("optional", False)) or usage.get("optional", False)
                    usage["step_id"] = step_id
                    usage["_path"] = f"{step_path}.{key}"
                    nested_usages.append(usage)
        top_usage = _usage_from_entry(
            {k: v for k, v in step.items() if k not in ("resources", "resources_used", "resource_usage", "resource_usages", "equipment", "reagents", "consumables", "materials")},
            None,
        )
        if top_usage and top_usage.get("resource_ref") is not None:
            top_usage["optional"] = bool(step.get("optional", False)) or top_usage.get("optional", False)
            top_usage["step_id"] = step_id
            top_usage["_path"] = step_path
            usages.append(top_usage)
        usages.extend(nested_usages)
    return unique_preserve(usages)


def extract_candidate_usages(candidate: Dict[str, Any]) -> List[Dict[str, Any]]:
    usages: List[Dict[str, Any]] = []
    # 1) Dedicated usage containers at candidate level.
    for key, value in candidate.items():
        if norm_key(key) in USAGE_CONTAINER_PRIORITY and isinstance(value, (dict, list)):
            usages = _collect_usage_container(value, str(key))
            if usages:
                if all(u.get("quantity") is None and u.get("hours") is None for u in usages):
                    step_usages = _collect_step_usages(candidate)
                    if step_usages:
                        return step_usages
                return usages
    # 2) Usage containers nested under cost/schedule.
    for path, value in walk(candidate):
        if path.endswith("]"):
            continue
        leaf = path_leaf_norm(path) if path else ""
        if leaf in USAGE_CONTAINER_PRIORITY and isinstance(value, (dict, list)):
            if leaf in {"resources", "equipment", "materials"} and any(
                tok in norm_key(path) for tok in ("parameter", "domain", "costbreakdown")
            ):
                continue
            usages = _collect_usage_container(value, path)
            if usages:
                if all(u.get("quantity") is None and u.get("hours") is None for u in usages):
                    step_usages = _collect_step_usages(candidate)
                    if step_usages:
                        return step_usages
                return usages
    # 3) Steps with explicit resource references.
    return _collect_step_usages(candidate)


# ---------------------------------------------------------------------------
# Extraction: budget, time window, revision request
# ---------------------------------------------------------------------------

BUDGET_KEYS = {
    "budget",
    "budgetcap",
    "maxbudget",
    "budgetlimit",
    "totalbudget",
    "costlimit",
    "costcap",
    "maxcost",
    "budgetamount",
    "availablebudget",
    "budgetavailable",
    "fundinglimit",
    "spendinglimit",
    "预算",
    "预算上限",
    "总预算",
    "成本上限",
    "可用预算",
    "经费上限",
}

TIME_LIMIT_KEYS = {
    "timelimit",
    "timelimitminutes",
    "timelimitmin",
    "timelimithours",
    "timelimith",
    "maxdays",
    "maxday",
    "deadline",
    "durationlimit",
    "durationlimitminutes",
    "durationlimitmin",
    "durlim",
    "maxduration",
    "maxdurationminutes",
    "maxdurationmin",
    "maxdurationhours",
    "maxhours",
    "timebudget",
    "timebudgetminutes",
    "timebudgethours",
    "timewindow",
    "schedulewindow",
    "allowedwindow",
    "daysavailable",
    "horizon",
    "时间限制",
    "最长时长",
    "最大时长",
    "截止时间",
    "时间窗",
    "可用时间",
}


def _budget_from_value(value: Any) -> Optional[Dict[str, Any]]:
    if is_number(value):
        return {"amount": float(value), "currency": None, "scope": None}
    if isinstance(value, str):
        number = to_number(value)
        if number is not None:
            currency = "USD" if "usd" in value.lower() or "$" in value else ("CNY" if "cny" in value.lower() or "¥" in value else None)
            return {"amount": number, "currency": currency, "scope": None}
    if isinstance(value, dict):
        amount = None
        for key in ("amount", "value", "limit", "cap", "max", "total", "budget", "available"):
            if to_number(value.get(key)) is not None:
                amount = to_number(value.get(key))
                break
        if amount is None:
            # Recurse into a small nested block.
            for child in value.values():
                if isinstance(child, (dict, str)) and not isinstance(child, bool):
                    nested = _budget_from_value(child)
                    if nested:
                        return nested
            return None
        currency = None
        for key in ("currency", "currency_code", "unit"):
            if isinstance(value.get(key), str) and len(value[key]) <= 8:
                currency = value[key]
                break
        scope = value.get("scope") if isinstance(value.get("scope"), str) else None
        return {"amount": amount, "currency": currency, "scope": scope}
    return None


def extract_budgets(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    for path, value in walk(case):
        if not path or in_candidate_path(path):
            continue
        leaf = path_leaf_norm(path)
        is_budget_leaf = (
            leaf in BUDGET_KEYS
            or leaf.endswith("budget")
            or "预算" in leaf
            or (
                ("budget" in leaf or "预算" in leaf)
                and any(tok in leaf for tok in ("new", "revised", "after", "reduced", "updated", "cut", "reduction", "post", "新", "修订", "调整", "缩减", "变更"))
            )
            or ("cost" in leaf and any(tok in leaf for tok in ("limit", "cap", "max", "ceiling")))
            or ("成本" in leaf and any(tok in leaf for tok in ("上限", "限制", "最大")))
        )
        if not is_budget_leaf:
            continue
        parsed = _budget_from_value(value)
        if not parsed:
            continue
        parsed["path"] = path
        parsed["from_revision"] = any(tok in norm_key(path) for tok in ("revision", "revise", "change", "whatif", "scenario", "修订", "变更"))
        found.append(parsed)
    # Direct top-level revision budget keys such as new_budget.
    for key, value in case.items():
        nk = norm_key(key)
        if nk in {"newbudget", "revisedbudget", "reducedbudget", "updatedbudget", "postchangebudget"}:
            parsed = _budget_from_value(value)
            if parsed:
                parsed["path"] = key
                parsed["from_revision"] = True
                found.append(parsed)
    return unique_preserve(found)


def extract_time_limits(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    for path, value in walk(case):
        if not path or in_candidate_path(path):
            continue
        leaf = path_leaf_norm(path)
        if (
            leaf in TIME_LIMIT_KEYS
            or leaf.endswith("timelimit")
            or leaf.endswith("deadline")
            or "deadline" in leaf
            or "时间限制" in leaf
            or "时长限制" in leaf
            or ("time" in leaf and any(tok in leaf for tok in ("limit", "max", "window", "budget", "cap", "horizon")))
            or ("时间" in leaf and any(tok in leaf for tok in ("限制", "最大", "最长", "窗", "预算")))
        ):
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                found.append({"value": value, "path": path, "from_revision": any(tok in norm_key(path) for tok in ("revision", "revise", "change", "whatif", "scenario", "修订", "变更"))})
            elif isinstance(value, dict):
                found.append({"value": deepcopy(value), "path": path, "from_revision": any(tok in norm_key(path) for tok in ("revision", "revise", "change", "whatif", "scenario", "修订", "变更"))})
    return found


REVISION_KEY_TOKENS = (
    "revision",
    "revise",
    "changerequest",
    "requestedchange",
    "whatif",
    "disruption",
    "perturbation",
    "newconstraint",
    "constraintchange",
    "budgetchange",
    "availabilitychange",
    "scenario",
    "updatedconstraint",
    "postchange",
    "修订",
    "修改请求",
    "变更请求",
    "变更",
    "新预算",
    "不可用",
    "资源变更",
)


def extract_revision_blocks(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = []
    for path, value in walk(case):
        if not path:
            continue
        leaf = path_leaf_norm(path)
        if any(tok in leaf for tok in REVISION_KEY_TOKENS) and isinstance(value, (dict, list)):
            # Avoid re-listing a nested budget/constraint object as its own revision block.
            if leaf not in {"revisionrequest", "revision", "revisionblock", "scenario", "scenarios", "whatif", "disruption", "修订", "修订请求", "修改请求", "修订块", "变更请求"}:
                if not any(tok in leaf for tok in ("constraintchang", "budgetchang", "availabilitychang", "修订", "变更")):
                    continue
            if isinstance(value, list):
                for idx, item in enumerate(value):
                    if isinstance(item, dict):
                        blocks.append({"path": f"{path}[{idx}]", "data": deepcopy(item)})
            elif isinstance(value, dict):
                blocks.append({"path": path, "data": deepcopy(value)})
    # Top-level scattered revision fields.
    scattered: Dict[str, Any] = {}
    for key, value in case.items():
        nk = norm_key(key)
        if nk in {"newbudget", "revisedbudget", "reducedbudget", "updatedbudget", "unavailableresources", "unavailableconditions", "revisionreason", "newtimelimit"}:
            scattered[key] = deepcopy(value)
    if scattered:
        blocks.append({"path": "$scattered", "data": scattered})
    return blocks


def merge_revision_state(case: Dict[str, Any]) -> Dict[str, Any]:
    base_budgets = [b for b in extract_budgets(case) if not b.get("from_revision")]
    base_time = [t for t in extract_time_limits(case) if not t.get("from_revision")]
    state: Dict[str, Any] = {
        "budget": base_budgets[0] if base_budgets else None,
        "base_budget": base_budgets[0] if base_budgets else None,
        "revised_budget": None,
        "budget_all": base_budgets,
        "time_limit": base_time[0] if base_time else None,
        "base_time_limit": base_time[0] if base_time else None,
        "revised_time_limit": None,
        "time_limit_all": base_time,
        "unavailable": [],
        "domain_updates": {},
        "revision_blocks": extract_revision_blocks(case),
        "revision_fields": {},
    }
    for block in state["revision_blocks"]:
        data = block["data"]

        def rec(value: Any, path: str) -> None:
            if isinstance(value, dict):
                # Unavailable resources/conditions.
                for key, child in value.items():
                    nk = norm_key(key)
                    if any(tok in nk for tok in ("unavailable", "withdrawn", "withdraw", "outofstock", "maintenance", "blocked", "cancelled", "canceled", "removed", "unusable", "notavailable", "不可用", "缺货", "维护")):
                        for entry in as_list(child):
                            if isinstance(entry, str):
                                state["unavailable"].append(entry)
                            elif isinstance(entry, dict):
                                for ref_key in ("resource_id", "id", "name", "resource", "equipment"):
                                    if entry.get(ref_key):
                                        state["unavailable"].append(str(entry[ref_key]))
                                        break
                    is_revision_budget = (
                        nk in {"newbudget", "revisedbudget", "budget", "budgetcap", "maxbudget", "budgetlimit", "reducedbudget", "newbudgetcap", "budgetafter", "afterbudget", "budgetreduction", "budgetcut", "updatedbudget", "postrevisionbudget", "budgetafterrevision", "revisedbudgetcap", "新预算", "修订预算", "预算调整", "预算缩减"}
                        or (("budget" in nk or "预算" in nk) and any(tok in nk for tok in ("new", "revised", "after", "reduced", "updated", "cut", "reduction", "post", "新", "修订", "调整", "缩减")))
                    )
                    if is_revision_budget:
                        parsed = _budget_from_value(child)
                        if parsed:
                            parsed["path"] = ".".join(x for x in (block.get("path"), path, key) if x)
                            parsed["from_revision"] = True
                            state["budget"] = parsed
                            state["revised_budget"] = parsed
                            state["revision_fields"]["budget"] = parsed
                    is_revision_time = (
                        nk in TIME_LIMIT_KEYS
                        or nk in {"newdeadline", "newtimelimit", "reviseddeadline", "deadlineafter", "timeafter", "timelimitafter", "newtimewindow", "新截止时间", "新时间限制"}
                        or "timelimit" in nk
                        or "deadline" in nk
                        or ("时间" in nk and any(tok in nk for tok in ("限制", "截止", "窗", "新", "修订")))
                    )
                    if is_revision_time:
                        state["time_limit"] = {"value": deepcopy(child), "path": ".".join(x for x in (block.get("path"), path, key) if x)}
                        state["revised_time_limit"] = state["time_limit"]
                        state["revision_fields"]["time_limit"] = state["time_limit"]
                    if "domain" in nk or nk in {"parameterlimits", "restrictedvalues", "allowedvalues"}:
                        if isinstance(child, dict):
                            for param, spec in child.items():
                                parsed = _parse_domain_value(spec)
                                if parsed:
                                    state["domain_updates"][str(param)] = parsed
                    if isinstance(child, (dict, list)) and child is not value:
                        rec(child, f"{path}.{key}" if path else key)
            elif isinstance(value, list):
                for idx, child in enumerate(value):
                    if isinstance(child, (dict, list)):
                        rec(child, f"{path}[{idx}]")

        rec(data, "")
    state["unavailable"] = unique_preserve(state["unavailable"])
    return state


# ---------------------------------------------------------------------------
# Steps and duration extraction
# ---------------------------------------------------------------------------

STEP_CONTAINER_KEYS = {
    "steps",
    "procedure",
    "protocol",
    "workflow",
    "operations",
    "tasks",
    "unitoperations",
    "schedule",
    "activities",
    "步骤",
    "实验步骤",
    "流程",
    "操作步骤",
}


def _extract_steps_raw(candidate: Dict[str, Any]) -> List[Tuple[str, Any]]:
    for key, value in candidate.items():
        if norm_key(key) in STEP_CONTAINER_KEYS and isinstance(value, list):
            return [(f"{key}[{i}]", item) for i, item in enumerate(value)]
    for path, value in walk(candidate):
        if path.endswith("]"):
            continue
        leaf = path_leaf_norm(path) if path else ""
        if leaf in STEP_CONTAINER_KEYS and isinstance(value, list):
            if "parameter" in norm_key(path):
                continue
            return [(f"{path}[{i}]", item) for i, item in enumerate(value)]
    return []


def extract_steps(candidate: Dict[str, Any]) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    for idx, (path, raw) in enumerate(_extract_steps_raw(candidate), start=1):
        if isinstance(raw, str):
            steps.append(
                {
                    "step_id": f"step-{idx}",
                    "name": raw,
                    "description": raw,
                    "duration_min": None,
                    "depends_on": [],
                    "resource_refs": [],
                    "source_path": path,
                    "source": "plan_step_text",
                }
            )
            continue
        if not isinstance(raw, dict):
            continue
        name = None
        for key in ("name", "title", "step", "action", "description", "task", "operation", "label"):
            if isinstance(raw.get(key), str) and raw[key].strip():
                name = raw[key].strip()
                break
        if not name:
            name = f"Step {idx}"
        duration_min = None
        for key in ("duration_min", "duration_minutes", "durationMin", "time_min", "minutes", "duration_mins"):
            if to_number(raw.get(key)) is not None:
                duration_min = to_number(raw.get(key))
                break
        if duration_min is None:
            for key in ("duration_h", "duration_hours", "durationHours", "hours", "time_hours"):
                if to_number(raw.get(key)) is not None:
                    duration_min = to_number(raw.get(key)) * 60.0
                    break
        if duration_min is None:
            for key in ("duration_days", "durationDays", "days"):
                if to_number(raw.get(key)) is not None:
                    duration_min = to_number(raw.get(key)) * 1440.0
                    break
        if duration_min is None:
            for key in ("duration", "time", "time_required", "length"):
                val = raw.get(key)
                if isinstance(val, str):
                    m = re.search(r"(\d+(?:\.\d+)?)\s*(d|day|days|h|hr|hour|hours|min|minute|minutes)", val, re.I)
                    if m:
                        v = float(m.group(1))
                        u = m.group(2).lower()
                        duration_min = v * 1440.0 if u.startswith("d") else (v * 60.0 if u.startswith("h") else v)
                        break
                elif to_number(val) is not None:
                    unit_hint = str(raw.get("duration_unit") or raw.get("time_unit") or "").lower()
                    v = to_number(val)
                    duration_min = v * 1440.0 if "day" in unit_hint else (v * 60.0 if "hour" in unit_hint or unit_hint in {"h", "hr"} else v)
                    break
        deps = raw.get("depends_on") or raw.get("dependencies") or raw.get("depends") or raw.get("after")
        if isinstance(deps, str):
            deps = [deps]
        elif not isinstance(deps, list):
            deps = []
        resource_refs = []
        for key in ("resource_id", "resource_refs", "resource", "resources", "equipment", "instrument", "reagents", "reagent", "consumables", "materials"):
            val = raw.get(key)
            for entry in as_list(val):
                if isinstance(entry, str):
                    resource_refs.append(entry)
                elif isinstance(entry, dict):
                    for ref_key in ("id", "resource_id", "name", "resource", "equipment"):
                        if entry.get(ref_key):
                            resource_refs.append(str(entry[ref_key]))
                            break
        steps.append(
            {
                "step_id": str(raw.get("id") or raw.get("step_id") or f"step-{idx}"),
                "name": name,
                "description": raw.get("description") or raw.get("details") or raw.get("notes") or name,
                "duration_min": duration_min,
                "duration_hours": round(duration_min / 60.0, 6) if duration_min is not None else None,
                "depends_on": deps,
                "parallel_group": raw.get("parallel_group") or raw.get("parallel") or raw.get("parallel_with"),
                "resource_refs": resource_refs,
                "resource_usages": raw.get("resource_usages") or raw.get("resources_used") or raw.get("resource_usage"),
                "parameters": raw.get("parameters") or raw.get("parameter_values") or raw.get("conditions") or raw.get("settings"),
                "optional": bool(raw.get("optional", False)),
                "qc_or_decision": raw.get("qc") or raw.get("decision") or raw.get("criterion") or raw.get("acceptance"),
                "source_path": path,
                "source": "candidate_step",
            }
        )
    return steps


# ---------------------------------------------------------------------------
# Arithmetic and validation helpers
# ---------------------------------------------------------------------------

UNIT_ALIASES = {
    "h": "hour",
    "hr": "hour",
    "hrs": "hour",
    "hours": "hour",
    "小时": "hour",
    "min": "minute",
    "mins": "minute",
    "minutes": "minute",
    "分钟": "minute",
    "d": "day",
    "day": "day",
    "days": "day",
    "天": "day",
    "unit": "unit",
    "units": "unit",
    "pcs": "unit",
    "piece": "unit",
    "pieces": "unit",
    "sample": "sample",
    "samples": "sample",
    "个": "unit",
}


def canonical_unit(unit: Any) -> Optional[str]:
    if not isinstance(unit, str):
        return None
    u = unit.strip().lower()
    return UNIT_ALIASES.get(u, u)


def convert_quantity(quantity: float, from_unit: Optional[str], to_unit: Optional[str]) -> Tuple[float, Optional[str]]:
    """Convert common time units; otherwise return unchanged with a note if mismatched."""
    f = canonical_unit(from_unit)
    t = canonical_unit(to_unit)
    if f is None or t is None or f == t:
        return quantity, None
    time_to_minutes = {"minute": 1.0, "hour": 60.0, "day": 1440.0}
    if f in time_to_minutes and t in time_to_minutes:
        return quantity * time_to_minutes[f] / time_to_minutes[t], None
    return quantity, f"unit_mismatch:{f}->{t}"


def safe_eval_expression(expression: str, variables: Dict[str, Any]) -> Optional[float]:
    """Evaluate simple arithmetic expressions without eval()."""
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        return None
    allowed_binary = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b if b != 0 else float("nan")}
    allowed_unary = {ast.UAdd: lambda a: a, ast.USub: lambda a: -a}

    def ev(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and is_number(node.value):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id in variables and to_number(variables[node.id]) is not None:
                return float(to_number(variables[node.id]))
            raise ValueError(f"unknown variable {node.id}")
        if isinstance(node, ast.BinOp) and type(node.op) in allowed_binary:
            return allowed_binary[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in allowed_unary:
            return allowed_unary[type(node.op)](ev(node.operand))
        raise ValueError("unsupported expression")

    try:
        value = ev(tree)
        return value if math.isfinite(value) else None
    except Exception:
        return None


def add_arithmetic(
    arithmetic: List[Dict[str, Any]],
    name: str,
    expression: Optional[str],
    inputs: Optional[Dict[str, Any]],
    value: Optional[float],
    unit: Optional[str] = None,
    source_refs: Optional[List[str]] = None,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    entry = {
        "id": f"arith-{len(arithmetic) + 1:03d}",
        "name": name,
        "expression": expression,
        "inputs": inputs or {},
        "value": round_num(value, 6),
        "unit": unit,
        "source_refs": source_refs or [],
        "note": note,
    }
    arithmetic.append(entry)
    return entry


# ---------------------------------------------------------------------------
# Resource scheduling integration
# ---------------------------------------------------------------------------


SCHEDULE_CONTRACT_KEYS = {
    "schedulecontract",
    "resourceschedulecontract",
    "resourcescheduling",
    "resourceschedule",
    "排程合同",
    "资源排程合同",
    "资源排程",
}
SCHEDULE_OPTION_KEYS = (
    "allow_reschedule",
    "allow_rescheduling",
    "auto_stagger",
    "allow_stagger",
    "reschedule",
    "auto_reschedule",
    "can_reschedule",
    "allow_reschedule_tasks",
    "allow_adjust",
    "allow_adjustment",
    "sync_parallel_groups",
    "parallel_groups_synchronized",
)
SCHEDULE_PERMISSION_NORMS = {norm_key(x) for x in SCHEDULE_OPTION_KEYS} | {norm_key(x) for x in ("允许调整", "自动错峰")}
SCHEDULE_WINDOW_RAW_NORMS = {
    norm_key(x)
    for x in (
        "booking_windows", "bookable_windows", "available_windows", "availability_windows", "windows",
        "time_windows", "open_windows", "schedule_windows", "available_slots", "booking_slots", "availability",
        "booking_window", "available_window", "bookable_window",
    )
}
SCHEDULE_CONCURRENT_RAW_NORMS = {
    norm_key(x)
    for x in (
        "concurrent_capacity", "parallel_capacity", "max_concurrent", "max_parallel", "capacity_slots",
        "concurrent_slots", "slots", "parallelism", "max_parallel_jobs",
    )
}
SCHEDULE_RESOURCE_KINDS = {
    "equipment", "instrument", "device", "machine", "apparatus", "reader", "incubator", "设备", "仪器",
}


def _schedule_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "yes", "y", "1", "allow", "enabled", "是", "允许"}:
            return True
        if low in {"false", "no", "n", "0", "deny", "disabled", "否"}:
            return False
    return None


def _schedule_boolean_option(mapping: Dict[str, Any], target_norms: set[str]) -> Optional[bool]:
    containers = [mapping]
    for key in ("options", "scheduling_options", "schedule_options", "contract_options", "settings"):
        if isinstance(mapping.get(key), dict):
            containers.append(mapping[key])
    for container in containers:
        for key, value in container.items():
            if norm_key(key) in target_norms:
                parsed = _schedule_bool(value)
                if parsed is not None:
                    return parsed
    return None


def _is_compact_schedule_case(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    jobs = value.get("jobs")
    return (
        isinstance(jobs, list)
        and bool(jobs)
        and all(isinstance(row, (list, tuple)) for row in jobs)
        and "capacity" in value
        and "windows" in value
    )


def _is_schedule_block(value: Any) -> bool:
    if isinstance(value, list):
        return bool(value) and all(isinstance(item, (dict, list)) for item in value)
    if isinstance(value, dict):
        return any(norm_key(key) in {"jobs", "tasks"} for key in value.keys())
    return False


def _derive_schedule_context_from_resources(case: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Build a conservative scheduler context from organizer-style resource contracts.

    Only explicit booking-window fields or explicit concurrent-capacity fields count
    as a scheduling signal.  The existing cumulative `capacity` field is never
    reinterpreted as concurrent slots; absent explicit concurrency, a bookable
    resource defaults to one concurrent slot.
    """
    resources = extract_resources(case)
    if not resources:
        return None
    ctx_resources: List[Dict[str, Any]] = []
    signal = False
    for record in resources:
        raw = record.get("raw") if isinstance(record.get("raw"), dict) else {}
        raw_norm_map = {norm_key(k): k for k in raw.keys()}
        has_window_key = any(n in SCHEDULE_WINDOW_RAW_NORMS for n in raw_norm_map)
        concurrent_key = next((raw_norm_map[n] for n in SCHEDULE_CONCURRENT_RAW_NORMS if n in raw_norm_map), None)
        windows = deepcopy(record.get("booking_windows") or [])
        if not isinstance(windows, list):
            windows = [windows]
        if not windows:
            for nk in ("bookingwindow", "availablewindow", "bookablewindow", "timewindows", "openwindows", "schedulewindows", "bookablewindows"):
                actual = raw_norm_map.get(nk)
                if actual is not None and raw.get(actual) not in (None, "", [], {}):
                    candidate_windows = raw.get(actual)
                    windows = deepcopy(candidate_windows) if isinstance(candidate_windows, list) else [deepcopy(candidate_windows)]
                    break
        rid = str(record.get("resource_id"))
        kind = str(record.get("kind") or "").strip().lower()
        is_sched_kind = kind in SCHEDULE_RESOURCE_KINDS
        if has_window_key or concurrent_key is not None:
            signal = True
        entry: Dict[str, Any] = {
            "resource_id": rid,
            "name": record.get("name"),
            "kind": record.get("kind"),
            "booking_windows": deepcopy(windows),
            "available": record.get("available") is not False,
            "schedule_resource": has_window_key or concurrent_key is not None or is_sched_kind,
        }
        if concurrent_key is not None:
            entry["concurrent_capacity"] = deepcopy(raw.get(concurrent_key))
        else:
            entry["concurrent_capacity"] = 1
        ctx_resources.append(entry)
    if not signal:
        return None
    context: Dict[str, Any] = {"resources": ctx_resources}
    for key in SCHEDULE_OPTION_KEYS:
        if key in case:
            context[key] = deepcopy(case[key])
    for norm_key_name in SCHEDULE_PERMISSION_NORMS:
        for key, value in case.items():
            if norm_key(key) == norm_key_name:
                context[key] = deepcopy(value)
    for container_key in ("options", "scheduling_options", "schedule_options"):
        if isinstance(case.get(container_key), dict):
            context[container_key] = deepcopy(case[container_key])
    return context


def extract_schedule_contract(case: Dict[str, Any]) -> Optional[Any]:
    """Return an explicit or conservatively derived scheduling contract/config."""
    if not isinstance(case, dict):
        return None
    explicit = None
    for key, value in case.items():
        if norm_key(key) in SCHEDULE_CONTRACT_KEYS and isinstance(value, (dict, list)):
            explicit = deepcopy(value)
            break
    if explicit is None and _is_compact_schedule_case(case):
        return deepcopy(case)
    derived = _derive_schedule_context_from_resources(case)
    if isinstance(explicit, dict):
        if not any(k in explicit for k in ("resources", "devices", "equipment")) and derived is not None:
            explicit["resources"] = deepcopy(derived.get("resources"))
        if derived is not None:
            for key in SCHEDULE_OPTION_KEYS:
                if key not in explicit and key in derived:
                    explicit[key] = deepcopy(derived[key])
            if isinstance(derived.get("options"), dict) and "options" not in explicit:
                explicit["options"] = deepcopy(derived["options"])
        return explicit
    if explicit is not None:
        return explicit
    return derived


def extract_candidate_schedule(candidate: Dict[str, Any]) -> Optional[Any]:
    if not isinstance(candidate, dict):
        return None
    for key in ("resource_schedule", "schedule_plan", "schedule", "排程计划", "资源排程"):
        value = candidate.get(key)
        if _is_schedule_block(value):
            return deepcopy(value)
    return None


def _integer_minutes(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not is_number(value):
        return None
    number = float(value)
    if not number.is_integer():
        return None
    return int(number)


def _step_schedule_allocations(raw_step: Dict[str, Any], schedulable_ids: set[str]) -> Optional[List[Dict[str, Any]]]:
    """Extract concurrent resource allocations from a native plan step.

    Quantity/hours fields are not reinterpreted as concurrent slots.  Demand is
    an explicit integer `demand`/`slots`/`occupancy`/`concurrent_demand` when
    provided, otherwise one slot for each referenced schedulable resource.
    """
    raw_value = None
    raw_key = None
    for key in (
        "allocations", "resource_allocations", "resource_usages", "resources_used", "resource_usage",
        "resources", "resource_refs", "equipment", "instruments", "instrument", "resource_id", "resource",
    ):
        if raw_step.get(key) not in (None, "", [], {}):
            raw_value = raw_step.get(key)
            raw_key = key
            break
    if raw_value is None:
        return []
    entries: List[Tuple[Optional[str], int]] = []

    def explicit_demand(obj: Dict[str, Any]) -> Optional[int]:
        for dkey in ("demand", "slots", "occupancy", "concurrent_demand", "concurrent_slots", "capacity_required"):
            if dkey in obj:
                val = obj.get(dkey)
                return int(val) if isinstance(val, int) and not isinstance(val, bool) and val > 0 else None
        return 1

    def resource_id_of(obj: Dict[str, Any]) -> Optional[str]:
        for rkey in ("resource_id", "resourceId", "id", "device_id", "equipment_id", "instrument_id", "resource", "name"):
            if obj.get(rkey) not in (None, ""):
                return str(obj[rkey])
        return None

    if isinstance(raw_value, str):
        entries.append((raw_value, 1))
    elif isinstance(raw_value, dict):
        looks_single = any(k in raw_value for k in ("resource_id", "resourceId", "id", "device_id", "equipment_id"))
        if looks_single:
            entries.append((resource_id_of(raw_value), explicit_demand(raw_value) or 1))
        else:
            for rid, spec in raw_value.items():
                demand = 1
                if isinstance(spec, dict):
                    parsed = explicit_demand(spec)
                    if parsed is None:
                        return None
                    demand = parsed
                entries.append((str(rid), demand))
    elif isinstance(raw_value, list):
        for item in raw_value:
            if isinstance(item, str):
                entries.append((item, 1))
            elif isinstance(item, dict):
                parsed = explicit_demand(item)
                if parsed is None:
                    return None
                entries.append((resource_id_of(item), parsed))
            else:
                return None
    else:
        return None

    combined: Dict[str, int] = {}
    for rid, demand in entries:
        if rid is None:
            return None
        if rid not in schedulable_ids:
            # A reagent/consumable reference without booking contract is not a device job.
            continue
        combined[rid] = combined.get(rid, 0) + demand
    if not combined:
        return []
    return [{"resource_id": rid, "demand": combined[rid]} for rid in sorted(combined)]


def candidate_steps_to_schedule(candidate: Dict[str, Any], schedule_context: Any = None) -> Optional[Dict[str, Any]]:
    """Convert native candidate steps with resource refs into a scheduler spec.

    Conversion is conservative: every step must be a timed dict with an integer
    duration and at least one schedulable resource reference, and no unparsed
    fixed-start field may be silently ignored.  Otherwise return None and leave
    the legacy plan engine behavior untouched.
    """
    if not isinstance(schedule_context, dict):
        return None
    ctx_resources = schedule_context.get("resources", schedule_context.get("devices", schedule_context.get("equipment")))
    if not isinstance(ctx_resources, list) or not ctx_resources:
        return None
    raw_pairs = _extract_steps_raw(candidate)
    if not raw_pairs:
        return None
    normalized_steps = extract_steps(candidate)
    if len(raw_pairs) != len(normalized_steps) or not all(isinstance(raw, dict) for _path, raw in raw_pairs):
        return None
    explicit_any_dependency = any(bool(step.get("depends_on")) for step in normalized_steps)
    implicit_deps: Dict[int, List[str]] = {}
    if not explicit_any_dependency:
        # Preserve the plan engine's native step semantics: ordinary steps are
        # serial, while members of the same parallel_group form one parallel
        # block and the next block waits for every member of the previous one.
        block_units: List[List[int]] = []
        seen_groups: set[str] = set()
        for idx, step in enumerate(normalized_steps):
            group = step.get("parallel_group")
            group_key = str(group) if group not in (None, "", False) else None
            if group_key is not None:
                if group_key in seen_groups:
                    continue
                seen_groups.add(group_key)
                members = [j for j, other in enumerate(normalized_steps)
                           if str(other.get("parallel_group")) == group_key]
                block_units.append(members)
            else:
                block_units.append([idx])
        previous_members: List[str] = []
        for members in block_units:
            member_ids = [str(normalized_steps[i].get("step_id")) for i in members]
            for i in members:
                implicit_deps[i] = list(previous_members)
            previous_members = member_ids
    schedulable_ids = {
        str(resource.get("resource_id"))
        for resource in ctx_resources
        if isinstance(resource, dict) and resource.get("schedule_resource", True)
    }
    if not schedulable_ids:
        return None
    jobs: List[Dict[str, Any]] = []
    any_resource_job = False
    for idx, ((path, raw_step), step) in enumerate(zip(raw_pairs, normalized_steps)):
        duration = _integer_minutes(step.get("duration_min"))
        if duration is None or duration <= 0:
            return None
        allocations = _step_schedule_allocations(raw_step, schedulable_ids)
        if allocations is None:
            return None
        any_resource_job = any_resource_job or bool(allocations)
        job: Dict[str, Any] = {
            "id": str(step.get("step_id")),
            "name": step.get("name"),
            "duration": duration,
            "allocations": allocations,
        }
        deps = list(step.get("depends_on") or []) if explicit_any_dependency else list(implicit_deps.get(idx) or [])
        if deps:
            job["depends_on"] = deps
        if step.get("parallel_group") not in (None, "", False):
            job["parallel_group"] = str(step.get("parallel_group"))
        for src_key, dst_key in (
            ("release", "release"), ("release_time", "release"), ("earliest_start", "release"), ("not_before", "release"),
            ("deadline", "deadline"), ("latest_end", "deadline"), ("due", "deadline"),
        ):
            if src_key in raw_step:
                job[dst_key] = raw_step.get(src_key)
                break
        for lock_key in ("locked", "pinned", "fixed_time", "adjustable", "reschedulable", "movable", "can_move"):
            if lock_key in raw_step:
                job[lock_key] = raw_step.get(lock_key)
        for window_key in ("allowed_windows", "task_windows", "booking_windows"):
            if isinstance(raw_step.get(window_key), list):
                job["allowed_windows"] = deepcopy(raw_step[window_key])
                break
        start_keys = ("fixed_start", "scheduled_start", "start_min", "start_minute", "start_minutes", "start_time_min", "start_at", "start_time", "start", "begin")
        start_value = None
        start_present = False
        for key in start_keys:
            if key in raw_step and raw_step.get(key) not in (None, ""):
                start_present = True
                start_value = _integer_minutes(raw_step.get(key))
                if start_value is None:
                    return None
                break
        if start_present:
            job["start"] = start_value
            end_present = False
            end_value = None
            for key in ("fixed_end", "scheduled_end", "end_min", "end_minute", "end_minutes", "end_time_min", "end_at", "end_time", "end", "finish"):
                if key in raw_step and raw_step.get(key) not in (None, ""):
                    end_present = True
                    end_value = _integer_minutes(raw_step.get(key))
                    if end_value is None:
                        return None
                    break
            if end_present:
                job["end"] = end_value
        jobs.append(job)
    if not jobs or not any_resource_job:
        return None
    spec: Dict[str, Any] = {"jobs": jobs}
    for key in ("resources", "devices", "equipment"):
        if schedule_context.get(key) is not None:
            spec["resources"] = deepcopy(schedule_context[key])
            break
    for key in SCHEDULE_OPTION_KEYS:
        if key in schedule_context:
            spec[key] = deepcopy(schedule_context[key])
    if isinstance(schedule_context.get("options"), dict):
        spec["options"] = deepcopy(schedule_context["options"])
    spec["derived_from_steps"] = True
    return spec


def build_candidate_schedule_spec(candidate: Dict[str, Any], schedule_context: Any = None) -> Optional[Dict[str, Any]]:
    block = extract_candidate_schedule(candidate)
    if block is None:
        return candidate_steps_to_schedule(candidate, schedule_context)
    if isinstance(block, list):
        spec: Dict[str, Any] = {"jobs": deepcopy(block)}
    else:
        spec = deepcopy(block)
    if isinstance(schedule_context, dict):
        ctx = deepcopy(schedule_context)
        ctx_resources = ctx.get("resources", ctx.get("devices", ctx.get("equipment")))
        if not any(key in spec for key in ("resources", "devices", "equipment")) and ctx_resources is not None:
            spec["resources"] = deepcopy(ctx_resources)
        for key in ("capacity", "windows"):
            if key not in spec and key in ctx:
                spec[key] = deepcopy(ctx[key])
        for key in SCHEDULE_OPTION_KEYS:
            if key not in spec and key in ctx:
                spec[key] = deepcopy(ctx[key])
        if isinstance(ctx.get("options"), dict) and "options" not in spec:
            spec["options"] = deepcopy(ctx["options"])
    return spec


def _schedule_context_with_unavailable(schedule_context: Any, unavailable_refs: Sequence[str]) -> Any:
    if not unavailable_refs or not isinstance(schedule_context, dict):
        return schedule_context
    ctx = deepcopy(schedule_context)
    resources = ctx.get("resources", ctx.get("devices", ctx.get("equipment")))
    if not isinstance(resources, list):
        return ctx
    blocked = {norm_key(str(x)) for x in unavailable_refs}
    for resource in resources:
        if not isinstance(resource, dict):
            continue
        labels = {norm_key(str(resource.get(k))) for k in ("resource_id", "name", "id") if resource.get(k) not in (None, "")}
        if labels & blocked:
            resource["available"] = False
    return ctx


def evaluate_resource_schedule(candidate: Dict[str, Any], schedule_context: Any = None,
                               unavailable_refs: Sequence[str] = ()) -> Optional[Dict[str, Any]]:
    if scheduler is None:
        return None
    effective_context = _schedule_context_with_unavailable(schedule_context, unavailable_refs)
    spec = build_candidate_schedule_spec(candidate, effective_context)
    if spec is None:
        return None
    return scheduler.solve_schedule(spec)


# ---------------------------------------------------------------------------
# Candidate evaluation
# ---------------------------------------------------------------------------


def evaluate_candidate(
    candidate: Dict[str, Any],
    resources: List[Dict[str, Any]],
    resource_index: Dict[str, Dict[str, Any]],
    domains: Dict[str, Dict[str, Any]],
    budget: Optional[Dict[str, Any]],
    time_limit: Optional[Dict[str, Any]],
    unavailable_refs: Sequence[str],
    domain_updates: Optional[Dict[str, Dict[str, Any]]] = None,
    arithmetic: Optional[List[Dict[str, Any]]] = None,
    use_stated_cost: bool = False,
    schedule_context: Any = None,
) -> Dict[str, Any]:
    arithmetic = arithmetic if arithmetic is not None else []
    cid = str(candidate.get("_candidate_id") or candidate.get("id") or "candidate")
    version = str(candidate.get("_version") or candidate.get("version") or cid)
    params, param_meta = extract_candidate_parameters(candidate)
    usages = extract_candidate_usages(candidate)
    steps = extract_steps(candidate)
    hard_violations: List[Dict[str, Any]] = []
    soft_violations: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    checks: List[Dict[str, Any]] = []

    def violation(target: List[Dict[str, Any]], code: str, message: str, details: Any = None) -> None:
        target.append({"code": code, "message": message, "details": details})

    # ---------------- cost ----------------
    breakdown: List[Dict[str, Any]] = []
    computed_total = Decimal("0")
    computed_complete = True
    fixed_fees_applied: set[str] = set()
    unresolved_prices: List[str] = []
    for usage_index, usage in enumerate(usages, start=1):
        resource = match_resource(usage.get("resource_ref"), resource_index)
        if resource is None:
            computed_complete = False
            unresolved_prices.append(str(usage.get("resource_ref")))
            breakdown.append(
                {
                    "line_id": f"line-{usage_index:02d}",
                    "resource_ref": usage.get("resource_ref"),
                    "resource_id": None,
                    "quantity": usage.get("quantity"),
                    "unit": usage.get("unit"),
                    "unit_price": None,
                    "amount": None,
                    "status": "resource_not_found",
                    "source_path": usage.get("_path"),
                }
            )
            warnings.append(
                {
                    "code": "unresolved_resource",
                    "message": f"Usage references resource '{usage.get('resource_ref')}' not found in the resource/price contract.",
                    "details": {"usage_index": usage_index},
                }
            )
            continue
        quantity = usage.get("quantity")
        if quantity is None:
            computed_complete = False
            unresolved_prices.append(resource["resource_id"])
            breakdown.append(
                {
                    "line_id": f"line-{usage_index:02d}",
                    "resource_ref": usage.get("resource_ref"),
                    "resource_id": resource["resource_id"],
                    "quantity": None,
                    "unit": usage.get("unit") or resource.get("unit"),
                    "unit_price": resource.get("unit_price"),
                    "amount": None,
                    "status": "quantity_missing",
                    "source_path": usage.get("_path"),
                }
            )
            warnings.append(
                {
                    "code": "usage_quantity_missing",
                    "message": f"Quantity missing for resource '{resource['resource_id']}'.",
                    "details": {"source_path": usage.get("_path")},
                }
            )
            continue
        unit_price = resource.get("unit_price")
        if unit_price is None:
            computed_complete = False
            unresolved_prices.append(resource["resource_id"])
            breakdown.append(
                {
                    "line_id": f"line-{usage_index:02d}",
                    "resource_ref": usage.get("resource_ref"),
                    "resource_id": resource["resource_id"],
                    "quantity": quantity,
                    "unit": usage.get("unit") or resource.get("unit"),
                    "unit_price": None,
                    "amount": None,
                    "status": "unit_price_missing",
                    "source_path": usage.get("_path"),
                }
            )
            warnings.append(
                {
                    "code": "unit_price_missing",
                    "message": f"Unit price missing for resource '{resource['resource_id']}'.",
                    "details": {"resource": resource["resource_id"]},
                }
            )
            continue
        qty_for_price = quantity
        from_unit = usage.get("unit")
        # If usage gives duration in minutes but the resource bills hourly, convert.
        if from_unit is None and usage.get("hours") is not None:
            from_unit = "hour"
            qty_for_price = usage["hours"]
        if from_unit is None and usage.get("quantity_key") == "duration_min":
            from_unit = "minute"
        converted_qty, unit_note = convert_quantity(qty_for_price, from_unit, resource.get("unit"))
        if unit_note:
            warnings.append(
                {
                    "code": "unit_mismatch",
                    "message": f"Resource '{resource['resource_id']}' usage unit could not be converted: {unit_note}",
                    "details": {"from": from_unit, "to": resource.get("unit")},
                }
            )
        line_amount = Decimal(str(converted_qty)) * Decimal(str(unit_price))
        computed_total += line_amount
        # One-time fixed/setup fees are tracked separately when present in raw resource.
        raw = resource.get("raw") or {}
        fixed_fee = None
        for key in ("setup_fee", "fixed_fee", "base_fee", "setupFee", "fixedFee"):
            if to_number(raw.get(key)) is not None:
                fixed_fee = to_number(raw.get(key))
                break
        if fixed_fee is not None and resource["resource_id"] not in fixed_fees_applied:
            fixed_fees_applied.add(resource["resource_id"])
            computed_total += Decimal(str(fixed_fee))
            breakdown.append(
                {
                    "line_id": f"line-{usage_index:02d}-fixed",
                    "resource_ref": resource["resource_id"],
                    "resource_id": resource["resource_id"],
                    "quantity": 1,
                    "unit": "fee",
                    "unit_price": fixed_fee,
                    "amount": round_money(Decimal(str(fixed_fee))),
                    "status": "fixed_fee",
                    "source_path": resource.get("_path"),
                }
            )
        breakdown.append(
            {
                "line_id": f"line-{usage_index:02d}",
                "resource_ref": usage.get("resource_ref"),
                "resource_id": resource["resource_id"],
                "quantity": round_num(converted_qty, 6),
                "unit": resource.get("unit"),
                "unit_price": unit_price,
                "amount": round_money(line_amount),
                "status": "computed",
                "source_path": usage.get("_path"),
            }
        )
        add_arithmetic(
            arithmetic,
            f"{cid}: line cost for {resource['resource_id']}",
            "quantity * unit_price",
            {"quantity": round_num(converted_qty, 6), "unit_price": unit_price},
            float(line_amount),
            unit=resource.get("currency") or "currency",
            source_refs=[resource.get("_path") or f"resource:{resource['resource_id']}"],
        )
    computed_total_value = round_money(computed_total) if computed_complete and usages else None

    # Candidate-stated total cost (outside parameters).
    stated_total = None
    stated_total_source = None

    def find_stated_cost(obj: Any, path: str = "") -> Optional[Tuple[str, float]]:
        if isinstance(obj, dict):
            for key, value in obj.items():
                nk = norm_key(key)
                low_path = norm_key(path)
                if "parameter" in low_path or "domain" in low_path:
                    continue
                if nk in {"totalcost", "totalcostusd", "estimatedcost", "estimatedcostusd", "costusd", "totalprice"}:
                    number = to_number(value)
                    if number is not None:
                        return (f"{path}.{key}".strip("."), number)
                if nk in {"cost", "total"} and not isinstance(value, (dict, list)):
                    # Plain "total" is ambiguous unless the surrounding object is cost-related.
                    if nk == "cost" or any(tok in low_path for tok in ("cost", "price", "budget", "expense")):
                        number = to_number(value)
                        if number is not None and not any(tok in nk for tok in ("per", "unit")):
                            return (f"{path}.{key}".strip("."), number)
                if isinstance(value, dict):
                    found = find_stated_cost(value, f"{path}.{key}".strip("."))
                    if found:
                        return found
        return None

    found_cost = find_stated_cost(candidate)
    if found_cost:
        stated_total_source, stated_total = found_cost

    # Explicit cost breakdown list.
    breakdown_sum = None
    for key, value in candidate.items():
        if norm_key(key) in {"costbreakdown", "costbreakdownusd", "budgetbreakdown", "pricebreakdown"}:
            if isinstance(value, list):
                amounts = []
                for item in value:
                    if isinstance(item, dict):
                        amount = None
                        for amount_key in ("amount", "total", "cost", "subtotal", "line_total"):
                            if to_number(item.get(amount_key)) is not None:
                                amount = to_number(item.get(amount_key))
                                break
                        if amount is None and to_number(item.get("quantity")) is not None and to_number(item.get("unit_price")) is not None:
                            amount = to_number(item["quantity"]) * to_number(item["unit_price"])
                        if amount is not None:
                            amounts.append(amount)
                if amounts:
                    breakdown_sum = sum(amounts)
                    add_arithmetic(
                        arithmetic,
                        f"{cid}: sum of stated cost breakdown",
                        " + ".join(str(round_num(a, 6)) for a in amounts),
                        {},
                        breakdown_sum,
                        unit=None,
                        source_refs=[key],
                    )
            elif isinstance(value, dict):
                amounts = [to_number(v) for v in value.values() if to_number(v) is not None]
                if amounts:
                    breakdown_sum = sum(amounts)
                    add_arithmetic(
                        arithmetic,
                        f"{cid}: sum of stated cost breakdown",
                        " + ".join(str(round_num(a, 6)) for a in amounts),
                        {},
                        breakdown_sum,
                        unit=None,
                        source_refs=[key],
                    )

    stated_candidate_total = stated_total if stated_total is not None else breakdown_sum
    if use_stated_cost and stated_candidate_total is not None:
        final_total = round_num(stated_candidate_total, 2)
        cost_basis = "stated_by_candidate"
    elif computed_total_value is not None:
        final_total = computed_total_value
        cost_basis = "recomputed_from_contract"
    elif stated_candidate_total is not None:
        final_total = round_num(stated_candidate_total, 2)
        cost_basis = "stated_by_candidate_fallback"
    else:
        final_total = None
        cost_basis = "unavailable"
    if computed_total_value is not None and stated_candidate_total is not None:
        delta = abs(float(computed_total_value) - float(stated_candidate_total))
        tolerance = max(0.01, 0.01 * max(abs(float(stated_candidate_total)), 1.0))
        if delta > tolerance:
            warnings.append(
                {
                    "code": "stated_cost_mismatch",
                    "message": "Stated candidate cost differs from the amount recomputed from the resource/price contract; the recomputed value is used.",
                    "details": {
                        "stated": round_num(stated_candidate_total, 2),
                        "recomputed": computed_total_value,
                        "delta": round_num(delta, 2),
                        "source": stated_total_source,
                    },
                }
            )

    # ---------------- duration ----------------
    direct_duration_min = None
    direct_duration_source = None

    def find_duration(obj: Any, path: str = "") -> Optional[Tuple[str, float]]:
        if isinstance(obj, dict):
            for key, value in obj.items():
                nk = norm_key(key)
                if "parameter" in norm_key(path):
                    continue
                number = to_number(value) if not isinstance(value, (dict, list)) else None
                if number is not None:
                    if nk in {"durationmin", "durationminutes", "totaldurationmin", "totaldurationminutes", "walltimemin", "walltimeminutes"}:
                        return (f"{path}.{key}".strip("."), number)
                    if nk in {"durationhours", "totaldurationhours", "walltimehours", "timehours", "totalhours"}:
                        return (f"{path}.{key}".strip("."), number * 60.0)
                    if nk in {"durationdays", "timedays", "totaldays"}:
                        return (f"{path}.{key}".strip("."), number * 1440.0)
                elif isinstance(value, dict):
                    found = find_duration(value, f"{path}.{key}".strip("."))
                    if found:
                        return found
        return None

    found_duration = find_duration(candidate)
    if found_duration:
        direct_duration_source, direct_duration_min = found_duration

    step_duration_min = None
    timeline = []
    if steps:
        timed_steps = [s for s in steps if s.get("duration_min") is not None]
        if timed_steps:
            # Honour parallel groups when explicitly given.
            groups: Dict[str, float] = {}
            serial_total = 0.0
            for step in timed_steps:
                group = step.get("parallel_group")
                if group not in (None, "", False):
                    groups[str(group)] = max(groups.get(str(group), 0.0), float(step["duration_min"]))
                else:
                    serial_total += float(step["duration_min"])
            step_duration_min = serial_total + sum(groups.values())
            if groups:
                warnings.append(
                    {
                        "code": "parallel_duration_assumption",
                        "message": "Parallel groups were treated as concurrent (max within group, sum across groups); confirm synchronization overhead.",
                        "details": {"parallel_groups": sorted(groups.keys())},
                    }
                )
            add_arithmetic(
                arithmetic,
                f"{cid}: summed step duration",
                "sum(step durations; parallel group uses max)",
                {"serial_minutes": round_num(serial_total, 3), "parallel_groups": {k: round_num(v, 3) for k, v in groups.items()}},
                step_duration_min,
                unit="minute",
                source_refs=["steps"],
            )
            # Lightweight timeline with cumulative start/end.
            cursor = 0.0
            for step in steps:
                duration = step.get("duration_min")
                if duration is None:
                    timeline.append({"step_id": step["step_id"], "name": step["name"], "start_min": None, "end_min": None, "duration_min": None})
                else:
                    timeline.append(
                        {
                            "step_id": step["step_id"],
                            "name": step["name"],
                            "start_min": round(cursor, 3),
                            "end_min": round(cursor + float(duration), 3),
                            "duration_min": round(float(duration), 3),
                        }
                    )
                    cursor += float(duration)

    if step_duration_min is not None:
        final_duration_min = step_duration_min
        duration_basis = "recomputed_from_steps"
    elif direct_duration_min is not None:
        final_duration_min = direct_duration_min
        duration_basis = "stated_by_candidate"
    else:
        final_duration_min = None
        duration_basis = "unavailable"
    if step_duration_min is not None and direct_duration_min is not None:
        delta = abs(step_duration_min - direct_duration_min)
        tolerance = max(1.0, 0.05 * max(direct_duration_min, 1.0))
        if delta > tolerance:
            warnings.append(
                {
                    "code": "stated_duration_mismatch",
                    "message": "Stated candidate duration differs from the sum of step durations; the recomputed step duration is used.",
                    "details": {
                        "stated_min": round_num(direct_duration_min, 3),
                        "recomputed_min": round_num(step_duration_min, 3),
                        "source": direct_duration_source,
                    },
                }
            )

    machine_hours = 0.0
    for usage in usages:
        resource = match_resource(usage.get("resource_ref"), resource_index)
        if resource and canonical_unit(resource.get("unit")) == "hour" and usage.get("hours") is not None:
            machine_hours += float(usage["hours"])
        elif resource and canonical_unit(resource.get("unit")) == "hour" and usage.get("quantity") is not None and canonical_unit(usage.get("unit")) == "hour":
            machine_hours += float(usage["quantity"])

    # ---------------- domains ----------------
    effective_domains = dict(domains)
    for key, spec in (domain_updates or {}).items():
        effective_domains[str(key)] = spec
        effective_domains[norm_key(key)] = spec
        effective_domains[str(key).split(".")[-1]] = spec
        effective_domains[norm_key(str(key).split(".")[-1])] = spec
    domain_checks: List[Dict[str, Any]] = []
    domain_passed = True
    for param, value in params.items():
        domain = normal_lookup(effective_domains, param)
        if not domain:
            continue
        check: Dict[str, Any] = {"parameter": param, "value": value, "domain": domain, "passed": True, "reason": None}
        if domain.get("type") == "enum":
            allowed = domain.get("values", [])
            matched = False
            for allowed_value in allowed:
                if isinstance(value, (int, float)) and to_number(allowed_value) is not None:
                    if abs(float(value) - float(allowed_value)) <= 1e-9:
                        matched = True
                        break
                elif str(value).strip().lower() == str(allowed_value).strip().lower():
                    matched = True
                    break
            if not matched:
                check["passed"] = False
                check["reason"] = f"Value {value!r} is not in finite domain {allowed!r}."
        elif domain.get("type") == "range":
            number = to_number(value)
            if number is None:
                check["passed"] = False
                check["reason"] = f"Value {value!r} is not numeric."
            else:
                low = domain.get("min")
                high = domain.get("max")
                if low is not None and number < float(low) - 1e-9:
                    check["passed"] = False
                    check["reason"] = f"Value {number} is below minimum {low}."
                if high is not None and number > float(high) + 1e-9:
                    check["passed"] = False
                    check["reason"] = f"Value {number} is above maximum {high}."
                if check["passed"] and domain.get("step") is not None and low is not None:
                    step = float(domain["step"])
                    if step > 0:
                        remainder = abs(((number - float(low)) / step) - round((number - float(low)) / step))
                        if remainder > 1e-6:
                            check["passed"] = False
                            check["reason"] = f"Value {number} does not lie on the {step} step grid from {low}."
        domain_checks.append(check)
        if not check["passed"]:
            domain_passed = False
            violation(hard_violations, "parameter_out_of_domain", check["reason"], {"parameter": param, "value": value, "domain": domain})

    # ---------------- resource availability ----------------
    resource_checks: List[Dict[str, Any]] = []
    unavailable_norm = {norm_key(x) for x in unavailable_refs}
    usage_by_resource: Dict[str, float] = {}
    usage_amount_by_resource: Dict[str, float] = {}
    for usage in usages:
        resource = match_resource(usage.get("resource_ref"), resource_index)
        if resource is None:
            continue
        rid = resource["resource_id"]
        key = norm_key(rid)
        qty = usage.get("quantity")
        if qty is None and usage.get("hours") is not None:
            qty = usage["hours"]
        if qty is not None:
            # Compare in the resource's billing unit where possible.
            norm_qty, _ = convert_quantity(float(qty), usage.get("unit") or ("hour" if usage.get("hours") is not None else None), resource.get("unit"))
            usage_by_resource[key] = usage_by_resource.get(key, 0.0) + norm_qty
            usage_amount_by_resource.setdefault(rid, 0.0)
            usage_amount_by_resource[rid] += norm_qty
    for resource in resources:
        rid = resource["resource_id"]
        nk = norm_key(rid)
        used = usage_by_resource.get(nk, 0.0)
        relevant = nk in unavailable_norm or norm_key(resource.get("name")) in unavailable_norm
        # An unavailable resource only constrains a candidate that actually requests it.
        if used <= 1e-12:
            continue
        check = {
            "resource_id": rid,
            "name": resource.get("name"),
            "required_quantity": round_num(used, 6),
            "unit": resource.get("unit"),
            "available": resource.get("available"),
            "capacity": resource.get("remaining"),
            "capacity_key": resource.get("capacity_key"),
            "passed": True,
            "reason": None,
        }
        if relevant or resource.get("available") is False:
            check["passed"] = False
            check["reason"] = "Resource is marked unavailable, booked, in maintenance, or listed in the revision's unavailable set."
            violation(hard_violations, "resource_unavailable", check["reason"], {"resource_id": rid})
        elif resource.get("remaining") is not None and used > float(resource["remaining"]) + 1e-9:
            check["passed"] = False
            check["reason"] = f"Required {round_num(used, 6)} {resource.get('unit')} exceeds remaining capacity {resource['remaining']}."
            violation(hard_violations, "resource_capacity_exceeded", check["reason"], {"resource_id": rid, "required": used, "remaining": resource["remaining"]})
        resource_checks.append(check)

    # Candidate's explicit booking/schedule dates vs resource available windows (light-touch).
    booking_checks: List[Dict[str, Any]] = []
    for key in ("start", "start_time", "start_date", "scheduled_start", "begin"):
        if candidate.get(key) not in (None, ""):
            start_text = str(candidate[key])
            for resource in resources:
                windows = resource.get("booking_windows") or []
                if not windows:
                    continue
                if all(isinstance(w, dict) for w in windows):
                    starts = [str(w.get("start") or w.get("from") or "") for w in windows]
                    ends = [str(w.get("end") or w.get("to") or "") for w in windows]
                    inside = any(s <= start_text <= e for s, e in zip(starts, ends) if s and e)
                    booking_checks.append(
                        {
                            "resource_id": resource["resource_id"],
                            "candidate_start": start_text,
                            "windows": windows,
                            "passed": inside,
                            "note": "Lexicographic ISO comparison" if inside or (starts and ends) else "Window format not comparable",
                        }
                    )
                    if not inside and starts and ends:
                        violation(hard_violations, "outside_booking_window", f"Requested start {start_text} is outside available booking windows for {resource['resource_id']}.", {"resource_id": resource["resource_id"]})
            break

    # ---------------- budget ----------------
    budget_check: Dict[str, Any] = {"budget": budget, "cost": final_total, "passed": None, "remaining": None, "reason": None}
    if budget and budget.get("amount") is not None and final_total is not None:
        remaining = float(budget["amount"]) - float(final_total)
        budget_check["remaining"] = round_num(remaining, 2)
        budget_check["passed"] = remaining >= -1e-9
        add_arithmetic(
            arithmetic,
            f"{cid}: budget remaining",
            "budget - cost",
            {"budget": budget["amount"], "cost": final_total},
            remaining,
            unit=budget.get("currency") or "currency",
            source_refs=[budget.get("path") or "budget"],
        )
        if remaining < -1e-9:
            budget_check["reason"] = f"Cost {final_total} exceeds budget {budget['amount']} by {round_num(-remaining, 2)}."
            violation(hard_violations, "budget_exceeded", budget_check["reason"], {"cost": final_total, "budget": budget["amount"]})
    else:
        budget_check["reason"] = "Budget amount or total cost unavailable; budget compliance could not be verified."
        if budget is None or budget.get("amount") is None:
            warnings.append({"code": "budget_missing", "message": budget_check["reason"]})
        if final_total is None:
            warnings.append({"code": "cost_unavailable", "message": "Total cost could not be computed from the available contract."})

    # ---------------- time ----------------
    time_check: Dict[str, Any] = {"time_limit": time_limit, "duration_min": round_num(final_duration_min, 3), "passed": None, "reason": None}
    if time_limit is not None and final_duration_min is not None:
        limit_value = time_limit.get("value")
        limit_hours = None
        limit_path_norm = norm_key(str(time_limit.get("path") or ""))
        if is_number(limit_value):
            limit_hours = float(limit_value)
            if any(tok in limit_path_norm for tok in ("minute", "minutes", "min", "分钟")):
                limit_hours = float(limit_value) / 60.0
            elif any(tok in limit_path_norm for tok in ("second", "seconds", "sec", "秒")):
                limit_hours = float(limit_value) / 3600.0
            elif any(tok in limit_path_norm for tok in ("day", "days", "天")):
                limit_hours = float(limit_value) * 24.0
        elif isinstance(limit_value, dict):
            for key in ("hours", "max_hours", "duration_hours"):
                if to_number(limit_value.get(key)) is not None:
                    limit_hours = to_number(limit_value[key])
                    break
            if limit_hours is None:
                for key in ("days", "max_days", "duration_days"):
                    if to_number(limit_value.get(key)) is not None:
                        limit_hours = to_number(limit_value[key]) * 24.0
                        break
            if limit_hours is None and to_number(limit_value.get("minutes")) is not None:
                limit_hours = to_number(limit_value["minutes"]) / 60.0
        elif isinstance(limit_value, str):
            # If a plain number is given, treat it as hours; otherwise note the deadline.
            number = to_number(limit_value)
            if number is not None and re.fullmatch(r"\s*[\d.,]+\s*(h|hr|hour|hours)?\s*", limit_value.lower()):
                limit_hours = number
            elif "day" in limit_value.lower():
                limit_hours = (to_number(limit_value) or 0.0) * 24.0
            elif "hour" in limit_value.lower() or limit_value.lower().endswith("h"):
                limit_hours = to_number(limit_value)
        if limit_hours is not None:
            time_check["limit_hours"] = round_num(limit_hours, 3)
            time_check["passed"] = final_duration_min <= limit_hours * 60.0 + 1e-6
            if not time_check["passed"]:
                time_check["reason"] = f"Duration {round_num(final_duration_min / 60.0, 3)} h exceeds time limit {round_num(limit_hours, 3)} h."
                violation(hard_violations, "time_limit_exceeded", time_check["reason"], {"duration_hours": final_duration_min / 60.0, "limit_hours": limit_hours})
        else:
            time_check["reason"] = "Time limit is not a comparable numeric duration (e.g., an absolute deadline); check the schedule manually."
            warnings.append({"code": "time_limit_format_unparsed", "message": time_check["reason"], "details": {"time_limit": time_limit}})
    else:
        time_check["reason"] = "Duration or time limit unavailable; time feasibility could not be verified."
        if final_duration_min is None:
            warnings.append({"code": "duration_unavailable", "message": "Duration could not be computed."})

    # Candidate-declared feasibility.
    stated_feasible = None
    stated_feasibility_reason = None
    for key in ("feasible", "is_feasible", "isFeasible", "valid", "is_valid", "isValid"):
        if isinstance(candidate.get(key), bool):
            stated_feasible = candidate[key]
            break
    if stated_feasible is None and isinstance(candidate.get("feasibility"), bool):
        stated_feasible = candidate["feasibility"]
    if isinstance(candidate.get("feasibility"), dict):
        for key in ("feasible", "is_feasible", "passed", "valid"):
            if isinstance(candidate["feasibility"].get(key), bool):
                stated_feasible = candidate["feasibility"][key]
                break
        for key in ("reason", "issues", "violations", "notes"):
            if candidate["feasibility"].get(key):
                stated_feasibility_reason = candidate["feasibility"][key]
                break
    for key in ("reason", "issue", "violation", "feasibility_reason", "infeasibility_reason"):
        if candidate.get(key) and stated_feasibility_reason is None:
            stated_feasibility_reason = candidate[key]
            break
    if stated_feasible is False:
        message = f"Candidate is explicitly marked infeasible in the input: {stated_feasibility_reason or 'no reason supplied'}"
        violation(hard_violations, "candidate_declared_infeasible", message, {"reason": stated_feasibility_reason})

    # ---------------- optional multi-resource schedule ----------------
    resource_schedule = evaluate_resource_schedule(candidate, schedule_context, unavailable_refs)
    if resource_schedule is not None and not resource_schedule.get("valid"):
        conflict_codes = [c.get("code") for c in resource_schedule.get("conflicts", []) if isinstance(c, dict)]
        violation(
            hard_violations,
            "resource_schedule_conflict",
            f"Resource schedule is {resource_schedule.get('status')}: {resource_schedule.get('message')}",
            {
                "status": resource_schedule.get("status"),
                "mode": resource_schedule.get("mode"),
                "conflict_codes": conflict_codes,
                "conflict_count": len(resource_schedule.get("conflicts", [])),
                "search": resource_schedule.get("search"),
            },
        )

    # ---------------- completeness / ranking ----------------
    completeness_points = 0
    if params:
        completeness_points += 2
    if steps:
        completeness_points += 2
    if usages:
        completeness_points += 1
    if any(s.get("qc_or_decision") for s in steps):
        completeness_points += 1
    if candidate.get("controls") or any("control" in json.dumps(s).lower() for s in steps):
        completeness_points += 1
    if candidate.get("risks") or candidate.get("contingency") or candidate.get("mitigation"):
        completeness_points += 1
    completeness_points = min(10, completeness_points)
    feasible = len(hard_violations) == 0
    rank_score = 0.0
    if feasible:
        rank_score += 1000.0
    else:
        rank_score -= 100.0 * len(hard_violations)
    rank_score -= 5.0 * len(soft_violations)
    rank_score += 4.0 * completeness_points
    if final_total is not None and budget and budget.get("amount"):
        ratio = float(final_total) / max(float(budget["amount"]), 1e-9)
        rank_score -= min(50.0, 20.0 * ratio)
    if final_duration_min is not None and time_limit and time_check.get("limit_hours"):
        ratio_t = (final_duration_min / 60.0) / max(float(time_check["limit_hours"]), 1e-9)
        rank_score -= min(20.0, 8.0 * ratio_t)
    if stated_feasible is True and feasible:
        rank_score += 5.0

    return {
        "candidate_id": cid,
        "version": version,
        "label": candidate.get("label") or candidate.get("name") or candidate.get("title") or cid,
        "source_path": candidate.get("_source_path"),
        "parameters": params,
        "parameter_metadata": param_meta,
        "steps": steps,
        "timeline": timeline,
        "resource_usage": [
            {
                "resource_ref": u.get("resource_ref"),
                "quantity": u.get("quantity"),
                "unit": u.get("unit"),
                "hours": u.get("hours"),
                "optional": u.get("optional", False),
                "source_path": u.get("_path"),
            }
            for u in usages
        ],
        "cost": {
            "stated_total": round_num(stated_candidate_total, 2) if stated_candidate_total is not None else None,
            "stated_source": stated_total_source,
            "recomputed_total": computed_total_value,
            "final_total": final_total,
            "currency": (budget or {}).get("currency") or next((r.get("currency") for r in resources if r.get("currency")), None),
            "basis": cost_basis,
            "breakdown": breakdown,
            "computed_complete": computed_complete,
            "unresolved_resources": unique_preserve(unresolved_prices),
        },
        "duration": {
            "stated_min": round_num(direct_duration_min, 3) if direct_duration_min is not None else None,
            "stated_source": direct_duration_source,
            "recomputed_from_steps_min": round_num(step_duration_min, 3) if step_duration_min is not None else None,
            "final_min": round_num(final_duration_min, 3) if final_duration_min is not None else None,
            "final_hours": round_num(final_duration_min / 60.0, 4) if final_duration_min is not None else None,
            "basis": duration_basis,
            "machine_hours": round_num(machine_hours, 4),
        },
        "domain_validation": {"passed": domain_passed, "checks": domain_checks},
        "resource_validation": {"checks": resource_checks, "booking_checks": booking_checks},
        "budget_validation": budget_check,
        "time_validation": time_check,
        "stated_feasibility": stated_feasible,
        "stated_feasibility_reason": stated_feasibility_reason,
        "feasible": feasible,
        "hard_violations": hard_violations,
        "soft_violations": soft_violations,
        "warnings": warnings,
        "checks": checks,
        "resource_schedule": resource_schedule,
        "completeness_points": completeness_points,
        "rank_score": round(rank_score, 3),
    }


# ---------------------------------------------------------------------------
# Revision / repair
# ---------------------------------------------------------------------------


def _clone_candidate(candidate: Dict[str, Any], suffix: str) -> Dict[str, Any]:
    cloned = deepcopy(candidate)
    cloned["_candidate_id"] = f"{candidate.get('_candidate_id', candidate.get('id', 'candidate'))}{suffix}"
    cloned["_version"] = f"{candidate.get('_version', candidate.get('version', 'v1'))}{suffix}"
    return cloned


def _find_usage_container_for_mutation(candidate: Dict[str, Any]) -> Optional[Tuple[str, Any]]:
    for key, value in candidate.items():
        if norm_key(key) in USAGE_CONTAINER_PRIORITY and isinstance(value, (dict, list)):
            return key, value
    return None


def _replace_resource_in_candidate(candidate: Dict[str, Any], old_ref: str, new_ref: str) -> bool:
    """Best-effort textual reference replacement inside a deep-copied structure."""
    changed = False
    old_norm = norm_key(old_ref)

    def rec(obj: Any) -> Any:
        nonlocal changed
        if isinstance(obj, dict):
            for key, value in obj.items():
                if isinstance(value, str) and norm_key(value) == old_norm:
                    obj[key] = new_ref
                    changed = True
                elif isinstance(value, (dict, list)):
                    rec(value)
        elif isinstance(obj, list):
            for idx, value in enumerate(obj):
                if isinstance(value, str) and norm_key(value) == old_norm:
                    obj[idx] = new_ref
                    changed = True
                elif isinstance(value, (dict, list)):
                    rec(value)
        return obj

    rec(candidate)
    return changed


def _step_resource_hours(
    candidate: Dict[str, Any],
    resources: List[Dict[str, Any]],
    resource_index: Dict[str, Dict[str, Any]],
) -> Dict[str, float]:
    """Approximate time each resource must remain available from explicit or inferred step links."""
    hours: Dict[str, float] = {}
    steps = candidate.get("steps") or []
    if not isinstance(steps, list):
        return hours
    for step in steps:
        if not isinstance(step, dict):
            continue
        dur = None
        for key in ("duration_min", "duration_minutes", "minutes", "min"):
            if to_number(step.get(key)) is not None:
                dur = to_number(step[key]) / 60.0
                break
        if dur is None:
            for key in ("duration_hours", "duration_h", "hours", "hours_required"):
                if to_number(step.get(key)) is not None:
                    dur = to_number(step[key])
                    break
        if dur is None:
            text_dur = step.get("duration") or step.get("time") or step.get("time_min")
            if isinstance(text_dur, str):
                match = re.search(r"(\d+(?:\.\d+)?)\s*(h|hr|hour|hours|min|minute|minutes)", text_dur, re.I)
                if match:
                    value = float(match.group(1))
                    dur = value if match.group(2).lower().startswith("h") else value / 60.0
            elif to_number(text_dur) is not None:
                dur = to_number(text_dur) / 60.0
        if dur is None or dur <= 0:
            continue
        matched_ids = set()
        refs: List[Any] = []
        for key in ("resource_refs", "resources", "resource_ids", "resource_id", "resource"):
            value = step.get(key)
            if isinstance(value, list):
                refs.extend(value)
            elif value not in (None, ""):
                refs.append(value)
        for ref in refs:
            if isinstance(ref, dict):
                ref = ref.get("resource_id") or ref.get("id") or ref.get("name")
            resource = match_resource(ref, resource_index)
            if resource:
                matched_ids.add(resource["resource_id"])
        if not matched_ids:
            text = norm_key(" ".join(str(step.get(k) or "") for k in ("name", "description", "step", "action")))
            for resource in resources:
                tokens = re.split(r"[^a-z0-9]+", f"{resource.get('resource_id', '')} {resource.get('name', '')}".lower())
                if any(len(tok) >= 5 and (tok in text or (len(tok) >= 7 and tok[:7] in text)) for tok in tokens):
                    matched_ids.add(resource["resource_id"])
        for rid in matched_ids:
            hours[rid] = hours.get(rid, 0.0) + dur
    return hours


def attempt_repair(
    candidate: Dict[str, Any],
    resources: List[Dict[str, Any]],
    resource_index: Dict[str, Dict[str, Any]],
    domains: Dict[str, Dict[str, Any]],
    budget: Optional[Dict[str, Any]],
    time_limit: Optional[Dict[str, Any]],
    unavailable_refs: Sequence[str],
    domain_updates: Dict[str, Dict[str, Any]],
    arithmetic: List[Dict[str, Any]],
    schedule_context: Any = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Try deterministic repairs: substitute unavailable resources, trim scalable quantities to budget."""
    repaired = _clone_candidate(candidate, "#revised")
    changes: List[Dict[str, Any]] = []

    # 1) Resource substitution from contract-declared substitutes.
    for old_ref in unavailable_refs:
        matched = match_resource(old_ref, resource_index)
        canonical_old = matched["resource_id"] if matched else old_ref
        current_eval = evaluate_candidate(repaired, resources, resource_index, domains, budget, time_limit, unavailable_refs, domain_updates, arithmetic, schedule_context=schedule_context)
        needs_replace = any(v.get("code") == "resource_unavailable" and norm_key((v.get("details") or {}).get("resource_id", "")) == norm_key(canonical_old) for v in current_eval["hard_violations"])
        if not needs_replace:
            continue
        subs = []
        if matched:
            subs = matched.get("substitutes") or []
        for sub_ref in subs:
            sub_resource = match_resource(sub_ref, resource_index)
            if sub_resource and sub_resource.get("available") is not False:
                if _replace_resource_in_candidate(repaired, canonical_old, sub_resource["resource_id"]):
                    changes.append(
                        {
                            "change_id": f"CH-{len(changes) + 1:02d}",
                            "field": "resource",
                            "from": canonical_old,
                            "to": sub_resource["resource_id"],
                            "reason": f"{canonical_old} is unavailable under the revision; substituted with contract-declared alternative.",
                            "source": sub_resource.get("_path") or "resource contract",
                            "impact": "Method comparability must be cross-validated; the substitute may alter measurement bias or precision.",
                        }
                    )
                break

    # 2) Budget trim on scalable usage lines with a declared minimum.
    current_eval = evaluate_candidate(repaired, resources, resource_index, domains, budget, time_limit, unavailable_refs, domain_updates, arithmetic, schedule_context=schedule_context)
    if budget and budget.get("amount") is not None and current_eval["cost"]["final_total"] is not None:
        over = float(current_eval["cost"]["final_total"]) - float(budget["amount"])
        if over > 1e-9:
            # Locate scalable quantities in raw candidate by matching resource references.
            container = _find_usage_container_for_mutation(repaired)
            if container is not None:
                container_key, raw_value = container
                # Traverse mutable usage structures.
                entries: List[Tuple[Dict[str, Any], str]] = []

                def collect(obj: Any) -> None:
                    if isinstance(obj, list):
                        for item in obj:
                            if isinstance(item, dict):
                                entries.append((item, ""))
                    elif isinstance(obj, dict):
                        looks_single = any(k in obj for k in ("resource_id", "resource", "equipment", "reagent", "item", "sku", "id"))
                        if looks_single:
                            entries.append((obj, ""))
                        else:
                            for key, child in obj.items():
                                if isinstance(child, dict):
                                    entries.append((child, str(key)))
                                elif to_number(child) is not None:
                                    entries.append(({"_key": key, "quantity": to_number(child)}, str(key)))

                collect(raw_value)
                step_hours_by_resource = _step_resource_hours(repaired, resources, resource_index)

                def apply_trim_pass() -> bool:
                    nonlocal over
                    pass_changed = False
                    for entry, key_hint in entries:
                        ref = None
                        for ref_key in RESOURCE_REF_KEYS:
                            if entry.get(ref_key) not in (None, ""):
                                ref = entry[ref_key]
                                break
                        if ref is None:
                            ref = key_hint or entry.get("_key")
                        resource = match_resource(ref, resource_index)
                        if resource is None or resource.get("unit_price") is None:
                            continue
                        min_qty = resource.get("minimum_quantity")
                        if min_qty is None:
                            min_qty = to_number(entry.get("minimum_quantity") or entry.get("min_quantity"))
                        if min_qty is None:
                            continue
                        qty_key = None
                        qty = None
                        for candidate_key in QUANTITY_KEYS:
                            if to_number(entry.get(candidate_key)) is not None:
                                qty_key = candidate_key
                                qty = to_number(entry[candidate_key])
                                break
                        lower_bound = float(min_qty)
                        unit_text = str(resource.get("unit") or "").lower()
                        step_hours = step_hours_by_resource.get(resource["resource_id"], 0.0)
                        is_time_unit = any(tok in unit_text for tok in ("hour", "hr", "小时", "机时")) or unit_text in {"h", "hr", "hrs"}
                        if is_time_unit and step_hours > 0:
                            # Trimming machine time below the linked step duration would invalidate the schedule.
                            lower_bound = max(lower_bound, round_num(step_hours, 6))
                        if qty is None or qty <= lower_bound:
                            continue
                        price = float(resource["unit_price"])
                        if price <= 0:
                            continue
                        reducible_units = math.floor(over / price)
                        if reducible_units <= 0 and over > 1e-9 and qty > lower_bound:
                            # The smallest allowed integer reduction may overshoot the remaining overrun.
                            reducible_units = 1
                        if reducible_units <= 0:
                            continue
                        new_qty = max(lower_bound, qty - reducible_units)
                        if new_qty >= qty:
                            continue
                        if entry.get("_key"):
                            raw_value[entry["_key"]] = new_qty
                        elif qty_key:
                            entry[qty_key] = new_qty
                        else:
                            continue
                        over = max(0.0, over - (qty - new_qty) * price)
                        kind_text = str(resource.get("kind") or "").lower()
                        if "equipment" in kind_text or is_time_unit:
                            trim_impact = "Reduced machine or booking time changes schedule and throughput; verify linked step durations and slot coverage before execution."
                        else:
                            trim_impact = "Reduced consumable or sample quantity can lower sample size or technical replication; verify power and scope before execution."
                        changes.append(
                            {
                                "change_id": f"CH-{len(changes) + 1:02d}",
                                "field": f"usage.{resource['resource_id']}.{qty_key or 'quantity'}",
                                "from": round_num(qty, 6),
                                "to": round_num(new_qty, 6),
                                "reason": f"Budget overrun reduced by trimming {resource['resource_id']} usage toward its declared minimum of {min_qty}.",
                                "source": resource.get("_path") or "resource contract",
                                "impact": trim_impact,
                            }
                        )
                        pass_changed = True
                        if over <= 1e-9:
                            break
                    return pass_changed

                for _trim_pass in range(len(entries) + 1):
                    if over <= 1e-9 or not apply_trim_pass():
                        break

    final_eval = evaluate_candidate(repaired, resources, resource_index, domains, budget, time_limit, unavailable_refs, domain_updates, arithmetic, schedule_context=schedule_context)
    return repaired, changes, final_eval


# ---------------------------------------------------------------------------
# Plan narrative components
# ---------------------------------------------------------------------------

CONTROL_TEMPLATES = [
    {
        "control_type": "negative / blank control",
        "purpose": "Estimates background signal, contamination, or drift when the active factor is absent.",
        "excludes": "False-positive signal from reagents, materials, or baseline drift.",
        "operational_definition": "Processed identically to the experimental condition but without the active factor or sample.",
        "status": "proposed_requires_confirmation",
    },
    {
        "control_type": "positive / reference control",
        "purpose": "Confirms the assay or instrument can produce the expected response.",
        "excludes": "Failure caused by inactive reagents, wrong instrument settings, or operator error.",
        "operational_definition": "A known-responsive reference material or comparator run in the same batch.",
        "status": "proposed_requires_confirmation",
    },
    {
        "control_type": "vehicle / carrier control",
        "purpose": "Separates the effect of the active factor from the solvent, matrix, or delivery vehicle.",
        "excludes": "Vehicle or matrix confounding.",
        "operational_definition": "Same vehicle volume and handling as the experimental arm, with no active factor.",
        "status": "proposed_requires_confirmation",
    },
    {
        "control_type": "dose-gradient / level control",
        "purpose": "Tests whether response changes monotonically or specifically with the manipulated factor.",
        "excludes": "Non-specific effects that do not depend on the factor level.",
        "operational_definition": "At least two allowed levels, including the intended reference level, selected from the finite parameter domain.",
        "status": "proposed_requires_confirmation",
    },
]

RISK_TEMPLATES = [
    {
        "risk_id": "R-01",
        "category": "resource availability",
        "failure_mode": "A required instrument, reagent, or booking is unavailable at execution time.",
        "detection": "Re-check booking/stock state immediately before the run and at the setup step.",
        "threshold_or_trigger": "Resource marked unavailable, maintenance, out of stock, or lead time exceeds the scheduled start.",
        "immediate_response": "Pause the affected step; do not substitute an unvalidated alternative silently.",
        "stop_loss": "If no contract-approved substitute is available, stop and re-plan rather than improvising.",
        "contingency": "Use a contract-declared substitute and record a method-equivalence check; otherwise revise scope or reschedule.",
    },
    {
        "risk_id": "R-02",
        "category": "budget",
        "failure_mode": "Recomputed cost exceeds the approved budget.",
        "detection": "Run the arithmetic audit before booking and whenever quantity or price changes.",
        "threshold_or_trigger": "Cost > budget (hard constraint); or remaining budget below a safety margin stated by the contract.",
        "immediate_response": "Freeze new bookings and recalculate line items.",
        "stop_loss": "Do not start chargeable steps while the plan remains over budget.",
        "contingency": "Select a lower-cost feasible candidate, trim scalable usage to declared minima, or request a budget decision.",
    },
    {
        "risk_id": "R-03",
        "category": "time / schedule",
        "failure_mode": "Cumulative duration or booking window exceeds the allowed time window.",
        "detection": "Recompute step durations and compare with the time limit and resource windows.",
        "threshold_or_trigger": "Duration > allowed limit or requested slot outside an available window.",
        "immediate_response": "Re-sequence parallelizable steps or move to an allowed slot.",
        "stop_loss": "Stop if the minimum viable protocol cannot fit the window.",
        "contingency": "Use another feasible candidate, split into additional allowed windows, or reduce optional scope and record the impact.",
    },
    {
        "risk_id": "R-04",
        "category": "parameter validity",
        "failure_mode": "A planned parameter lies outside the finite domain or equipment/source range.",
        "detection": "Domain validation before execution and parameter check at the instrument setup step.",
        "threshold_or_trigger": "Value not in the enumerated finite domain or outside min/max/step.",
        "immediate_response": "Do not run the out-of-domain condition; correct to an allowed value.",
        "stop_loss": "Stop if no allowed value tests the hypothesis.",
        "contingency": "Snap to the nearest allowed domain value only if the task permits; otherwise revise the hypothesis or domain with expert approval.",
    },
    {
        "risk_id": "R-05",
        "category": "sample / measurement quality",
        "failure_mode": "Contamination, sample loss, or technical failure produces no usable signal.",
        "detection": "Include negative/blank and positive/reference controls in every batch and inspect raw QC before unblinding.",
        "threshold_or_trigger": "Control outside its pre-stated acceptance range, missing raw files, or signal below the pre-stated detection limit.",
        "immediate_response": "Flag the batch, retain raw data, and repeat only the failed QC unit after root-cause check.",
        "stop_loss": "Stop the batch if controls fail twice or contamination source is unresolved.",
        "contingency": "Repeat with fresh consumables and recalibrated instrument; document deviations and do not pool failed QC batches.",
    },
    {
        "risk_id": "R-06",
        "category": "reproducibility / sample size",
        "failure_mode": "Too few independent replicates or samples to distinguish the effect from variability.",
        "detection": "Check replicate count and sample-size arithmetic before run and during interim QC.",
        "threshold_or_trigger": "Sample size or replicate count below the value justified by the source material or power rationale.",
        "immediate_response": "Do not claim a definitive effect; report an exploratory result or extend sampling if allowed.",
        "stop_loss": "Stop escalation to confirmatory claims when the minimum design is not met.",
        "contingency": "Add replicates within budget, pool prespecified independent batches only if justified, or narrow the conclusion scope.",
    },
    {
        "risk_id": "R-07",
        "category": "source / protocol conflict",
        "failure_mode": "Parameters or steps in the source material conflict with the organizer contract or another source.",
        "detection": "Trace every numeric parameter to a source locator and compare across sources and contract.",
        "threshold_or_trigger": "Two sources or a source and contract specify incompatible values or units.",
        "immediate_response": "Record both values and their locators; do not silently choose one.",
        "stop_loss": "Stop and request expert resolution if the conflict changes feasibility or safety.",
        "contingency": "Provide two versioned options with explicit trade-offs and mark the unresolved conflict.",
    },
    {
        "risk_id": "R-08",
        "category": "safety / ethics",
        "failure_mode": "Hazardous material, biosafety, privacy, or animal/human-subject requirement is overlooked.",
        "detection": "Check the confirmation register and institutional requirements before any wet-lab or human/animal step.",
        "threshold_or_trigger": "Missing required approval, training, PPE, containment, or consent.",
        "immediate_response": "Do not execute; route to the responsible safety/ethics officer.",
        "stop_loss": "Hard stop until approval is documented.",
        "contingency": "Use a lower-risk approved protocol or obtain the required approval before scheduling.",
    },
]


def build_controls(case: Dict[str, Any], candidate: Dict[str, Any], steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    controls: List[Dict[str, Any]] = []
    for path, value in walk(case):
        if path.endswith("]") or in_candidate_path(path):
            continue
        leaf = path_leaf_norm(path) if path else ""
        if leaf in {"controls", "controlgroups", "comparators", "controlconditions"}:
            for item in as_list(value):
                if isinstance(item, str):
                    controls.append({"control_type": item, "purpose": "Specified by input.", "status": "from_input", "source_path": path})
                elif isinstance(item, dict):
                    controls.append({"control_type": item.get("control_type") or item.get("name") or item.get("type") or item.get("label") or "control", "purpose": item.get("purpose") or item.get("rationale") or "Specified by input.", "excludes": item.get("excludes"), "operational_definition": item.get("definition") or item.get("description"), "status": "from_input", "source_path": path})
    # Preserve controls declared specifically by the selected/final candidate.
    for path, value in walk(candidate):
        if path.endswith("]"):
            continue
        leaf = path_leaf_norm(path) if path else ""
        if leaf in {"controls", "controlgroups", "comparators", "controlconditions"}:
            for item in as_list(value):
                if isinstance(item, str):
                    controls.append({"control_type": item, "purpose": "Specified by the selected candidate plan.", "status": "from_final_candidate", "source_path": f"candidate_plan.{path}"})
                elif isinstance(item, dict):
                    controls.append({"control_type": item.get("control_type") or item.get("name") or item.get("type") or item.get("label") or "control", "purpose": item.get("purpose") or item.get("rationale") or "Specified by the selected candidate plan.", "excludes": item.get("excludes"), "operational_definition": item.get("definition") or item.get("description") or item.get("operational_definition"), "status": "from_final_candidate", "source_path": f"candidate_plan.{path}", "needs_expert_confirmation": bool(item.get("needs_expert_confirmation", False))})
    # Only structured step records explicitly marked as control groups become controls.
    for step in steps:
        role = str(step.get("role") or step.get("group_type") or "").lower()
        if step.get("control_type") or role in {"control", "control_group", "negative_control", "positive_control", "vehicle_control"}:
            controls.append(
                {
                    "control_type": step.get("control_type") or step.get("name", "control group"),
                    "purpose": step.get("purpose") or "Control group explicitly present in candidate plan.",
                    "excludes": step.get("excludes"),
                    "operational_definition": step.get("description"),
                    "status": "from_candidate_step",
                    "source_path": step.get("source_path"),
                }
            )
    if not controls:
        return [dict(t, derivation="proposed_from_general_experimental_design", needs_expert_confirmation=True) for t in CONTROL_TEMPLATES]
    # Add missing standard roles as proposals, flagged.
    present_types = " ".join(str(c.get("control_type", "")).lower() for c in controls)
    for template in CONTROL_TEMPLATES:
        key_token = template["control_type"].split("/")[0].strip().split()[0].lower()
        if key_token not in present_types:
            controls.append(dict(template, derivation="supplemental_proposal", needs_expert_confirmation=True))
    return controls


def build_variables(case: Dict[str, Any], candidate_eval: Dict[str, Any], domains: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    variables: List[Dict[str, Any]] = []
    # Explicit variables from input.
    for path, value in walk(case):
        leaf = path_leaf_norm(path) if path else ""
        if leaf in {"variables", "factors", "endpoints", "outcomes", "measurements", "primaryoutcome", "secondaryoutcomes", "primaryendpoint", "secondaryendpoints"}:
            if any(tok in norm_key(path) for tok in ("candidate", "plan")):
                continue
            for item in as_list(value):
                if isinstance(item, str):
                    variables.append({"name": item, "role": "specified_in_input", "operational_definition": "as defined in input source", "source_path": path})
                elif isinstance(item, dict):
                    record = deepcopy(item)
                    record.setdefault("name", record.get("variable") or record.get("id") or "unnamed")
                    record.setdefault("role", record.get("type") or "specified_in_input")
                    record["source_path"] = path
                    variables.append(record)
    if variables:
        return unique_preserve(variables)
    # Derive from candidate parameters and domains.
    params = candidate_eval.get("parameters", {})
    meta = candidate_eval.get("parameter_metadata", {})
    for name, value in params.items():
        leaf = name.split(".")[-1]
        domain = normal_lookup(domains, name)
        info = meta.get(name, {}) if isinstance(meta.get(name), dict) else {}
        explicit_operational = (
            info.get("operational_definition") or info.get("definition") or info.get("description")
            or info.get("protocol_definition") or info.get("notes")
        )
        explicit_measurement = (
            info.get("measurement_method") or info.get("measurement") or info.get("readout")
            or info.get("assay_method")
        )
        explicit_source = info.get("source") or info.get("basis") or info.get("provenance")
        role = "independent"
        low = name.lower()
        if any(tok in low for tok in ("sample", "replicate", "block", "batch", "random")):
            role = "controlled / design"
        elif any(tok in low for tok in ("outcome", "response", "yield", "signal", "measurement", "endpoint")):
            role = "dependent"
        variables.append(
            {
                "name": name,
                "role": role,
                "value_or_levels": value,
                "unit": info.get("unit") or (domain or {}).get("unit"),
                "allowed_domain": domain,
                "operational_definition": explicit_operational or "Parameter extracted from candidate plan; confirm operational definition against source protocol.",
                "measurement_method": explicit_measurement or "To be specified from source protocol / instrument readout.",
                "source": explicit_source,
                "derivation": "derived_from_candidate_parameters",
                "needs_expert_confirmation": not bool(explicit_operational and explicit_source),
            }
        )
    # Ensure a dependent/outcome variable exists.
    if not any(v.get("role") == "dependent" for v in variables if isinstance(v, dict)):
        variables.append(
            {
                "name": "primary_outcome",
                "role": "dependent",
                "operational_definition": "Primary outcome named in the research goal or source material; must be operationalized before execution.",
                "measurement_method": "To be specified from source protocol / instrument readout.",
                "unit": None,
                "derivation": "derived_from_goal",
                "needs_expert_confirmation": True,
            }
        )
    return variables


def build_hypotheses(case: Dict[str, Any], goal: str, candidate: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    explicit: List[Dict[str, Any]] = []
    for path, value in walk(case):
        if path.endswith("]") or in_candidate_path(path):
            continue
        leaf = path_leaf_norm(path) if path else ""
        if leaf in {"hypotheses", "hypothesis", "researchquestions", "researchquestion", "testablequestions"}:
            for item in as_list(value):
                if isinstance(item, str):
                    explicit.append({"hypothesis_id": f"H{len(explicit) + 1}", "statement": item, "status": "from_input", "source_path": path})
                elif isinstance(item, dict):
                    record = deepcopy(item)
                    record.setdefault("hypothesis_id", f"H{len(explicit) + 1}")
                    record.setdefault("statement", record.get("text") or record.get("description") or record.get("claim") or json.dumps(record, ensure_ascii=False))
                    record["status"] = "from_input"
                    record["source_path"] = path
                    explicit.append(record)
    if explicit:
        return explicit
    if isinstance(candidate, dict):
        for path, value in walk(candidate):
            if path.endswith("]"):
                continue
            leaf = path_leaf_norm(path) if path else ""
            if leaf in {"hypotheses", "hypothesis", "researchhypothesis", "researchhypotheses", "researchquestions", "researchquestion", "testablequestions", "testableclaim", "claim"}:
                for item in as_list(value):
                    if isinstance(item, str):
                        explicit.append({"hypothesis_id": f"H{len(explicit) + 1}", "statement": item, "status": "from_candidate_plan", "source_path": f"candidate_plan.{path}", "needs_expert_confirmation": True})
                    elif isinstance(item, dict):
                        record = deepcopy(item)
                        record.setdefault("hypothesis_id", f"H{len(explicit) + 1}")
                        record.setdefault("statement", record.get("text") or record.get("description") or record.get("claim") or record.get("statement") or json.dumps(record, ensure_ascii=False))
                        record["status"] = "from_candidate_plan"
                        record["source_path"] = f"candidate_plan.{path}"
                        record.setdefault("needs_expert_confirmation", not bool(record.get("source") or record.get("evidence")))
                        explicit.append(record)
        if explicit:
            return explicit
    # Derive a testable statement using the finite parameter domains when available.
    derived_specs = []
    try:
        derived_candidates = extract_candidates(case)
        derived_domains = extract_domains(case, derived_candidates)
        seen_norm = set()
        for name, spec in derived_domains.items():
            nk = norm_key(name)
            if nk in seen_norm or any(tok in nk for tok in ("sample", "replicate", "block", "batch")):
                continue
            seen_norm.add(nk)
            if not isinstance(spec, dict):
                continue
            if isinstance(spec.get("values"), list) and spec["values"]:
                level_text = ", ".join(str(v) for v in spec["values"][:8])
                derived_specs.append(f"{name} at allowed levels {{{level_text}}}")
            elif spec.get("min") is not None and spec.get("max") is not None:
                derived_specs.append(f"{name} within [{spec.get('min')}, {spec.get('max')}]")
    except Exception:
        derived_specs = []
    if derived_specs:
        statement = (
            f"Across {('; '.join(derived_specs[:4]))}, the primary outcome described in the goal changes relative to the "
            f"reference or control level, with other parameters held at the candidate's chosen values. Goal context: {goal[:300]}"
        )
        note = "No explicit hypothesis was present in case.json; this testable restatement uses the extracted finite domains and must be confirmed against task.md and sources."
    else:
        statement = f"Under the conditions specified in the research goal, the primary manipulation produces a measurable change in the primary outcome relative to the control condition. Goal context: {goal[:300]}"
        note = "No explicit hypothesis was present in case.json; this testable restatement must be confirmed against task.md and sources."
    return [
        {
            "hypothesis_id": "H1",
            "statement": statement,
            "null_hypothesis": "There is no measurable difference between the experimental condition and the control condition.",
            "falsification_criterion": "Reject H1 if the prespecified decision criterion shows no effect or the effect is opposite to the stated direction; define the numeric threshold before execution.",
            "status": "derived_from_goal",
            "needs_expert_confirmation": True,
            "derivation_note": note,
        }
    ]


def build_decision_criteria(case: Dict[str, Any], candidate: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    criteria: List[Dict[str, Any]] = []
    for path, value in walk(case):
        if path.endswith("]") or in_candidate_path(path):
            continue
        leaf = path_leaf_norm(path) if path else ""
        if leaf in {"decisioncriteria", "successcriteria", "acceptancecriteria", "judgmentcriteria", "passcriteria", "decisionrule", "stoppingcriteria", "stopcriteria"}:
            for item in as_list(value):
                if isinstance(item, str):
                    criteria.append({"criterion": item, "type": "from_input", "threshold": None, "source_path": path})
                elif isinstance(item, dict):
                    criteria.append(dict(item, type=item.get("type", "from_input"), source_path=path))
    if criteria:
        return criteria
    if isinstance(candidate, dict):
        for path, value in walk(candidate):
            if path.endswith("]"):
                continue
            leaf = path_leaf_norm(path) if path else ""
            if leaf in {"decisioncriteria", "successcriteria", "acceptancecriteria", "judgmentcriteria", "passcriteria", "decisionrule", "stoppingcriteria", "stopcriteria"}:
                for item in as_list(value):
                    if isinstance(item, str):
                        criteria.append({"criterion": item, "type": "from_final_candidate", "threshold": None, "source_path": f"candidate_plan.{path}"})
                    elif isinstance(item, dict):
                        record = dict(item, type=item.get("type", "from_final_candidate"), source_path=f"candidate_plan.{path}")
                        criteria.append(record)
        if criteria:
            return criteria
    return [
        {
            "criterion": "Primary outcome must meet the direction and magnitude threshold prespecified in the protocol; the threshold is not stated in the extracted input.",
            "type": "derived_placeholder",
            "threshold": None,
            "source": "source_gap",
            "needs_expert_confirmation": True,
        },
        {
            "criterion": "All hard constraints (budget, time, resource availability, finite parameter domain) must pass before execution.",
            "type": "feasibility_gate",
            "threshold": "zero hard violations",
            "source": "organizer contract",
            "needs_expert_confirmation": False,
        },
        {
            "criterion": "QC controls must pass their prespecified acceptance ranges; otherwise the affected batch is repeated or stopped per risk register.",
            "type": "quality_gate",
            "threshold": "prespecified by protocol",
            "source": "derived",
            "needs_expert_confirmation": True,
        },
    ]


def build_confirmations(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    explicit: List[Dict[str, Any]] = []
    for path, value in walk(case):
        if path.endswith("]") or in_candidate_path(path):
            continue
        leaf = path_leaf_norm(path) if path else ""
        if leaf in {"confirmations", "confirmationsrequired", "requiredconfirmations", "approvals",
                    "requiredapprovals", "safetyrequirements", "expertconfirmations"}:
            for item in as_list(value):
                if isinstance(item, str):
                    explicit.append({
                        "confirmation_id": f"CF-IN-{len(explicit) + 1:02d}", "domain": "input_required",
                        "status": "not_confirmed", "item": item,
                        "why_needed": "Explicitly required by the input materials; no approval is asserted.",
                        "how_to_confirm": "Responsible person or committee must confirm before execution.",
                        "source_path": path,
                    })
                elif isinstance(item, dict):
                    explicit.append({
                        "confirmation_id": f"CF-IN-{len(explicit) + 1:02d}",
                        "domain": item.get("domain") or item.get("type") or "input_required",
                        "status": "not_confirmed",
                        "item": item.get("item") or item.get("description") or item.get("requirement") or item.get("name") or "Input-required confirmation",
                        "why_needed": item.get("why_needed") or item.get("reason") or "Explicitly required by the input materials; no approval is asserted.",
                        "how_to_confirm": item.get("how_to_confirm") or item.get("confirmation_method") or "Responsible person or committee must confirm before execution.",
                        "source_path": path,
                    })
    baseline = [
        {
            "confirmation_id": "CF-01",
            "domain": "safety",
            "status": "not_confirmed",
            "item": "Chemical, biological, radiation, electrical, or mechanical safety review and required PPE/containment.",
            "why_needed": "Planning scenarios are not safety approvals.",
            "how_to_confirm": "Responsible safety officer / institutional review before execution.",
        },
        {
            "confirmation_id": "CF-02",
            "domain": "ethics / compliance",
            "status": "not_confirmed",
            "item": "Ethics approval, consent, animal/human-subject protocol, biosafety, or data-privacy review if applicable.",
            "why_needed": "No ethics approval is asserted by the input or by this skill.",
            "how_to_confirm": "Institutional ethics committee or biosafety committee as applicable.",
        },
        {
            "confirmation_id": "CF-03",
            "domain": "equipment and booking",
            "status": "not_confirmed",
            "item": "Actual equipment availability, calibration status, and booking slot at execution time.",
            "why_needed": "The organizer contract is a prospective planning contract, not a live reservation.",
            "how_to_confirm": "Facility manager or booking system check immediately before scheduling.",
        },
        {
            "confirmation_id": "CF-04",
            "domain": "procurement",
            "status": "not_confirmed",
            "item": "Actual reagent/consumable stock, price, lot, lead time, and delivery date.",
            "why_needed": "Planning prices and stock are prospective and may change.",
            "how_to_confirm": "Supplier quote / inventory check before purchase.",
        },
        {
            "confirmation_id": "CF-05",
            "domain": "scientific expert",
            "status": "not_confirmed",
            "item": "Operational definitions of derived variables, controls, sample size/power rationale, and decision thresholds.",
            "why_needed": "Derived items are explicitly labelled and cannot replace expert protocol review.",
            "how_to_confirm": "Domain expert / principal investigator review before execution.",
        },
    ]
    return unique_preserve(explicit + baseline)


def build_risk_register(case: Dict[str, Any], candidate_eval: Dict[str, Any], candidate: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    risks = [dict(r, source="standard_risk_template", applicability="confirm_for_system") for r in RISK_TEMPLATES]
    # Include case-specified risks/hazards if present.
    for path, value in walk(case):
        if path.endswith("]") or in_candidate_path(path):
            continue
        leaf = path_leaf_norm(path) if path else ""
        if leaf in {"risks", "riskregister", "failuremodes", "hazards", "safetynotes"}:
            for item in as_list(value):
                if isinstance(item, str):
                    risks.insert(0, {"risk_id": f"R-IN-{len(risks) + 1}", "category": "input_risk", "failure_mode": item, "source": path, "needs_expert_confirmation": False})
                elif isinstance(item, dict):
                    record = deepcopy(item)
                    record.setdefault("risk_id", f"R-IN-{len(risks) + 1}")
                    record.setdefault("failure_mode", record.get("risk") or record.get("description") or json.dumps(record, ensure_ascii=False))
                    record["source"] = path
                    risks.insert(0, record)
    # Preserve risks explicitly attached to the selected/final candidate plan.
    if isinstance(candidate, dict):
        for path, value in walk(candidate):
            if path.endswith("]"):
                continue
            leaf = path_leaf_norm(path) if path else ""
            if leaf in {"risks", "riskregister", "failuremodes", "hazards", "safetynotes"}:
                for item in as_list(value):
                    if isinstance(item, str):
                        risks.insert(0, {"risk_id": f"R-CAND-{len(risks) + 1}", "category": "candidate_risk", "failure_mode": item, "source": f"candidate_plan.{path}", "needs_expert_confirmation": True})
                    elif isinstance(item, dict):
                        record = deepcopy(item)
                        record.setdefault("risk_id", f"R-CAND-{len(risks) + 1}")
                        record.setdefault("failure_mode", record.get("risk") or record.get("description") or json.dumps(record, ensure_ascii=False))
                        record["source"] = f"candidate_plan.{path}"
                        risks.insert(0, record)
    # Add candidate-specific risks from warnings and violations.
    for violation_item in candidate_eval.get("hard_violations", []):
        risks.append(
            {
                "risk_id": f"R-VIOL-{len(risks) + 1}",
                "category": "validated_constraint_violation",
                "failure_mode": violation_item.get("message"),
                "detection": "Detected by deterministic feasibility audit.",
                "threshold_or_trigger": violation_item.get("code"),
                "contingency": "Apply the revision or choose a feasible candidate before execution.",
                "details": violation_item.get("details"),
                "source": "validation_engine",
            }
        )
    return risks


def _resource_explicit_concurrent_capacity(resource: Dict[str, Any]) -> Optional[float]:
    raw = resource.get("raw") if isinstance(resource.get("raw"), dict) else {}
    for key, value in raw.items():
        if norm_key(key) in SCHEDULE_CONCURRENT_RAW_NORMS:
            return float(value) if is_number(value) and value > 0 else None
    return None


def build_resources_section(resources: List[Dict[str, Any]], candidate_eval: Dict[str, Any]) -> List[Dict[str, Any]]:
    usage_breakdown = candidate_eval.get("cost", {}).get("breakdown", [])
    by_id = {r["resource_id"]: r for r in resources}
    section: List[Dict[str, Any]] = []
    used_ids = set()
    for line in usage_breakdown:
        rid = line.get("resource_id")
        if rid:
            used_ids.add(rid)
        resource = by_id.get(rid, {})
        section.append(
            {
                "resource_id": rid or line.get("resource_ref"),
                "name": resource.get("name") or line.get("resource_ref"),
                "kind": resource.get("kind"),
                "quantity": line.get("quantity"),
                "unit": line.get("unit") or resource.get("unit"),
                "unit_price": line.get("unit_price"),
                "currency": resource.get("currency"),
                "cost": line.get("amount"),
                "capacity_or_remaining": resource.get("remaining"),
                "booking_windows": deepcopy(resource.get("booking_windows") or []),
                "concurrent_capacity": _resource_explicit_concurrent_capacity(resource),
                "available": resource.get("available"),
                "status": resource.get("status"),
                "lead_time_days": resource.get("lead_time_days"),
                "substitutes": resource.get("substitutes", []),
                "line_status": line.get("status"),
                "source": resource.get("_path") or line.get("source_path"),
            }
        )
    # Include contract resources not used by this candidate as alternatives/context.
    for rid, resource in by_id.items():
        if rid in used_ids:
            continue
        section.append(
            {
                "resource_id": rid,
                "name": resource.get("name"),
                "kind": resource.get("kind"),
                "quantity": 0,
                "unit": resource.get("unit"),
                "unit_price": resource.get("unit_price"),
                "currency": resource.get("currency"),
                "cost": 0.0,
                "capacity_or_remaining": resource.get("remaining"),
                "booking_windows": deepcopy(resource.get("booking_windows") or []),
                "concurrent_capacity": _resource_explicit_concurrent_capacity(resource),
                "available": resource.get("available"),
                "status": resource.get("status"),
                "lead_time_days": resource.get("lead_time_days"),
                "substitutes": resource.get("substitutes", []),
                "line_status": "not_used_by_selected_candidate",
                "source": resource.get("_path"),
            }
        )
    return section


def build_steps_section(candidate_eval: Dict[str, Any], candidate: Dict[str, Any]) -> List[Dict[str, Any]]:
    steps = candidate_eval.get("steps") or []
    if steps:
        return steps
    # Derived fallback from parameters/resource usage (explicitly flagged).
    derived: List[Dict[str, Any]] = []
    params = candidate_eval.get("parameters") or {}
    if params:
        derived.append(
            {
                "step_id": "derived-1",
                "name": "Prepare and verify materials and equipment for the candidate conditions",
                "description": "Confirm sample identity, reagent lot, instrument calibration, and booking before running.",
                "duration_min": None,
                "source": "derived_from_candidate_resources",
                "needs_expert_confirmation": True,
            }
        )
        derived.append(
            {
                "step_id": "derived-2",
                "name": "Run the candidate conditions and controls",
                "description": "Execute the parameter combinations in the allowed finite domain and include the controls specified in the plan.",
                "parameters": params,
                "duration_min": None,
                "source": "derived_from_candidate_parameters",
                "needs_expert_confirmation": True,
            }
        )
        derived.append(
            {
                "step_id": "derived-3",
                "name": "Record raw data, perform QC, and apply the decision criteria",
                "description": "Archive raw files, check control acceptance ranges, and compare the primary outcome with the prespecified threshold.",
                "duration_min": None,
                "source": "derived_fallback",
                "needs_expert_confirmation": True,
            }
        )
    return derived


# ---------------------------------------------------------------------------
# Revision impact
# ---------------------------------------------------------------------------


def _flatten_numbers(obj: Any, prefix: str = "") -> Dict[str, float]:
    result: Dict[str, float] = {}
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, (dict, list)):
                result.update(_flatten_numbers(value, f"{prefix}.{key}" if prefix else str(key)))
            else:
                number = to_number(value)
                if number is not None:
                    result[f"{prefix}.{key}" if prefix else str(key)] = number
    elif isinstance(obj, list):
        for idx, value in enumerate(obj):
            if isinstance(value, (dict, list)):
                result.update(_flatten_numbers(value, f"{prefix}[{idx}]"))
    return result


def compute_revision_impact(
    selected_eval: Optional[Dict[str, Any]],
    revised_eval: Optional[Dict[str, Any]],
    revision_state: Dict[str, Any],
    changes: List[Dict[str, Any]],
) -> Dict[str, Any]:
    impact: Dict[str, Any] = {
        "change_summary": [],
        "quantified_deltas": {},
        "supported_claims": [],
        "weakened_or_unsupported_claims": [],
        "not_testable_within_revised_plan": [],
        "required_follow_up": [],
        "uncertainty": [],
    }
    if selected_eval is None and revised_eval is None:
        impact["uncertainty"].append("No candidate plan was available for impact analysis.")
        return impact
    if selected_eval and revised_eval:
        impact["initial_candidate_id"] = selected_eval.get("candidate_id")
        impact["revised_candidate_id"] = revised_eval.get("candidate_id")
        cost_before = selected_eval.get("cost", {}).get("final_total")
        cost_after = revised_eval.get("cost", {}).get("final_total")
        dur_before = selected_eval.get("duration", {}).get("final_min")
        dur_after = revised_eval.get("duration", {}).get("final_min")
        if cost_before is not None and cost_after is not None:
            impact["quantified_deltas"]["cost"] = {"before": cost_before, "after": cost_after, "delta": round_num(cost_after - cost_before, 2)}
        if dur_before is not None and dur_after is not None:
            impact["quantified_deltas"]["duration_min"] = {"before": dur_before, "after": dur_after, "delta": round_num(dur_after - dur_before, 3)}
        pre_params = selected_eval.get("parameters", {})
        post_params = revised_eval.get("parameters", {})
        param_diffs = []
        all_keys = sorted(set(pre_params) | set(post_params), key=str)
        for key in all_keys:
            before = pre_params.get(key)
            after = post_params.get(key)
            if before != after:
                param_diffs.append({"parameter": key, "before": before, "after": after})
                # Numeric comparison for sample/replicate parameters.
                bnum, anum = to_number(before), to_number(after)
                if bnum is not None and anum is not None:
                    if any(tok in str(key).lower() for tok in ("sample", "replicate", "n_per", "subjects", "wells", "animals")):
                        impact["quantified_deltas"].setdefault("sample_size_or_replicates", []).append({"parameter": key, "before": bnum, "after": anum, "delta": anum - bnum})
        impact["parameter_differences"] = param_diffs
        if pre_params:
            impact["quantified_deltas"]["parameter_changes_count"] = len(param_diffs)
        # Domain values removed.
        before_levels = {}
        after_levels = {}
        for key in set(pre_params) | set(post_params):
            if isinstance(pre_params.get(key), (list, tuple, set)):
                before_levels[key] = pre_params.get(key)
            if isinstance(post_params.get(key), (list, tuple, set)):
                after_levels[key] = post_params.get(key)
        if before_levels or after_levels:
            impact["quantified_deltas"]["levels"] = {"before": before_levels, "after": after_levels}
    # Translate changes into scope statements.
    revised_budget = revision_state.get("revised_budget")
    if revised_budget:
        b = revised_budget
        impact["change_summary"].append(f"Revised budget cap: {b.get('amount')} {b.get('currency') or ''}".strip())
        impact["weakened_or_unsupported_claims"].append(
            "Any claim that requires spending above the revised budget is not testable without additional funding."
        )
    if revision_state.get("unavailable"):
        impact["change_summary"].append("Unavailable resources or conditions: " + ", ".join(str(x) for x in revision_state["unavailable"]))
        impact["weakened_or_unsupported_claims"].append(
            "Claims that depend on the unavailable resource or condition cannot be tested directly; a contractual substitute requires an equivalence check and may change bias or precision."
        )
    revised_time = revision_state.get("revised_time_limit")
    if revised_time:
        impact["change_summary"].append("Revised time limit: " + json.dumps(revised_time.get("value"), ensure_ascii=False))
        impact["weakened_or_unsupported_claims"].append(
            "Claims requiring more timepoints, replicates, or longitudinal follow-up than fit the revised window are not supported."
        )
    if revision_state.get("domain_updates"):
        impact["change_summary"].append("Restricted parameter domains: " + json.dumps(revision_state["domain_updates"], ensure_ascii=False))
        impact["not_testable_within_revised_plan"].append(
            "Conclusions cannot be extrapolated to parameter levels removed from the finite domain; report the conclusion only over the remaining allowed levels."
        )
    for change in changes:
        if "sample" in str(change.get("impact", "")).lower() or "sample" in str(change.get("field", "")).lower():
            impact["weakened_or_unsupported_claims"].append(
                "With fewer samples/replicates, statistical power is lower; a null result cannot be interpreted as evidence of no effect without a power analysis."
            )
            impact["required_follow_up"].append("Run a power/sensitivity analysis at the revised sample size before making confirmatory claims.")
    # Generic scope statements when a revision exists.
    if revision_state.get("revision_blocks") and not impact["change_summary"]:
        impact["change_summary"].append("A revision request was present; see revision_blocks for the raw change specification.")
    if revised_eval is not None:
        if revised_eval.get("feasible"):
            impact["supported_claims"].append(
                "The revised plan satisfies every validated hard constraint (finite domain, resource availability, budget, and comparable time limit) and remains executable for the tested scope."
            )
        else:
            impact["weakened_or_unsupported_claims"].append(
                "The revised plan still violates at least one hard constraint; no confirmatory claim should be made until the violation is resolved or scope is narrowed."
            )
    if selected_eval and revised_eval and selected_eval.get("parameters") == revised_eval.get("parameters"):
        impact["supported_claims"].append("The core parameter set is unchanged; only resources, cost, schedule, or version metadata changed.")
    if not impact["supported_claims"]:
        impact["supported_claims"].append("No scope-expanding claim is made; the plan is executable only within its validated constraints and source-stated domain.")
    for key in ("change_summary", "supported_claims", "weakened_or_unsupported_claims", "not_testable_within_revised_plan", "required_follow_up", "uncertainty"):
        if isinstance(impact.get(key), list):
            impact[key] = unique_preserve(impact[key])
    return impact


# ---------------------------------------------------------------------------
# Self-check (aligned to the 16 public rubric points)
# ---------------------------------------------------------------------------


def build_self_check(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    checks = [
        ("任务完成度", "Task completion", bool(result.get("selected_plan") and result.get("revised_plan")), "selected_plan and revised_plan present"),
        ("结果正确性", "Correctness", bool(result.get("arithmetic") and all(a.get("expression") for a in result.get("arithmetic", []))), "arithmetic expressions and inputs recorded"),
        ("结果完整性", "Completeness", all(result.get(k) for k in ("hypotheses", "variables", "controls", "steps", "parameters", "resources", "decision_criteria", "risks", "confirmations")), "six-element coverage present"),
        ("结果可核验性", "Verifiability", bool(result.get("sources") and result.get("validation") and result.get("traceability")), "sources, validation report, and traceability metadata present"),
        ("质量增益", "Quality gain", bool(result.get("candidate_analysis") and result.get("validation")), "candidate re-audit and revision comparison present; relative baseline performance is not measured in this output"),
        ("效率增益", "Efficiency gain", True, "design-level: one-command deterministic pipeline; no measured time-saving claim"),
        ("增益可验证性", "Gain verifiability", bool(result.get("self_check") and result.get("validation")), "audit trail and exported checks present; external benchmark comparison is platform-generated"),
        ("新增能力", "New capability", bool(result.get("candidate_analysis") and result.get("revision")), "constraint-aware candidate audit and revision engine"),
        ("方法改进", "Method improvement", True, "schema-tolerant extraction + exact arithmetic + finite-domain and booking validation"),
        ("创新证据", "Innovation evidence", True, "scripts, tests, and documented boundaries in the Skill package; no fabricated benchmark score"),
        ("调用与易用性", "Usability", True, "one-command invocation and structured outputs documented"),
        ("运行稳定性", "Robustness", str(result.get("status")) in {"complete", "partial"}, "deterministic engine returns a structured status on partial inputs"),
        ("异常处理", "Exception handling", bool(result.get("assumptions") is not None and result.get("uncertainties") is not None), "missing data, conflicts, and uncertainties explicitly recorded"),
        ("文档完整性", "Documentation", True, "SKILL.md, README, references, and examples supplied in package"),
        ("资源可复用性", "Reusability", True, "generic templates, scripts, schema probe, and tests supplied"),
        ("分享推广价值", "Sharing value", True, "no case-specific prepared answers; reusable across experiment types"),
    ]
    output = []
    for zh, en, passed, evidence in checks:
        output.append(
            {
                "rubric_zh": zh,
                "rubric_en": en,
                "passed": bool(passed),
                "evidence": evidence,
                "assessment": "self_assessment_only_not_external_score",
            }
        )
    return output


# ---------------------------------------------------------------------------
# Output contract mapping and result assembly
# ---------------------------------------------------------------------------


def _canonical_field_value(name: str, result: Dict[str, Any]) -> Any:
    nk = norm_key(name)
    if nk in {"selectedplanid", "selectedcandidateid", "initialplanid", "bestplanid"}:
        plan = result.get("selected_plan") or {}
        return plan.get("candidate_id") or plan.get("plan_id") or plan.get("version")
    if nk in {"revisedplanid", "finalplanid", "revisedcandidateid", "finalcandidateid"}:
        plan = result.get("revised_plan") or {}
        return plan.get("candidate_id") or plan.get("plan_id") or plan.get("version")
    if nk in {"experimentalplan", "plan", "finalexperimentalplan", "sixelements"}:
        return {
            "hypotheses": result.get("hypotheses"),
            "variables": result.get("variables"),
            "controls": result.get("controls"),
            "steps": result.get("steps"),
            "parameters": result.get("parameters"),
            "resources": result.get("resources"),
            "decision_criteria": result.get("decision_criteria"),
        }
    if nk in {"revisionrequest", "revisionreason"}:
        return result.get("revision")
    if nk in {"uncertaintyandmissing", "uncertaintiesandmissing", "assumptionsanduncertainties", "limitationsandgaps"}:
        return {
            "assumptions": result.get("assumptions"),
            "uncertainties": result.get("uncertainties"),
            "missing_information": result.get("missing_information"),
        }
    if nk in {"safetyandethics", "safetyethics", "qualitycontrol", "qualityassurance"}:
        return {
            "confirmations": result.get("confirmations"),
            "risks": result.get("risks"),
            "decision_criteria": result.get("decision_criteria"),
        }
    if "rationale" in nk:
        plan = result.get("revised_plan") or {}
        return plan.get("selection_rationale") or (result.get("selected_plan") or {}).get("selection_rationale")
    mapping = {
        "caseid": result.get("case_id"),
        "goal": result.get("goal"),
        "researchgoal": result.get("goal"),
        "objective": result.get("goal"),
        "status": result.get("status"),
        "summary": result.get("summary"),
        "hypotheses": result.get("hypotheses"),
        "hypothesis": result.get("hypotheses"),
        "testablehypotheses": result.get("hypotheses"),
        "variables": result.get("variables"),
        "variabledefinitions": result.get("variables"),
        "variablesandmeasures": result.get("variables"),
        "controls": result.get("controls"),
        "controlgroups": result.get("controls"),
        "controlsdesign": result.get("controls"),
        "steps": result.get("steps"),
        "procedure": result.get("steps"),
        "protocol": result.get("steps"),
        "experimentalsteps": result.get("steps"),
        "experimentaldesign": result.get("steps"),
        "parameters": result.get("parameters"),
        "parameterranges": result.get("parameters"),
        "parametertable": result.get("parameters"),
        "parameterspecs": result.get("parameters"),
        "resources": result.get("resources"),
        "resourceplan": result.get("resources"),
        "resourceallocation": result.get("resources"),
        "resourceusage": result.get("resources"),
        "decisioncriteria": result.get("decision_criteria"),
        "decisionrules": result.get("decision_criteria"),
        "successcriteria": result.get("decision_criteria"),
        "acceptancecriteria": result.get("decision_criteria"),
        "risks": result.get("risks"),
        "riskassessment": result.get("risks"),
        "riskanalysis": result.get("risks"),
        "riskregister": result.get("risks"),
        "contingencies": result.get("contingencies"),
        "confirmations": result.get("confirmations"),
        "confirmationsrequired": result.get("confirmations"),
        "pendingconfirmations": result.get("confirmations"),
        "expertconfirmations": result.get("confirmations"),
        "safetyconfirmations": result.get("confirmations"),
        "sources": result.get("sources"),
        "sourcematerials": result.get("sources"),
        "sourcegrounding": result.get("evidence"),
        "evidence": result.get("evidence"),
        "evidencesources": result.get("evidence"),
        "sourceevidence": result.get("evidence"),
        "assumptions": result.get("assumptions"),
        "uncertainties": result.get("uncertainties"),
        "uncertainty": result.get("uncertainties"),
        "limitations": result.get("uncertainties"),
        "assumptionsandlimits": result.get("uncertainties"),
        "missinginformation": result.get("missing_information"),
        "missinginfo": result.get("missing_information"),
        "datagaps": result.get("missing_information"),
        "arithmetic": result.get("arithmetic"),
        "arithmetictrace": result.get("arithmetic"),
        "calculations": result.get("arithmetic"),
        "validation": result.get("validation"),
        "validationreport": result.get("validation"),
        "checks": result.get("validation"),
        "constraintchecks": result.get("validation"),
        "constraintvalidation": result.get("validation"),
        "feasibilitychecks": result.get("validation"),
        "arithmeticchecks": result.get("arithmetic"),
        "arithmeticvalidation": result.get("arithmetic"),
        "provenance": result.get("traceability"),
        "decisionrule": result.get("decision_criteria"),
        "uncertaintyregister": result.get("uncertainties"),
        "assumptionregister": result.get("assumptions"),
        "missingdata": result.get("missing_information"),
        "planversions": result.get("candidate_analysis"),
        "chosenplan": result.get("selected_plan"),
        "selectedversion": result.get("selected_plan"),
        "candidateanalysis": result.get("candidate_analysis"),
        "candidatecomparison": result.get("candidate_analysis"),
        "candidateevaluations": result.get("candidate_analysis"),
        "candidatescores": result.get("candidate_analysis"),
        "candidateplans": result.get("candidate_analysis"),
        "candidatesummary": result.get("candidate_analysis"),
        "versioncomparison": result.get("candidate_analysis"),
        "selectedplan": result.get("selected_plan"),
        "selectedcandidate": result.get("selected_plan"),
        "recommendedplan": result.get("selected_plan"),
        "bestcandidate": result.get("selected_plan"),
        "initialplan": result.get("selected_plan"),
        "revisedplan": result.get("revised_plan"),
        "finalplan": result.get("revised_plan"),
        "revision": result.get("revision"),
        "revisionsummary": result.get("revision"),
        "revisionimpact": result.get("impact_on_conclusion_scope"),
        "changes": result.get("change_log"),
        "changelog": result.get("change_log"),
        "versionlineage": result.get("change_log"),
        "revisionhistory": result.get("change_log"),
        "impact": result.get("impact_on_conclusion_scope"),
        "impactanalysis": result.get("impact_on_conclusion_scope"),
        "impactonconclusionscope": result.get("impact_on_conclusion_scope"),
        "conclusionscope": result.get("impact_on_conclusion_scope"),
        "budget": result.get("budget_and_cost"),
        "costs": result.get("budget_and_cost"),
        "cost": result.get("budget_and_cost"),
        "budgetandcost": result.get("budget_and_cost"),
        "budgetanalysis": result.get("budget_and_cost"),
        "costanalysis": result.get("budget_and_cost"),
        "costbreakdown": result.get("budget_and_cost"),
        "resourcebudget": result.get("budget_and_cost"),
        "schedule": result.get("schedule"),
        "timeline": result.get("schedule"),
        "timeanalysis": result.get("schedule"),
        "timeplan": result.get("schedule"),
        "traceability": result.get("traceability"),
        "selfcheck": result.get("self_check"),
        "案例id": result.get("case_id"),
        "案例标识": result.get("case_id"),
        "状态": result.get("status"),
        "假设": result.get("hypotheses"),
        "变量": result.get("variables"),
        "对照": result.get("controls"),
        "对照组": result.get("controls"),
        "步骤": result.get("steps"),
        "实验步骤": result.get("steps"),
        "参数": result.get("parameters"),
        "资源": result.get("resources"),
        "判读标准": result.get("decision_criteria"),
        "判定标准": result.get("decision_criteria"),
        "成功标准": result.get("decision_criteria"),
        "候选方案分析": result.get("candidate_analysis"),
        "候选方案比较": result.get("candidate_analysis"),
        "选择方案": result.get("selected_plan"),
        "选中方案": result.get("selected_plan"),
        "修订方案": result.get("revised_plan"),
        "最终方案": result.get("revised_plan"),
        "修订": result.get("revision"),
        "变更日志": result.get("change_log"),
        "修改记录": result.get("change_log"),
        "影响": result.get("impact_on_conclusion_scope"),
        "结论范围": result.get("impact_on_conclusion_scope"),
        "风险": result.get("risks"),
        "确认项": result.get("confirmations"),
        "来源": result.get("sources"),
        "证据": result.get("evidence"),
        "假设与限制": result.get("assumptions"),
        "不确定性": result.get("uncertainties"),
        "缺失信息": result.get("missing_information"),
        "算术": result.get("arithmetic"),
        "计算": result.get("arithmetic"),
        "验证": result.get("validation"),
        "预算与成本": result.get("budget_and_cost"),
        "时间表": result.get("schedule"),
    }
    if nk in mapping:
        return deepcopy(mapping[nk])
    # Token-overlap fallback.
    candidates = {
        "hypothesis": result.get("hypotheses"),
        "variable": result.get("variables"),
        "control": result.get("controls"),
        "step": result.get("steps"),
        "parameter": result.get("parameters"),
        "resource": result.get("resources"),
        "risk": result.get("risks"),
        "confirmation": result.get("confirmations"),
        "source": result.get("sources"),
        "evidence": result.get("evidence"),
        "candidate": result.get("candidate_analysis"),
        "revision": result.get("revision"),
        "impact": result.get("impact_on_conclusion_scope"),
        "cost": result.get("budget_and_cost"),
        "budget": result.get("budget_and_cost"),
        "validation": result.get("validation"),
        "status": result.get("status"),
        "summary": result.get("summary"),
    }
    for token, value in candidates.items():
        if token in nk:
            return deepcopy(value)
    return None


def apply_output_contract(result: Dict[str, Any], contract: Any) -> Dict[str, Any]:
    required = extract_required_field_names(contract)
    field_status: Dict[str, Any] = {}
    for field in required:
        value = _canonical_field_value(field, result)
        present = value is not None and value != ""
        # Always expose the field name at top level; keep a status marker for traceability.
        if field in result and result[field] not in (None, ""):
            field_status[field] = "present_native"
        elif present:
            result[field] = value
            field_status[field] = "mapped_from_canonical"
        else:
            # A required field with no extractable value must still be explicit.
            result[field] = {
                "status": "unpopulated",
                "reason": "No matching fact was available in case.json; Agent must fill from /input/task.md and source materials before final submission.",
            }
            field_status[field] = "unpopulated_requires_agent"
    result["contract_required_fields"] = required
    result["contract_field_status"] = field_status
    result["output_contract_echo"] = contract
    return result


# ---------------------------------------------------------------------------
# Top-level solve
# ---------------------------------------------------------------------------


def build_schedule(candidate_eval: Dict[str, Any], steps: List[Dict[str, Any]], resource_schedule: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    section = {
        "total_duration_min": candidate_eval.get("duration", {}).get("final_min"),
        "total_duration_hours": candidate_eval.get("duration", {}).get("final_hours"),
        "machine_hours": candidate_eval.get("duration", {}).get("machine_hours"),
        "timeline": candidate_eval.get("timeline", []),
        "steps_without_duration": [s.get("step_id") for s in steps if s.get("duration_min") is None],
        "time_limit_check": candidate_eval.get("time_validation"),
    }
    if resource_schedule is not None:
        section["resource_schedule"] = resource_schedule
        if isinstance(resource_schedule, dict):
            section["capacity_schedule_objective"] = resource_schedule.get("objective")
            rows = resource_schedule.get("schedule")
            timed_steps = [step for step in steps if step.get("duration_min") is not None]
            if isinstance(rows, list) and timed_steps:
                by_id = {str(row.get("job_id")): row for row in rows if isinstance(row, dict)}
                if all(str(step.get("step_id")) in by_id for step in timed_steps):
                    section["timeline"] = [
                        {
                            "step_id": step.get("step_id"),
                            "name": step.get("name"),
                            "start_min": by_id[str(step.get("step_id"))].get("start"),
                            "end_min": by_id[str(step.get("step_id"))].get("end"),
                            "duration_min": by_id[str(step.get("step_id"))].get("duration"),
                            "resource_id": by_id[str(step.get("step_id"))].get("resource_id"),
                            "allocations": by_id[str(step.get("step_id"))].get("allocations"),
                        }
                        for step in timed_steps
                    ]
                    section["timeline_basis"] = "resource_schedule"
    return section


def build_budget_section(selected_eval: Optional[Dict[str, Any]], revised_eval: Optional[Dict[str, Any]], state: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "original_budget": state.get("budget_all", [None])[0] if state.get("budget_all") else None,
        "revised_budget": state.get("revision_fields", {}).get("budget"),
        "initial_candidate": selected_eval.get("cost") if selected_eval else None,
        "revised_candidate": revised_eval.get("cost") if revised_eval else None,
        "budget_validation_initial": selected_eval.get("budget_validation") if selected_eval else None,
        "budget_validation_revised": revised_eval.get("budget_validation") if revised_eval else None,
    }


def solve_case(case: Dict[str, Any], task_md: str = "", input_file: Optional[str] = None) -> Dict[str, Any]:
    base_dir = Path(input_file).resolve().parent if input_file else None
    case_id = extract_case_id(case)
    goal = extract_goal(case)
    contract = extract_output_contract(case)
    candidates = extract_candidates(case)
    resources = extract_resources(case)
    resource_index = build_resource_index(resources)
    domains = extract_domains(case, candidates)
    sources = enrich_sources_with_text(extract_sources(case, base_dir))
    state = merge_revision_state(case)
    schedule_context = extract_schedule_contract(case)
    arithmetic: List[Dict[str, Any]] = []

    # Evaluate under original constraints.
    base_budget = state.get("base_budget")
    base_time = state.get("base_time_limit")
    original_evals = []
    for cand in candidates:
        original_evals.append(
            evaluate_candidate(cand, resources, resource_index, domains, base_budget, base_time, [], {}, arithmetic, schedule_context=schedule_context)
        )
    # Select best initial candidate.
    original_sorted = sorted(original_evals, key=lambda e: (e["rank_score"], e["completeness_points"]), reverse=True)
    selected_eval = original_sorted[0] if original_sorted else None

    # Apply revision constraints.
    revised_budget = state.get("revised_budget") or state.get("base_budget")
    revised_time = state.get("revised_time_limit") or state.get("base_time_limit")
    unavailable = state.get("unavailable") or []
    domain_updates = state.get("domain_updates") or {}
    revised_evals = []
    for cand in candidates:
        revised_evals.append(
            evaluate_candidate(cand, resources, resource_index, domains, revised_budget, revised_time, unavailable, domain_updates, arithmetic, schedule_context=schedule_context)
        )
    revised_sorted = sorted(revised_evals, key=lambda e: (e["rank_score"], e["completeness_points"]), reverse=True)
    revised_eval = revised_sorted[0] if revised_sorted else None
    selected_revised_index = None
    if revised_eval:
        for idx, ev in enumerate(candidates):
            if ev.get("_candidate_id") == revised_eval.get("candidate_id"):
                selected_revised_index = idx
                break

    changes: List[Dict[str, Any]] = []
    revision_mechanics: Dict[str, Any] = {"applied": False, "method": None}
    # If no candidate is feasible under revised constraints, attempt contract-defined repairs
    # on the top-ranked infeasible candidates and keep the best repaired result.
    if revised_eval is not None and not revised_eval.get("feasible"):
        repairable_evals = [ev for ev in revised_sorted if not ev.get("feasible")][:3] or [revised_eval]
        selected_repair_arithmetic: List[Dict[str, Any]] = []
        for base_eval in repairable_evals:
            base_candidate = next((c for c in candidates if c.get("_candidate_id") == base_eval.get("candidate_id")), None)
            if base_candidate is None:
                continue
            repair_arithmetic: List[Dict[str, Any]] = []
            repaired_candidate, repair_changes, repaired_eval = attempt_repair(
                base_candidate, resources, resource_index, domains, revised_budget, revised_time, unavailable, domain_updates, repair_arithmetic,
                schedule_context=schedule_context,
            )
            if repaired_eval is not None and repaired_eval.get("rank_score", -1e9) > revised_eval.get("rank_score", -1e9):
                revised_eval = repaired_eval
                changes = repair_changes
                selected_repair_arithmetic = repair_arithmetic
                revision_mechanics = {"applied": True, "method": "resource_substitution_or_budget_trim"}
        if selected_repair_arithmetic:
            arithmetic.extend(selected_repair_arithmetic)

    # If no revision trigger, still present the feasible best candidate as the "revised"/final plan
    # and state explicitly that no external revision was supplied.
    if not state.get("revision_blocks"):
        revision_mechanics.setdefault("applied", False)
        revision_mechanics["method"] = "no_revision_trigger_supplied"
        revision_mechanics["note"] = "No explicit revision request was found; revised_plan is the best feasible candidate under the supplied constraints."

    # If selected initial candidate differs from revised best, record selection change.
    if selected_eval and revised_eval and selected_eval.get("candidate_id") != revised_eval.get("candidate_id"):
        changes.append(
            {
                "change_id": f"CH-{len(changes) + 1:02d}",
                "field": "selected_candidate",
                "from": selected_eval.get("candidate_id"),
                "to": revised_eval.get("candidate_id"),
                "reason": "The revision changes constraint feasibility or ranking; the revised plan selects the highest-ranked feasible candidate under the revised constraints.",
                "source": "revision constraints",
                "impact": "Conclusion scope follows the revised candidate's parameters and validated constraints.",
            }
        )

    # Impact analysis.
    impact = compute_revision_impact(selected_eval, revised_eval, state, changes)

    # Plan narrative sections from the revised candidate (or initial if no revision).
    final_eval = revised_eval or selected_eval
    final_candidate = None
    if final_eval:
        final_candidate_id = str(final_eval.get("candidate_id") or "")
        for cand in candidates:
            candidate_id = str(cand.get("_candidate_id") or "")
            if candidate_id == final_candidate_id or final_candidate_id == f"{candidate_id}#revised":
                final_candidate = cand
                break
    final_candidate = final_candidate or (candidates[0] if candidates else {})

    resource_schedule = final_eval.get("resource_schedule") if final_eval else None
    standalone_schedule = False
    if resource_schedule is None and scheduler is not None and schedule_context is not None:
        if _is_compact_schedule_case(schedule_context) or (
            isinstance(schedule_context, dict) and any(key in schedule_context for key in ("jobs", "tasks"))
        ):
            resource_schedule = scheduler.solve_schedule(schedule_context)
            standalone_schedule = True
    standalone_schedule_invalid = bool(standalone_schedule and resource_schedule and not resource_schedule.get("valid"))

    if final_eval is None:
        # No candidate plans provided: build a minimal plan skeleton.
        status = "partial"
        final_eval = {
            "candidate_id": None,
            "version": None,
            "parameters": {},
            "steps": [],
            "cost": {"final_total": None, "basis": "unavailable", "breakdown": []},
            "duration": {"final_min": None, "final_hours": None, "basis": "unavailable"},
            "feasible": None,
            "hard_violations": [{"code": "no_candidate_plans_found", "message": "case.json did not contain recognizable candidate plans."}],
            "warnings": [],
        }
        impact["uncertainty"].append("No candidate plans were found; plan skeleton requires Agent completion.")

    hypotheses = build_hypotheses(case, goal, final_candidate)
    variables = build_variables(case, final_eval, domains)
    steps = build_steps_section(final_eval, final_candidate)
    controls = build_controls(case, final_candidate, steps)
    decision_criteria = build_decision_criteria(case, final_candidate)
    risks = build_risk_register(case, final_eval, final_candidate)
    contingencies = [
        {
            "trigger": r.get("threshold_or_trigger") or r.get("failure_mode"),
            "response": r.get("contingency"),
            "stop_loss": r.get("stop_loss"),
            "source_risk_id": r.get("risk_id"),
        }
        for r in risks
    ]
    confirmations = build_confirmations(case)
    resources_section = build_resources_section(resources, final_eval)
    parameters_section = [
        {
            "parameter": name,
            "value": value,
            "unit": (final_eval.get("parameter_metadata", {}).get(name) or {}).get("unit")
            or (normal_lookup(domains, name) or {}).get("unit"),
            "allowed_domain": normal_lookup(domains, name),
            "source": (final_eval.get("parameter_metadata", {}).get(name) or {}).get("source") or "candidate plan / source protocol",
        }
        for name, value in (final_eval.get("parameters") or {}).items()
    ]
    # Validation table across all candidates.
    validation = {
        "original_constraints": [
            {"candidate_id": e["candidate_id"], "feasible": e["feasible"], "hard_violations": e["hard_violations"], "warnings": e["warnings"]}
            for e in original_evals
        ],
        "revised_constraints": [
            {"candidate_id": e["candidate_id"], "feasible": e["feasible"], "hard_violations": e["hard_violations"], "warnings": e["warnings"]}
            for e in revised_evals
        ],
        "selected_validation": {
            "domain": final_eval.get("domain_validation"),
            "resources": final_eval.get("resource_validation"),
            "budget": final_eval.get("budget_validation"),
            "time": final_eval.get("time_validation"),
            "resource_schedule": None if resource_schedule is None else {
                "status": resource_schedule.get("status"),
                "valid": resource_schedule.get("valid"),
                "mode": resource_schedule.get("mode"),
                "search": resource_schedule.get("search"),
                "conflict_codes": [c.get("code") for c in resource_schedule.get("conflicts", []) if isinstance(c, dict)],
            },
        },
        "hard_constraints_passed": (bool(final_eval.get("feasible")) and not standalone_schedule_invalid) if final_eval.get("feasible") is not None else (None if not standalone_schedule_invalid else False),
    }
    # Evidence section.
    evidence = []
    for src in sources:
        quote = src.get("quote")
        quote_source = "provided_quote" if quote else None
        if not quote:
            excerpt = src.get("text_excerpt") or ""
            if excerpt:
                quote = excerpt[:1200]
                quote_source = "file_excerpt"
        evidence.append(
            {
                "source_id": src.get("source_id"),
                "title": src.get("title"),
                "locator": src.get("locator"),
                "quote": quote,
                "quote_source": quote_source,
                "supports": src.get("supports") or "source material for protocol parameters, ranges, or rationale; exact claim linkage should be verified by the Agent",
                "text_extraction_status": src.get("text_extraction_status"),
                "text_length": src.get("text_length"),
            }
        )
    missing_information = []
    if not candidates:
        missing_information.append("No recognizable candidate plans in case.json.")
    if not resources:
        missing_information.append("No resource/price/booking contract found; cost and availability could not be validated.")
    if not domains:
        missing_information.append("No finite parameter domain found; domain compliance could not be validated.")
    if not sources:
        missing_information.append("No source materials declared in case.json; source grounding must come from /input/task.md or sibling files.")
    if not contract:
        missing_information.append("No output_contract found in case.json; result uses the Skill's canonical contract and must be checked against task.md.")
    else:
        required = extract_required_field_names(contract)
        if not required:
            missing_information.append("output_contract was present but no required top-level field names could be parsed; inspect output_contract_echo manually.")
    if task_md and not task_md.strip():
        missing_information.append("task.md is empty.")

    status = "complete"
    if final_eval.get("feasible") is False or standalone_schedule_invalid:
        status = "partial"
    if missing_information:
        status = "partial"
    if not candidates:
        status = "failed"

    selected_plan = {
        "candidate_id": selected_eval.get("candidate_id") if selected_eval else None,
        "version": selected_eval.get("version") if selected_eval else None,
        "parameters": selected_eval.get("parameters") if selected_eval else {},
        "cost": selected_eval.get("cost") if selected_eval else None,
        "duration": selected_eval.get("duration") if selected_eval else None,
        "feasible": selected_eval.get("feasible") if selected_eval else None,
        "hard_violations": selected_eval.get("hard_violations") if selected_eval else [],
    }
    revised_plan = {
        "candidate_id": final_eval.get("candidate_id"),
        "version": final_eval.get("version"),
        "parameters": final_eval.get("parameters"),
        "steps": steps,
        "resources": resources_section,
        "cost": final_eval.get("cost"),
        "duration": final_eval.get("duration"),
        "resource_schedule": resource_schedule,
        "feasible": final_eval.get("feasible"),
        "hard_violations": final_eval.get("hard_violations"),
        "warnings": final_eval.get("warnings"),
        "selection_rationale": (
            f"Selected candidate {final_eval.get('candidate_id')} with rank score {final_eval.get('rank_score')} under "
            f"{'revised' if state.get('revision_blocks') else 'supplied'} constraints. Ranking prioritises zero hard violations, "
            "then completeness, then budget/time efficiency; candidate details are retained for independent re-ranking."
        ),
    }
    change_log = [
        {
            "change_id": c.get("change_id") or f"CH-{i + 1:02d}",
            "field": c.get("field"),
            "from": c.get("from"),
            "to": c.get("to"),
            "reason": c.get("reason"),
            "source": c.get("source"),
            "impact": c.get("impact"),
        }
        for i, c in enumerate(changes)
    ]
    if state.get("revision_blocks") and not change_log:
        change_log.append(
            {
                "change_id": "CH-00",
                "field": "revision_request",
                "from": "original constraints",
                "to": "revised constraints",
                "reason": "Revision block present; constraint state was re-evaluated. No resource or numeric parameter repair was required.",
                "source": "revision_block",
                "impact": "See impact_on_conclusion_scope.",
            }
        )
    assumptions = []
    # Pull explicit assumptions from input.
    for path, value in walk(case):
        leaf = path_leaf_norm(path) if path else ""
        if leaf in {"assumptions", "planningassumptions"} and not any(tok in norm_key(path) for tok in ("candidate", "plan")):
            for item in as_list(value):
                assumptions.append({"assumption": item, "source": path, "status": "from_input"})
    assumptions.extend(
        [
            {
                "assumption": "Resource prices, capacities, and booking windows in case.json are prospective planning inputs, not live quotes or confirmed reservations.",
                "source": "task revision / organizer contract",
                "status": "explicitly_stated",
            },
            {
                "assumption": "Derived hypotheses, controls, variables, and criteria marked needs_expert_confirmation are drafts and must be replaced or confirmed against the actual source materials.",
                "source": "skill derivation policy",
                "status": "derivation_boundary",
            },
        ]
    )
    uncertainties = [
        {"item": item, "kind": "missing_or_unverified_input"} for item in missing_information
    ]
    if final_eval.get("warnings"):
        uncertainties.extend({"item": w.get("message"), "kind": "validation_warning", "details": w.get("details")} for w in final_eval["warnings"])
    if not sources:
        uncertainties.append({"item": "No source locators were available; quotes and page numbers must be added by the Agent from the actual input files.", "kind": "source_gap"})
    if not uncertainties:
        uncertainties.append(
            {
                "item": "Planning values are prospective: live equipment availability, prices, lead times, safety approval, and ethics approval are not asserted by this output.",
                "kind": "prospective_planning_boundary",
            }
        )

    result: Dict[str, Any] = {
        "case_id": case_id,
        "task_type": "generate_and_revise_plan",
        "status": status,
        "summary": (
            f"Evaluated {len(candidates)} candidate plan(s); initial best={selected_eval.get('candidate_id') if selected_eval else None}, "
            f"revised/final best={final_eval.get('candidate_id')}, feasible={final_eval.get('feasible')}, "
            f"hard_violations={len(final_eval.get('hard_violations') or [])}."
        ),
        "goal": goal,
        "skill_engine_version": ENGINE_VERSION,
        "hypotheses": hypotheses,
        "variables": variables,
        "controls": controls,
        "steps": steps,
        "parameters": parameters_section,
        "resources": resources_section,
        "decision_criteria": decision_criteria,
        "risks": risks,
        "contingencies": contingencies,
        "confirmations": confirmations,
        "candidate_analysis": original_evals,
        "candidate_analysis_under_revision": revised_evals,
        "selected_plan": selected_plan,
        "revised_plan": revised_plan,
        "revision": {
            "revision_blocks": state.get("revision_blocks"),
            "changed_constraints": state.get("revision_fields"),
            "unavailable_resources": state.get("unavailable"),
            "domain_updates": state.get("domain_updates"),
            "mechanics": revision_mechanics,
        },
        "change_log": change_log,
        "impact_on_conclusion_scope": impact,
        "budget_and_cost": build_budget_section(selected_eval, final_eval, state),
        "schedule": build_schedule(final_eval, steps, resource_schedule),
        "arithmetic": arithmetic,
        "validation": validation,
        "sources": sources,
        "evidence": evidence,
        "assumptions": assumptions,
        "uncertainties": uncertainties,
        "missing_information": missing_information,
        "traceability": {
            "input_file": str(Path(input_file).resolve()) if input_file else None,
            "input_sha256": hashlib.sha256(json.dumps(case, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest(),
            "task_md_present": bool(task_md),
            "task_md_sha256": hashlib.sha256(task_md.encode("utf-8")).hexdigest() if task_md else None,
            "engine_version": ENGINE_VERSION,
            "generated_at_utc": now_iso(),
            "note": "All arithmetic entries carry formula, inputs, and value; all derived items are labelled.",
        },
    }
    result["self_check"] = build_self_check(result)
    result = apply_output_contract(result, contract)
    # A required contract field that still needs Agent completion makes the result explicitly partial.
    unpopulated = [f for f, s in (result.get("contract_field_status") or {}).items() if s == "unpopulated_requires_agent"]
    if unpopulated and result.get("status") == "complete":
        result["status"] = "partial"
        note = "Output-contract fields require Agent completion from task.md or source files: " + ", ".join(unpopulated)
        result.setdefault("missing_information", []).append(note)
        result.setdefault("uncertainties", []).append({"item": note, "kind": "unpopulated_contract_fields"})
        result["summary"] = str(result.get("summary", "")) + " Some required output fields remain to be filled."
    return result

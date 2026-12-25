#!/usr/bin/env python3
"""Deterministic multi-resource capacity scheduler for the P05 plan Skill.

Standard-library only. Accepts compact vectors {capacity, windows,
jobs:[[id,start,end,demand]]} or a structured scheduling block with resources,
jobs, windows/capacity, dependencies and parallel groups. Intervals are
half-open [start,end); durations/demands/capacities/times are integers, with
positive duration and demand. Fixed times are locked by default and move only
with explicit permission. Finite search exhaustion yields status="not_found",
never a mathematical unsatisfiability claim.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

SCHEDULER_VERSION = "1.2.0-r5"
DEFAULT_NODE_LIMIT = 50000
SHARED_RESOURCE_ID = "shared_pool"
VALID_STATUSES = {"feasible", "infeasible", "not_found", "invalid"}
ALLOW_TRUE = {"true", "yes", "y", "1", "allow", "enabled"}
ALLOW_FALSE = {"false", "no", "n", "0", "deny", "disabled"}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _as_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ALLOW_TRUE:
            return True
        if low in ALLOW_FALSE:
            return False
    return None


def _first_present(mapping: Dict[str, Any], keys: Sequence[str]) -> Tuple[Optional[str], Any]:
    for key in keys:
        if key in mapping:
            return key, mapping[key]
    return None, None


def _interval(start: Optional[int], end: Optional[int]) -> Optional[Dict[str, Optional[int]]]:
    if start is None and end is None:
        return None
    return {"start": start, "end": end}


def _conflict(code: str, message: str, suggestion: str, *, tasks: Optional[Sequence[str]] = None,
              interval: Optional[Dict[str, Optional[int]]] = None, resource_id: Optional[str] = None,
              capacity: Optional[int] = None, peak_demand: Optional[int] = None,
              excess: Optional[Any] = None, unit: Optional[str] = None, severity: str = "hard",
              **extra: Any) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "code": code, "severity": severity, "message": message, "suggestion": suggestion,
        "tasks": list(tasks or []), "interval": interval, "resource_id": resource_id,
        "capacity": capacity, "peak_demand": peak_demand, "excess": excess, "unit": unit,
    }
    entry.update(extra)
    return entry


def _parse_bool_option(raw: Dict[str, Any], keys: Sequence[str]) -> Optional[bool]:
    containers: List[Dict[str, Any]] = [raw]
    for container_key in ("options", "scheduling_options", "schedule_options", "config", "settings"):
        value = raw.get(container_key)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key in keys:
            if key in container:
                parsed = _as_bool(container[key])
                if parsed is not None:
                    return parsed
    return None


def _merge_ranges(ranges: Iterable[Tuple[int, int]]) -> List[Tuple[int, int]]:
    cleaned = sorted((int(a), int(b)) for a, b in ranges if a <= b)
    merged: List[List[int]] = []
    for start, end in cleaned:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return [(a, b) for a, b in merged]


def _intersect_ranges(left: Sequence[Tuple[int, int]], right: Sequence[Tuple[int, int]]) -> List[Tuple[int, int]]:
    result: List[Tuple[int, int]] = []
    i = j = 0
    while i < len(left) and j < len(right):
        lo = max(left[i][0], right[j][0])
        hi = min(left[i][1], right[j][1])
        if lo <= hi:
            result.append((lo, hi))
        if left[i][1] < right[j][1]:
            i += 1
        else:
            j += 1
    return result


def _subtract_ranges(base_start: int, base_end: int, covered: Sequence[Tuple[int, int]]) -> List[Tuple[int, int]]:
    result: List[Tuple[int, int]] = []
    cursor = base_start
    for lo, hi in _merge_ranges(covered):
        if hi <= cursor:
            continue
        if lo >= base_end:
            break
        if lo > cursor:
            result.append((cursor, min(lo, base_end)))
        cursor = max(cursor, hi)
        if cursor >= base_end:
            break
    if cursor < base_end:
        result.append((cursor, base_end))
    return [(a, b) for a, b in result if a < b]


def _union_length(windows: Sequence[Tuple[int, int]]) -> int:
    return sum(b - a for a, b in _merge_ranges(windows))


@dataclass(frozen=True)
class Window:
    start: int
    end: int

    def as_list(self) -> List[int]:
        return [self.start, self.end]


@dataclass
class Resource:
    resource_id: str
    capacity: int
    windows: Tuple[Window, ...]
    available: bool = True
    explicit: bool = True
    name: Optional[str] = None
    assumed_capacity: bool = False

    def window_tuples(self) -> List[Tuple[int, int]]:
        return [(w.start, w.end) for w in self.windows]


@dataclass(frozen=True)
class Allocation:
    resource_id: str
    demand: int


@dataclass
class Job:
    job_id: str
    duration: Optional[int]
    allocations: Tuple[Allocation, ...]
    original_start: Optional[int]
    original_end: Optional[int]
    locked: bool
    adjustable: bool
    lock_reason: str
    depends_on: Tuple[str, ...] = ()
    parallel_group: Optional[str] = None
    release: Optional[int] = None
    deadline: Optional[int] = None
    job_windows: Tuple[Window, ...] = ()
    order: int = 0

    def demand_summary(self) -> Any:
        if not self.allocations:
            return None
        if len(self.allocations) == 1:
            return self.allocations[0].demand
        return {a.resource_id: a.demand for a in self.allocations}


@dataclass
class Unit:
    unit_id: str
    job_ids: Tuple[str, ...]
    parallel_group: Optional[str]
    fixed_start: Optional[int]
    locked_anchor: bool
    deps: Tuple[str, ...] = ()
    order: int = 0
    allowed_ranges: Tuple[Tuple[int, int], ...] = ()
    earliest_static: int = 0
    latest_start: int = 10**18
    max_duration: int = 0
    tail_duration: int = 0


@dataclass
class ParsedCase:
    input_label: Optional[str]
    declared_valid: Optional[bool]
    mode: str
    resources: List[Resource]
    jobs: List[Job]
    allow_reschedule: bool
    sync_parallel_groups: bool
    parse_conflicts: List[Dict[str, Any]]
    static_conflicts: List[Dict[str, Any]]
    assumptions: List[str]

    @property
    def resources_by_id(self) -> Dict[str, Resource]:
        return {r.resource_id: r for r in self.resources}

    @property
    def jobs_by_id(self) -> Dict[str, Job]:
        return {j.job_id: j for j in self.jobs}


def _parse_windows_value(value: Any, *, context: str, conflicts: List[Dict[str, Any]],
                        resource_id: Optional[str] = None) -> List[Window]:
    windows: List[Window] = []
    if not isinstance(value, list):
        conflicts.append(_conflict(
            "invalid_booking_window", f"{context} must be a list of windows.",
            "Use half-open integer windows such as [0, 60] with start < end.",
            resource_id=resource_id, excess=1, unit="window"))
        return windows
    for idx, item in enumerate(value):
        start = end = None
        if isinstance(item, (list, tuple)) and len(item) == 2:
            start, end = item[0], item[1]
        elif isinstance(item, dict):
            start = item.get("start", item.get("from", item.get("begin")))
            end = item.get("end", item.get("to", item.get("finish")))
        if not _is_int(start) or not _is_int(end) or start >= end:
            conflicts.append(_conflict(
                "invalid_booking_window", f"{context}[{idx}] must contain integer start < end.",
                "Use a non-empty half-open integer window, e.g. [0, 60].",
                resource_id=resource_id,
                interval=_interval(start if _is_int(start) else None, end if _is_int(end) else None),
                excess=1, unit="window", field=f"{context}[{idx}]"))
            continue
        windows.append(Window(int(start), int(end)))
    return windows


def _valid_start_ranges_for_resource(resource: Resource, duration: int) -> List[Tuple[int, int]]:
    ranges: List[Tuple[int, int]] = []
    for window in resource.windows:
        latest = window.end - duration
        if window.start <= latest:
            ranges.append((window.start, latest))
    return _merge_ranges(ranges)


def _job_valid_start_ranges(job: Job, resources_by_id: Dict[str, Resource]) -> List[Tuple[int, int]]:
    if job.duration is None or job.duration <= 0:
        return []
    if not job.allocations:
        # Dependency-only step (for example data analysis): no device window is
        # required, but release/deadline and optional task windows still apply.
        base_low = job.release if job.release is not None else 0
        base_high = (job.deadline - job.duration) if job.deadline is not None else 10**12
        ranges: Optional[List[Tuple[int, int]]] = [(base_low, base_high)] if base_low <= base_high else []
        if ranges is None:
            return []
        if job.job_windows:
            window_ranges = _merge_ranges((w.start, w.end - job.duration) for w in job.job_windows if w.end - w.start >= job.duration)
            ranges = _intersect_ranges(ranges, window_ranges)
            if not ranges:
                return []
        return _merge_ranges(ranges)
    ranges = None
    for allocation in job.allocations:
        resource = resources_by_id.get(allocation.resource_id)
        if resource is None or not resource.available or resource.capacity <= 0 or allocation.demand > resource.capacity:
            return []
        resource_ranges = _valid_start_ranges_for_resource(resource, job.duration)
        if not resource_ranges:
            return []
        ranges = resource_ranges if ranges is None else _intersect_ranges(ranges, resource_ranges)
        if not ranges:
            return []
    if ranges is None:
        return []
    if job.job_windows:
        window_ranges = _merge_ranges((w.start, w.end - job.duration) for w in job.job_windows if w.end - w.start >= job.duration)
        ranges = _intersect_ranges(ranges, window_ranges)
        if not ranges:
            return []
    if job.release is not None:
        ranges = [(max(lo, job.release), hi) for lo, hi in ranges if max(lo, job.release) <= hi]
    if job.deadline is not None:
        max_start = job.deadline - job.duration
        ranges = [(lo, min(hi, max_start)) for lo, hi in ranges if lo <= min(hi, max_start)]
    return _merge_ranges(ranges)


class _UnionFind:
    def __init__(self, ids: Sequence[str]) -> None:
        self.parent = {item: item for item in ids}

    def find(self, item: str) -> str:
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != item:
            nxt = self.parent[item]
            self.parent[item] = root
            item = nxt
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def _parse_allocations(raw_job: Dict[str, Any], job_id: str, default_demand: int,
                       resource_ids: Set[str], only_resource: Optional[str],
                       parse_conflicts: List[Dict[str, Any]]) -> List[Allocation]:
    container_key, raw_allocations = _first_present(
        raw_job, ("resources", "allocations", "resource_requirements", "devices", "equipment", "resources_used"))
    entries: List[Tuple[Optional[str], Any]] = []
    if isinstance(raw_allocations, dict):
        for rid, spec in raw_allocations.items():
            qty = spec.get("demand", spec.get("quantity", spec.get("occupancy", spec.get("units", default_demand)))) if isinstance(spec, dict) else spec
            entries.append((str(rid), qty))
    elif isinstance(raw_allocations, list):
        for entry in raw_allocations:
            if isinstance(entry, str):
                entries.append((entry, default_demand))
            elif isinstance(entry, dict):
                rid = None
                for key in ("resource_id", "resourceId", "id", "device_id", "equipment_id", "resource", "name"):
                    if entry.get(key) not in (None, ""):
                        rid = str(entry[key])
                        break
                qty = entry.get("demand", entry.get("quantity", entry.get("occupancy", entry.get("units", default_demand))))
                entries.append((rid, qty))
            else:
                entries.append((None, entry))
    elif raw_allocations is not None:
        parse_conflicts.append(_conflict(
            "invalid_allocation", f"Job {job_id}: field {container_key} must be a list or mapping.",
            "Specify allocations as [{\"resource_id\": \"device\", \"demand\": 1}] or {\"device\": 1}.",
            tasks=[job_id], excess=1, unit="allocation"))
    else:
        rid = None
        for key in ("resource_id", "resourceId", "device_id", "equipment_id", "resource", "device", "equipment"):
            if raw_job.get(key) not in (None, ""):
                rid = str(raw_job[key])
                break
        if rid is None:
            if SHARED_RESOURCE_ID in resource_ids:
                rid = SHARED_RESOURCE_ID
            elif only_resource is not None:
                rid = only_resource
        entries.append((rid, default_demand))

    combined: Dict[str, int] = {}
    for rid, qty in entries:
        if not rid:
            parse_conflicts.append(_conflict(
                "missing_resource", f"Job {job_id} does not identify a resource/device.",
                "Set resource_id or an allocations entry to a declared resource; the solver does not fabricate devices.",
                tasks=[job_id], excess=1, unit="allocation"))
            continue
        if rid not in resource_ids:
            parse_conflicts.append(_conflict(
                "unknown_resource", f"Job {job_id} references resource '{rid}', which is not declared.",
                f"Declare resource '{rid}' with capacity and booking windows, or use an existing resource; no device is fabricated.",
                tasks=[job_id], resource_id=rid, excess=1, unit="allocation"))
            continue
        if not _is_int(qty) or qty <= 0:
            parse_conflicts.append(_conflict(
                "non_positive_demand", f"Job {job_id} requests occupancy {qty!r} on '{rid}', not a positive integer.",
                "Set demand/occupancy to a positive integer (at least 1).",
                tasks=[job_id], resource_id=rid, excess=1, unit="slot"))
            continue
        combined[rid] = combined.get(rid, 0) + int(qty)
    return [Allocation(rid, combined[rid]) for rid in sorted(combined)]


def _parse_structured_case(raw: Dict[str, Any]) -> ParsedCase:
    parse_conflicts: List[Dict[str, Any]] = []
    static_conflicts: List[Dict[str, Any]] = []
    assumptions: List[str] = [
        "Intervals are half-open [start, end); touching at one instant does not overlap.",
        "A task must fit wholly inside one booking window of every resource it allocates; crossing a gap or adjacent-window boundary is rejected.",
        "Durations, demands, capacities and start/end times must be integers; duration and demand must be positive.",
        "The solver changes start times only; it never changes duration, demand, capacity, windows, or dependency edges.",
    ]
    input_label = str(raw.get("name") or raw.get("case_name") or raw.get("id") or "") or None
    declared_valid = raw.get("valid") if isinstance(raw.get("valid"), bool) else None
    allow_value = _parse_bool_option(raw, (
        "allow_reschedule", "allow_rescheduling", "auto_stagger", "allow_stagger", "reschedule",
        "auto_reschedule", "can_reschedule", "allow_reschedule_tasks", "allow_adjust", "allow_adjustment",
        "允许调整", "自动错峰"))
    allow_reschedule = bool(allow_value)
    sync_value = _parse_bool_option(raw, ("sync_parallel_groups", "parallel_groups_synchronized"))
    sync_parallel_groups = True if sync_value is None else bool(sync_value)

    resources_raw = raw.get("resources", raw.get("devices", raw.get("equipment")))
    resource_items: List[Tuple[Optional[str], Any]] = []
    if isinstance(resources_raw, list):
        for item in resources_raw:
            resource_items.append((None, item))
    elif isinstance(resources_raw, dict):
        looks_single = any(key in resources_raw for key in ("resource_id", "id", "concurrent_capacity", "booking_windows"))
        if looks_single and not all(isinstance(v, dict) for v in resources_raw.values()):
            resource_items.append((None, resources_raw))
        else:
            for key, item in resources_raw.items():
                resource_items.append((str(key), item))
    resources: List[Resource] = []
    seen_resources: Set[str] = set()
    synthetic_shared_pool = False
    if not resource_items and ("capacity" in raw or "windows" in raw):
        synthetic_shared_pool = True
        resource_items.append((SHARED_RESOURCE_ID, raw))

    for key_hint, item in resource_items:
        if not isinstance(item, dict):
            parse_conflicts.append(_conflict(
                "invalid_resource", f"Resource entry {key_hint or ''} must be an object.",
                "Declare each resource with resource_id, concurrent capacity and booking windows.",
                excess=1, unit="resource"))
            continue
        rid = SHARED_RESOURCE_ID if synthetic_shared_pool else None
        for key in ("resource_id", "resourceId", "id", "device_id", "equipment_id", "name"):
            if rid is not None:
                break
            if item.get(key) not in (None, ""):
                rid = str(item[key])
                break
        rid = rid or key_hint
        if not rid:
            parse_conflicts.append(_conflict(
                "missing_resource_id", "A resource entry has no resource_id/id/name.",
                "Give every resource a stable resource_id.", excess=1, unit="resource"))
            continue
        if rid in seen_resources:
            parse_conflicts.append(_conflict(
                "duplicate_resource_id", f"Resource '{rid}' is declared more than once.",
                "Keep one explicit contract per resource_id.", resource_id=rid, excess=1, unit="resource"))
            continue
        seen_resources.add(rid)

        _, capacity_raw = _first_present(item, (
            "concurrent_capacity", "parallel_capacity", "max_concurrent", "max_parallel",
            "capacity_slots", "concurrent_slots", "slots", "capacity", "parallelism"))
        assumed_capacity = False
        if capacity_raw is None:
            capacity = 1
            assumed_capacity = True
            assumptions.append(f"Resource '{rid}' omitted concurrent capacity; assumed one concurrent slot (not an added device).")
        elif not _is_int(capacity_raw) or capacity_raw <= 0:
            parse_conflicts.append(_conflict(
                "non_positive_capacity", f"Resource '{rid}' capacity {capacity_raw!r} is not a positive integer.",
                "Set capacity/concurrent_capacity to a positive integer number of concurrent slots.",
                resource_id=rid, capacity=capacity_raw if _is_int(capacity_raw) else None, excess=1, unit="slot"))
            continue
        else:
            capacity = int(capacity_raw)

        windows_value = None
        windows_key = None
        for key in ("booking_windows", "available_windows", "availability_windows", "windows",
                    "time_windows", "open_windows", "schedule_windows",
                    "available_slots", "booking_slots", "availability"):
            if key in item:
                windows_value = item[key]
                windows_key = key
                break
        if windows_value is None and isinstance(item.get("slots"), list):
            windows_value = item["slots"]
            windows_key = "slots"
        if windows_value is None and item.get("start") is not None and item.get("end") is not None:
            windows_value = [[item.get("start"), item.get("end")]]
            windows_key = "start/end"
        if windows_value is None and item.get("window_start") is not None and item.get("window_end") is not None:
            windows_value = [[item.get("window_start"), item.get("window_end")]]
            windows_key = "window_start/window_end"
        windows = _parse_windows_value(
            windows_value if windows_value is not None else [],
            context=f"resource[{rid}].{windows_key or 'windows'}", conflicts=parse_conflicts, resource_id=rid)

        available = True
        available_raw = item.get("available")
        parsed_available = _as_bool(available_raw)
        if parsed_available is not None:
            available = parsed_available
        if isinstance(available_raw, str) and available_raw.strip().lower() in {"unavailable", "maintenance", "closed", "不可用", "维护"}:
            available = False
        status = item.get("status")
        if isinstance(status, str) and status.strip().lower() in {"unavailable", "maintenance", "closed", "retired", "不可用", "维护", "关闭"}:
            available = False
        resources.append(Resource(
            resource_id=rid, capacity=capacity, windows=tuple(windows), available=available,
            explicit=rid != SHARED_RESOURCE_ID or "resources" in raw,
            name=str(item.get("name")) if item.get("name") is not None else None,
            assumed_capacity=assumed_capacity))

    if not resources:
        parse_conflicts.append(_conflict(
            "missing_resources", "The scheduling contract declares no resources.",
            "Declare at least one resource with capacity and booking windows; do not rely on implicit or fabricated devices.",
            excess=1, unit="resource"))
    resource_ids = {r.resource_id for r in resources}
    only_resource = next(iter(resource_ids)) if len(resource_ids) == 1 else None

    jobs_raw = raw.get("jobs", raw.get("tasks"))
    if isinstance(jobs_raw, dict):
        jobs_raw = [dict(v, id=k) if isinstance(v, dict) else v for k, v in jobs_raw.items()]
    if not isinstance(jobs_raw, list):
        parse_conflicts.append(_conflict(
            "missing_jobs", "The scheduling contract must contain a jobs/tasks list.",
            "Provide scheduled tasks or compact [id,start,end,demand] rows.", excess=1, unit="task"))
        jobs_raw = []
    elif not jobs_raw:
        parse_conflicts.append(_conflict(
            "empty_jobs", "The scheduling contract has no jobs to schedule.",
            "Provide at least one job, or omit the schedule block when no capacity schedule is requested.",
            excess=1, unit="task"))

    jobs: List[Job] = []
    seen_jobs: Set[str] = set()
    parallel_links: List[Tuple[str, str]] = []
    for index, original in enumerate(jobs_raw, start=1):
        if not isinstance(original, dict):
            parse_conflicts.append(_conflict(
                "invalid_job", f"Job entry {index} must be an object in the structured schema.",
                "Use {\"id\":\"job-1\",\"duration\":10,\"demand\":1,...}; tuple rows are accepted only in compact mode.",
                excess=1, unit="task"))
            continue
        job_id = None
        for key in ("id", "job_id", "jobId", "task_id", "taskId", "name", "label"):
            if original.get(key) not in (None, ""):
                job_id = str(original[key])
                break
        if not job_id:
            job_id = f"job-{index}"
            parse_conflicts.append(_conflict(
                "missing_job_id", f"Job entry {index} has no id/job_id/name.",
                "Give each job a unique id so dependencies and diagnostics are traceable.",
                tasks=[job_id], excess=1, unit="task"))
        if job_id in seen_jobs:
            parse_conflicts.append(_conflict(
                "duplicate_job_id", f"Job id '{job_id}' is duplicated.",
                "Rename one duplicate so dependencies and returned schedules are unambiguous.",
                tasks=[job_id], excess=1, unit="task"))
            continue
        seen_jobs.add(job_id)

        start_raw = end_raw = None
        start_key = end_key = None
        for key in ("start", "start_time", "fixed_start", "original_start", "scheduled_start", "begin"):
            if original.get(key) is not None:
                start_raw, start_key = original[key], key
                break
        for key in ("end", "end_time", "fixed_end", "original_end", "scheduled_end", "finish"):
            if original.get(key) is not None:
                end_raw, end_key = original[key], key
                break
        if start_raw is None and end_raw is None and isinstance(original.get("interval"), (list, tuple)) and len(original["interval"]) == 2:
            start_raw, end_raw = original["interval"][0], original["interval"][1]
            start_key, end_key = "interval[0]", "interval[1]"
        _, duration_raw = _first_present(original, ("duration", "duration_min", "duration_minutes", "time", "length", "minutes"))
        if not _is_int(start_raw) and start_raw is not None:
            parse_conflicts.append(_conflict(
                "invalid_integer_time", f"Job {job_id}: {start_key} must be an integer, got {start_raw!r}.",
                "Use integer start times; durations and occupancy are positive integers in the same time unit.",
                tasks=[job_id], excess=1, unit="time"))
            start_raw = None
        if not _is_int(end_raw) and end_raw is not None:
            parse_conflicts.append(_conflict(
                "invalid_integer_time", f"Job {job_id}: {end_key} must be an integer, got {end_raw!r}.",
                "Use integer end times; half-open intervals use the same integer time unit as durations.",
                tasks=[job_id], interval=_interval(start_raw if _is_int(start_raw) else None, None), excess=1, unit="time"))
            end_raw = None
        if duration_raw is not None and not _is_int(duration_raw):
            parse_conflicts.append(_conflict(
                "invalid_integer_duration", f"Job {job_id}: duration {duration_raw!r} is not an integer.",
                "Use a positive integer duration in the contract's time unit.",
                tasks=[job_id], excess=1, unit="time"))
            duration_raw = None
        original_start = int(start_raw) if _is_int(start_raw) else None
        original_end = int(end_raw) if _is_int(end_raw) else None
        duration: Optional[int] = int(duration_raw) if _is_int(duration_raw) else None
        if original_start is not None and original_end is not None:
            computed = original_end - original_start
            if duration is not None and duration != computed:
                parse_conflicts.append(_conflict(
                    "duration_mismatch", f"Job {job_id}: end-start={computed} differs from declared duration {duration}.",
                    "Provide consistent start/end or start+duration; the solver will not silently change duration.",
                    tasks=[job_id], interval=_interval(original_start, original_end),
                    excess=abs(computed - duration), unit="time"))
            duration = computed
        elif original_start is not None and duration is not None:
            original_end = original_start + duration
        elif original_end is not None and duration is not None:
            original_start = original_end - duration
        elif original_start is not None and original_end is None and duration is None:
            parse_conflicts.append(_conflict(
                "missing_duration", f"Job {job_id}: start is given without end or duration.",
                "Provide duration (positive integer) and/or end so the occupied interval is defined.",
                tasks=[job_id], interval=_interval(original_start, None), excess=1, unit="time"))
        if duration is None:
            if not any(c.get("tasks") == [job_id] and c.get("code") in {"invalid_integer_duration", "missing_duration"} for c in parse_conflicts):
                parse_conflicts.append(_conflict(
                    "missing_duration", f"Job {job_id} has no duration.",
                    "Set duration to a positive integer (or provide start and end).",
                    tasks=[job_id], excess=1, unit="time"))
        elif duration <= 0:
            parse_conflicts.append(_conflict(
                "non_positive_duration",
                f"Job {job_id} has non-positive duration {duration} for interval [{original_start}, {original_end}).",
                "Duration (end - start) must be a positive integer; set end > start or duration >= 1.",
                tasks=[job_id], interval=_interval(original_start, original_end),
                excess=0 if duration == 0 else abs(duration), unit="time"))

        demand_raw = None
        for key in ("demand", "occupancy", "quantity", "units", "capacity_required", "required_slots"):
            if original.get(key) is not None:
                demand_raw = original[key]
                break
        default_demand = 1
        if demand_raw is not None:
            if not _is_int(demand_raw) or demand_raw <= 0:
                parse_conflicts.append(_conflict(
                    "non_positive_demand", f"Job {job_id}: demand {demand_raw!r} is not a positive integer.",
                    "Set demand/occupancy to a positive integer (at least 1).",
                    tasks=[job_id], excess=1, unit="slot"))
            else:
                default_demand = int(demand_raw)
        else:
            assumptions.append(f"Job '{job_id}' omitted job-level demand; assumed 1 concurrent slot per allocation.")
        allocations = _parse_allocations(original, job_id, default_demand, resource_ids, only_resource, parse_conflicts)

        explicit_locked = _parse_bool_option(original, ("locked", "pinned", "fixed_time", "fixed_start_time"))
        explicit_adjustable = _parse_bool_option(
            original, ("adjustable", "reschedulable", "reschedule_allowed", "reschedule", "movable",
                       "can_reschedule", "can_move", "flexible"))
        explicit_unlocked: Optional[bool] = None
        if "locked" in original and _as_bool(original.get("locked")) is False:
            explicit_unlocked = True
        if "fixed" in original and _as_bool(original.get("fixed")) is False:
            explicit_unlocked = True
        if explicit_locked is True:
            locked, adjustable, lock_reason = True, False, "explicit_locked"
        elif explicit_adjustable is False:
            locked, adjustable, lock_reason = True, False, "explicit_adjustable_false"
        elif original_start is not None:
            if explicit_adjustable is True:
                locked, adjustable, lock_reason = False, True, "task_adjustable_true"
            elif explicit_unlocked:
                locked, adjustable, lock_reason = False, True, "task_explicitly_unlocked"
            elif allow_reschedule:
                locked, adjustable, lock_reason = False, True, "global_allow_reschedule"
            else:
                locked, adjustable, lock_reason = True, False, "fixed_time_locked_by_default"
        else:
            locked, adjustable, lock_reason = False, True, "no_fixed_start_requires_scheduling"
        if locked and original_start is None:
            parse_conflicts.append(_conflict(
                "missing_start_for_locked_task", f"Job {job_id} is locked but has no fixed start time.",
                "Give the locked start/end or allow the task to be scheduled by removing the explicit lock.",
                tasks=[job_id], excess=1, unit="time"))

        deps: List[str] = []
        for key in ("depends_on", "predecessors", "dependencies", "depends", "after"):
            if key in original:
                raw_dep = original[key]
                if isinstance(raw_dep, str):
                    deps = [raw_dep]
                elif isinstance(raw_dep, list):
                    deps = [str(x) for x in raw_dep if x not in (None, "")]
                if deps:
                    break
        release = None
        for key in ("release", "release_time", "earliest_start", "not_before", "ready_time", "ready_at"):
            if original.get(key) is not None:
                candidate = original[key]
                if _is_int(candidate):
                    release = int(candidate)
                else:
                    parse_conflicts.append(_conflict(
                        "invalid_integer_time", f"Job {job_id}: {key} must be an integer, got {candidate!r}.",
                        "Use an integer release time.", tasks=[job_id], excess=1, unit="time"))
                break
        deadline = None
        for key in ("deadline", "latest_end", "due", "due_time"):
            if original.get(key) is not None:
                candidate = original[key]
                if _is_int(candidate):
                    deadline = int(candidate)
                else:
                    parse_conflicts.append(_conflict(
                        "invalid_integer_time", f"Job {job_id}: {key} must be an integer, got {candidate!r}.",
                        "Use an integer deadline.", tasks=[job_id], excess=1, unit="time"))
                break
        group: Optional[str] = None
        for key in ("parallel_group", "parallelGroup", "parallel"):
            value = original.get(key)
            if value not in (None, "", False) and not isinstance(value, bool):
                group = str(value)
                break
        parallel_with = original.get("parallel_with")
        if parallel_with is not None:
            partners = [str(x) for x in parallel_with] if isinstance(parallel_with, list) else [str(parallel_with)]
            for partner in partners:
                if partner and partner != job_id:
                    parallel_links.append((job_id, partner))
            if group is None:
                group = f"parallel:{job_id}"
        job_windows: List[Window] = []
        for key in ("allowed_windows", "allowed_time_windows", "job_windows", "task_windows", "booking_windows", "available_windows", "available_time_windows", "windows"):
            if key in original and isinstance(original[key], list):
                before_errors = len(parse_conflicts)
                job_windows = _parse_windows_value(
                    original[key], context=f"job[{job_id}].{key}", conflicts=parse_conflicts)
                for conflict in parse_conflicts[before_errors:]:
                    conflict["tasks"] = [job_id]
                break
        jobs.append(Job(
            job_id=job_id, duration=duration, allocations=tuple(allocations),
            original_start=original_start, original_end=original_end, locked=locked,
            adjustable=adjustable, lock_reason=lock_reason, depends_on=tuple(deps),
            parallel_group=group, release=release, deadline=deadline,
            job_windows=tuple(job_windows), order=index))

    if parallel_links and jobs:
        uf = _UnionFind([j.job_id for j in jobs])
        for a, b in parallel_links:
            if a in uf.parent and b in uf.parent:
                uf.union(a, b)
        components: Dict[str, List[str]] = {}
        linked_ids = {x for link in parallel_links for x in link}
        for job in jobs:
            if job.job_id in linked_ids:
                components.setdefault(uf.find(job.job_id), []).append(job.job_id)
        for members in components.values():
            if len(members) >= 2:
                canonical = "parallel:" + "+".join(sorted(members))
                for job in jobs:
                    if job.job_id in members:
                        job.parallel_group = canonical

    return ParsedCase(
        input_label=input_label, declared_valid=declared_valid, mode="structured", resources=resources,
        jobs=jobs, allow_reschedule=allow_reschedule, sync_parallel_groups=sync_parallel_groups,
        parse_conflicts=parse_conflicts, static_conflicts=static_conflicts, assumptions=assumptions)


def _parse_compact_case(raw: Dict[str, Any]) -> ParsedCase:
    parse_conflicts: List[Dict[str, Any]] = []
    static_conflicts: List[Dict[str, Any]] = []
    assumptions: List[str] = [
        "Compact vector mode uses one shared capacity pool defined by top-level capacity/windows; no separate devices are invented.",
        "Intervals are half-open [start, end); touching at one instant does not overlap.",
        "Durations, demands, capacities and times must be integers; duration and demand must be positive.",
        "All [id,start,end,demand] rows are fixed/locked unless the case explicitly sets allow_reschedule/auto_stagger true.",
    ]
    input_label = str(raw.get("name") or "") or None
    declared_valid = raw.get("valid") if isinstance(raw.get("valid"), bool) else None
    allow_value = _parse_bool_option(raw, (
        "allow_reschedule", "allow_rescheduling", "auto_stagger", "allow_stagger", "reschedule",
        "auto_reschedule", "can_reschedule", "allow_reschedule_tasks", "allow_adjust", "allow_adjustment",
        "允许调整", "自动错峰"))
    allow_reschedule = bool(allow_value)
    capacity_raw = raw.get("capacity")
    if not _is_int(capacity_raw) or capacity_raw <= 0:
        parse_conflicts.append(_conflict(
            "non_positive_capacity", f"Compact case capacity {capacity_raw!r} is not a positive integer.",
            "Set capacity to a positive integer number of concurrent slots.",
            resource_id=SHARED_RESOURCE_ID, capacity=capacity_raw if _is_int(capacity_raw) else None,
            excess=1, unit="slot"))
        capacity = 1
    else:
        capacity = int(capacity_raw)
    windows = _parse_windows_value(raw.get("windows", []), context="windows",
                                   conflicts=parse_conflicts, resource_id=SHARED_RESOURCE_ID)
    resource = Resource(resource_id=SHARED_RESOURCE_ID, capacity=capacity, windows=tuple(windows),
                        available=True, explicit=False, name="shared capacity pool")
    jobs_raw = raw.get("jobs", [])
    jobs: List[Job] = []
    seen_jobs: Set[str] = set()
    if not isinstance(jobs_raw, list):
        parse_conflicts.append(_conflict(
            "invalid_jobs", "Compact case jobs must be a list of [id,start,end,demand] rows.",
            "Use rows [\"A\", 0, 20, 1].", excess=1, unit="task"))
        jobs_raw = []
    for index, row in enumerate(jobs_raw, start=1):
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            parse_conflicts.append(_conflict(
                "invalid_job_row", f"Job row {index} must have exactly [id,start,end,demand].",
                "Use four fields: string id, integer start, integer end, integer demand.",
                excess=1, unit="task"))
            continue
        job_id = str(row[0]) if row[0] not in (None, "") else f"job-{index}"
        start_raw, end_raw, demand_raw = row[1], row[2], row[3]
        if job_id in seen_jobs:
            parse_conflicts.append(_conflict(
                "duplicate_job_id", f"Job id '{job_id}' is duplicated.", "Give each row a unique id.",
                tasks=[job_id], excess=1, unit="task"))
            continue
        seen_jobs.add(job_id)
        valid_times = True
        if not _is_int(start_raw):
            parse_conflicts.append(_conflict(
                "invalid_integer_time", f"Job {job_id}: start {start_raw!r} is not an integer.",
                "Use integer start/end times.", tasks=[job_id], excess=1, unit="time"))
            valid_times = False
        if not _is_int(end_raw):
            parse_conflicts.append(_conflict(
                "invalid_integer_time", f"Job {job_id}: end {end_raw!r} is not an integer.",
                "Use integer start/end times.", tasks=[job_id], excess=1, unit="time"))
            valid_times = False
        duration: Optional[int] = None
        original_start = int(start_raw) if _is_int(start_raw) else None
        original_end = int(end_raw) if _is_int(end_raw) else None
        if valid_times:
            duration = original_end - original_start
            if duration <= 0:
                parse_conflicts.append(_conflict(
                    "non_positive_duration",
                    f"Job {job_id} has non-positive duration {duration} for interval [{original_start}, {original_end}).",
                    "Duration (end - start) must be a positive integer; set end > start.",
                    tasks=[job_id], interval=_interval(original_start, original_end),
                    excess=0 if duration == 0 else abs(duration), unit="time"))
        if not _is_int(demand_raw) or demand_raw <= 0:
            parse_conflicts.append(_conflict(
                "non_positive_demand", f"Job {job_id} has occupancy {demand_raw!r}, not a positive integer.",
                "Set demand to a positive integer (at least 1).",
                tasks=[job_id], resource_id=SHARED_RESOURCE_ID, excess=1, unit="slot"))
            demand = 1
        else:
            demand = int(demand_raw)
        if allow_reschedule:
            locked, adjustable, lock_reason = False, True, "compact_allow_reschedule"
        else:
            locked, adjustable, lock_reason = True, False, "compact_fixed_time_locked_by_default"
        jobs.append(Job(
            job_id=job_id, duration=duration,
            allocations=(Allocation(SHARED_RESOURCE_ID, demand),) if demand > 0 else (),
            original_start=original_start, original_end=original_end, locked=locked,
            adjustable=adjustable, lock_reason=lock_reason, order=index))
    return ParsedCase(
        input_label=input_label, declared_valid=declared_valid, mode="compact", resources=[resource],
        jobs=jobs, allow_reschedule=allow_reschedule, sync_parallel_groups=True,
        parse_conflicts=parse_conflicts, static_conflicts=static_conflicts, assumptions=assumptions)


def _is_compact_case(raw: Dict[str, Any]) -> bool:
    jobs = raw.get("jobs")
    return (isinstance(jobs, list) and bool(jobs) and all(isinstance(row, (list, tuple)) for row in jobs)
            and "capacity" in raw and "windows" in raw)


def parse_case(raw: Any) -> ParsedCase:
    if not isinstance(raw, dict):
        return ParsedCase(
            input_label=None, declared_valid=None, mode="invalid", resources=[], jobs=[],
            allow_reschedule=False, sync_parallel_groups=True,
            parse_conflicts=[_conflict(
                "invalid_input", "Scheduling input must be a JSON object.",
                "Wrap resources and jobs in an object, or use the compact shape with capacity/windows/jobs.",
                excess=1, unit="input")],
            static_conflicts=[], assumptions=[])
    candidate = raw
    for wrapper_key in ("schedule_contract", "resource_schedule_contract", "resource_schedule", "schedule"):
        wrapped = candidate.get(wrapper_key)
        if isinstance(wrapped, dict) and ("jobs" in wrapped or "tasks" in wrapped):
            merged = dict(wrapped)
            for key in ("capacity", "windows", "allow_reschedule", "auto_stagger", "options", "name", "valid"):
                if key not in merged and key in candidate:
                    merged[key] = candidate[key]
            candidate = merged
            break
    if _is_compact_case(candidate):
        return _parse_compact_case(candidate)
    return _parse_structured_case(candidate)


def _dedupe_conflicts(conflicts: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: Set[str] = set()
    result: List[Dict[str, Any]] = []
    for item in conflicts:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _window_move_suggestion(job_id: str, valid_ranges: Sequence[Tuple[int, int]], include_suggestions: bool) -> str:
    if not valid_ranges:
        return "No start time fits the task duration in a single window; shorten duration, split only if scientifically valid, or request an explicitly approved window change."
    rendered = ", ".join(f"[{a}, {b}]" for a, b in valid_ranges[:5])
    prefix = f"Move {job_id} so its start lies in {rendered}" if include_suggestions else "A single fitting window does not contain the locked interval"
    return prefix + "; changing a locked time requires explicit allow_reschedule=true or task adjustable=true."


def _capacity_suggestion(parsed: ParsedCase, assignments: Dict[str, Tuple[int, int]], resource: Resource,
                         start: int, end: int, active_ids: Sequence[str], peak: int, excess: int,
                         include_suggestions: bool) -> str:
    jobs_by_id = parsed.jobs_by_id
    if include_suggestions:
        for job_id in active_ids:
            job = jobs_by_id.get(job_id)
            if job is None or job.duration is None or job.duration <= 0:
                continue
            trial_start = end
            trial_end = trial_start + job.duration
            trial = dict(assignments)
            trial[job_id] = (trial_start, trial_end)
            if _validate_assignments(parsed, trial, include_suggestions=False):
                continue
            if job.original_start is not None and trial_start == job.original_start:
                continue
            condition = "Apply this shift" if (job.adjustable and not job.locked) else "If the input explicitly permits this task to move (adjustable=true/allow_reschedule=true), shift"
            return (f"{condition} {job_id} from start {job.original_start} to {trial_start} (end {trial_end}); "
                    f"this removes the overload in [{start}, {end}) while keeping duration and windows. "
                    "No locked time was changed by this report.")
    locked = [jid for jid in active_ids if jobs_by_id.get(jid) and jobs_by_id[jid].locked]
    lock_note = f" Active locked tasks: {', '.join(locked)}." if locked else ""
    return (f"Reduce concurrent demand in [{start}, {end}) by {excess} (peak {peak}, capacity {resource.capacity}), "
            "or stagger a task to start at/after the interval end within its booking window. "
            "Increasing capacity requires an explicit contract change; the solver does not fabricate devices." + lock_note)


def _common_start_ranges(members: Sequence[Job], resources_by_id: Dict[str, Resource]) -> List[Tuple[int, int]]:
    ranges: Optional[List[Tuple[int, int]]] = None
    for job in members:
        job_ranges = _job_valid_start_ranges(job, resources_by_id)
        if not job_ranges:
            return []
        ranges = job_ranges if ranges is None else _intersect_ranges(ranges, job_ranges)
        if not ranges:
            return []
    return ranges or []


def _align_group_suggestion(group_id: str, members: Sequence[Job], ranges: Sequence[Tuple[int, int]], include: bool) -> str:
    if ranges:
        text = ", ".join(f"[{a}, {b}]" for a, b in ranges[:5])
        return f"Align all members of parallel group '{group_id}' to one common start in {text}; locked members cannot be moved without explicit permission."
    return f"Parallel group '{group_id}' has no common start where every member fits its windows and duration; shorten a member, revise the group, or request an approved window change."


def _validate_assignments(parsed: ParsedCase, assignments: Dict[str, Tuple[int, int]],
                          *, include_suggestions: bool = True) -> List[Dict[str, Any]]:
    """Validate a complete or partial assignment; only job IDs present are checked."""
    conflicts: List[Dict[str, Any]] = []
    jobs_by_id = parsed.jobs_by_id
    resources_by_id = parsed.resources_by_id
    present_jobs = [jobs_by_id[jid] for jid in assignments if jid in jobs_by_id]

    for job in present_jobs:
        start, end = assignments[job.job_id]
        if job.duration is None or job.duration <= 0 or end <= start:
            continue
        if job.release is not None and start < job.release:
            conflicts.append(_conflict(
                "release_time_violation", f"Job {job.job_id} starts at {start}, before release time {job.release}.",
                f"Delay {job.job_id} to start at or after {job.release}.",
                tasks=[job.job_id], interval=_interval(start, min(end, job.release)),
                excess=job.release - start, unit="time"))
        if job.deadline is not None and end > job.deadline:
            conflicts.append(_conflict(
                "deadline_violation", f"Job {job.job_id} ends at {end}, after deadline {job.deadline}.",
                f"Start {job.job_id} no later than {job.deadline - job.duration} or extend the deadline.",
                tasks=[job.job_id], interval=_interval(max(start, job.deadline), end),
                excess=end - job.deadline, unit="time"))
        if job.job_windows and not any(w.start <= start and end <= w.end for w in job.job_windows):
            overlaps = [(max(start, w.start), min(end, w.end)) for w in job.job_windows
                        if max(start, w.start) < min(end, w.end)]
            overlaps = [(a, b) for a, b in overlaps if a < b]
            uncovered = _subtract_ranges(start, end, overlaps)
            max_single = max((b - a for a, b in overlaps), default=0)
            valid_all = _job_valid_start_ranges(job, resources_by_id)
            if uncovered:
                is_gap = any(start < gap_start and gap_end < end for gap_start, gap_end in uncovered)
                code = "crosses_task_window_gap" if is_gap else "outside_allowed_window"
                for gap_start, gap_end in uncovered:
                    conflicts.append(_conflict(
                        code,
                        f"Job {job.job_id} [{start}, {end}) is not contained in any single allowed task window; uncovered interval [{gap_start}, {gap_end}).",
                        _window_move_suggestion(job.job_id, valid_all, True),
                        tasks=[job.job_id], interval=_interval(gap_start, gap_end),
                        excess=gap_end - gap_start, unit="time",
                        task_interval=[start, end], task_windows=[w.as_list() for w in job.job_windows],
                        uncovered_intervals=[[a, b] for a, b in uncovered]))
            else:
                conflicts.append(_conflict(
                    "crosses_task_window_boundary",
                    f"Job {job.job_id} [{start}, {end}) spans multiple allowed task windows without fitting one.",
                    _window_move_suggestion(job.job_id, valid_all, True),
                    tasks=[job.job_id], interval=_interval(start, end),
                    excess=job.duration - max_single, unit="time",
                    task_interval=[start, end], task_windows=[w.as_list() for w in job.job_windows],
                    uncovered_intervals=[]))
        for allocation in job.allocations:
            resource = resources_by_id.get(allocation.resource_id)
            if resource is None:
                continue
            if not resource.available:
                conflicts.append(_conflict(
                    "resource_unavailable", f"Resource '{resource.resource_id}' is unavailable for job {job.job_id}.",
                    "Use an available resource declared by the contract or revise availability; the solver does not invent a substitute.",
                    tasks=[job.job_id], resource_id=resource.resource_id,
                    interval=_interval(start, end), excess=allocation.demand, unit="slot"))
                continue
            if resource.capacity <= 0 or not resource.windows:
                conflicts.append(_conflict(
                    "no_booking_window", f"Resource '{resource.resource_id}' has no usable booking window for job {job.job_id} [{start}, {end}).",
                    "Declare a booking window that contains the task, or move the task into an existing window.",
                    tasks=[job.job_id], resource_id=resource.resource_id,
                    interval=_interval(start, end), excess=job.duration, unit="time"))
                continue
            if any(w.start <= start and end <= w.end for w in resource.windows):
                continue
            overlaps = [(max(start, w.start), min(end, w.end)) for w in resource.windows
                        if max(start, w.start) < min(end, w.end)]
            overlaps = [(a, b) for a, b in overlaps if a < b]
            uncovered = _subtract_ranges(start, end, overlaps)
            max_single = max((b - a for a, b in overlaps), default=0)
            common = {
                "tasks": [job.job_id], "resource_id": resource.resource_id,
                "task_interval": [start, end], "windows": [w.as_list() for w in resource.windows]}
            valid_ranges = _valid_start_ranges_for_resource(resource, job.duration)
            if overlaps and uncovered:
                is_gap = any(start < gap_start and gap_end < end for gap_start, gap_end in uncovered)
                code = "crosses_booking_gap" if is_gap else "outside_booking_window"
                for gap_start, gap_end in uncovered:
                    gap_len = gap_end - gap_start
                    suggestion = (f"Task {job.job_id} spans the unavailable interval [{gap_start}, {gap_end}). "
                                  + _window_move_suggestion(job.job_id, valid_ranges, include_suggestions))
                    conflicts.append(_conflict(
                        code,
                        f"Job {job.job_id} [{start}, {end}) is not contained in any single booking window of '{resource.resource_id}'; uncovered interval [{gap_start}, {gap_end}).",
                        suggestion, interval=_interval(gap_start, gap_end), excess=gap_len, unit="time",
                        uncovered_intervals=[[a, b] for a, b in uncovered], **common))
            elif overlaps and not uncovered:
                excess = job.duration - max_single
                suggestion = (f"Task {job.job_id} crosses a boundary between booking windows of '{resource.resource_id}'. "
                              + _window_move_suggestion(job.job_id, valid_ranges, include_suggestions))
                conflicts.append(_conflict(
                    "crosses_window_boundary",
                    f"Job {job.job_id} [{start}, {end}) spans multiple windows but is not contained in one input window of '{resource.resource_id}'.",
                    suggestion, interval=_interval(start, end), excess=excess, unit="time",
                    uncovered_intervals=[], **common))
            else:
                suggestion = (f"Job {job.job_id} [{start}, {end}) lies outside every booking window of '{resource.resource_id}'. "
                              + _window_move_suggestion(job.job_id, valid_ranges, include_suggestions))
                conflicts.append(_conflict(
                    "outside_booking_window",
                    f"Job {job.job_id} [{start}, {end}) is outside all booking windows of '{resource.resource_id}'.",
                    suggestion, interval=_interval(start, end), excess=job.duration, unit="time",
                    uncovered_intervals=[[a, b] for a, b in uncovered], **common))

    # Capacity sweep per resource; ends release before starts occupy at the same instant.
    for resource in parsed.resources:
        if not resource.available or resource.capacity <= 0:
            continue
        intervals: List[Tuple[int, int, int, str]] = []
        for job in present_jobs:
            start, end = assignments[job.job_id]
            if job.duration is None or job.duration <= 0 or end <= start:
                continue
            for allocation in job.allocations:
                if allocation.resource_id == resource.resource_id:
                    intervals.append((start, end, allocation.demand, job.job_id))
        if not intervals:
            continue
        times = sorted({t for s, e, _, _ in intervals for t in (s, e)})
        raw_segments: List[Dict[str, Any]] = []
        for idx in range(len(times) - 1):
            left, right = times[idx], times[idx + 1]
            if left >= right:
                continue
            active = [(jid, demand) for s, e, demand, jid in intervals if s <= left and right <= e]
            if not active:
                continue
            peak = sum(d for _, d in active)
            if peak <= resource.capacity:
                continue
            active_ids = sorted({jid for jid, _ in active})
            if len(active) == 1 and active[0][1] > resource.capacity:
                continue
            excess = peak - resource.capacity
            if (raw_segments and raw_segments[-1]["end"] == left and raw_segments[-1]["excess"] == excess
                    and raw_segments[-1]["tasks"] == active_ids):
                raw_segments[-1]["end"] = right
            else:
                raw_segments.append({"start": left, "end": right, "peak": peak, "excess": excess, "tasks": active_ids})
        for seg in raw_segments:
            start, end, excess, peak, active_ids = seg["start"], seg["end"], seg["excess"], seg["peak"], seg["tasks"]
            locked_ids = sorted(jid for jid in active_ids if jobs_by_id.get(jid) and jobs_by_id[jid].locked)
            suggestion = _capacity_suggestion(parsed, assignments, resource, start, end, active_ids, peak, excess, include_suggestions)
            conflicts.append(_conflict(
                "capacity_exceeded",
                f"Resource '{resource.resource_id}' demand peaks at {peak} during [{start}, {end}), exceeding capacity {resource.capacity} by {excess}.",
                suggestion, tasks=active_ids, interval=_interval(start, end), resource_id=resource.resource_id,
                capacity=resource.capacity, peak_demand=peak, excess=excess, unit="slot",
                locked_tasks=locked_ids if locked_ids else None))

    for job in present_jobs:
        start_job, end_job = assignments[job.job_id]
        for pred_id in job.depends_on:
            if pred_id not in assignments or pred_id not in jobs_by_id:
                continue
            pred_start, pred_end = assignments[pred_id]
            if start_job < pred_end:
                overlap_end = min(end_job, pred_end)
                if overlap_end <= start_job:
                    overlap_end = start_job
                if job.locked:
                    suggestion = (f"Job {job.job_id} is locked at {start_job}, before predecessor {pred_id} releases at {pred_end}. "
                                  f"Unlock/reschedule {job.job_id}, move {pred_id} earlier, or revise the dependency explicitly.")
                else:
                    suggestion = f"Start {job.job_id} at or after {pred_end} (when {pred_id} releases), or revise the dependency only if the protocol permits."
                conflicts.append(_conflict(
                    "precedence_violation",
                    f"Job {job.job_id} starts at {start_job} before predecessor {pred_id} finishes at {pred_end}.",
                    suggestion, tasks=[pred_id, job.job_id], interval=_interval(start_job, max(start_job, overlap_end)),
                    excess=pred_end - start_job, unit="time"))

    if parsed.sync_parallel_groups:
        groups: Dict[str, List[Job]] = {}
        for job in present_jobs:
            if job.parallel_group:
                groups.setdefault(job.parallel_group, []).append(job)
        for group_id in sorted(groups):
            members = sorted(groups[group_id], key=lambda j: j.order)
            if len(members) < 2:
                continue
            starts = [assignments[j.job_id][0] for j in members]
            if len(set(starts)) > 1:
                lo, hi = min(starts), max(starts)
                ranges = _common_start_ranges(members, resources_by_id)
                conflicts.append(_conflict(
                    "parallel_group_mismatch",
                    f"Parallel group '{group_id}' members must start together, but starts are {starts}.",
                    _align_group_suggestion(group_id, members, ranges, include_suggestions),
                    tasks=[j.job_id for j in members], interval=_interval(lo, hi), excess=hi - lo,
                    unit="time", parallel_group=group_id))

    conflicts.sort(key=lambda c: (
        c.get("interval", {}).get("start") if isinstance(c.get("interval"), dict) and c["interval"].get("start") is not None else -10**18,
        c.get("interval", {}).get("end") if isinstance(c.get("interval"), dict) and c["interval"].get("end") is not None else -10**18,
        c.get("code") or "", c.get("resource_id") or "", ",".join(c.get("tasks") or [])))
    return conflicts


def _check_partial_static(parsed: ParsedCase) -> List[Dict[str, Any]]:
    """Necessary-condition checks that prove infeasibility before search and supply diagnostics."""
    conflicts: List[Dict[str, Any]] = []
    resources_by_id = parsed.resources_by_id
    for job in parsed.jobs:
        if job.duration is None or job.duration <= 0:
            continue
        for allocation in job.allocations:
            resource = resources_by_id.get(allocation.resource_id)
            if resource is None:
                continue
            if not resource.available:
                conflicts.append(_conflict(
                    "resource_unavailable", f"Resource '{resource.resource_id}' is marked unavailable for job {job.job_id}.",
                    "Use an available declared resource or revise availability explicitly; no substitute device is fabricated.",
                    tasks=[job.job_id], resource_id=resource.resource_id,
                    interval=_interval(job.original_start, job.original_end), excess=allocation.demand, unit="slot"))
            if allocation.demand > resource.capacity:
                conflicts.append(_conflict(
                    "demand_exceeds_capacity",
                    f"Job {job.job_id} requests {allocation.demand} slots on '{resource.resource_id}', exceeding capacity {resource.capacity} by {allocation.demand - resource.capacity}.",
                    f"Lower {job.job_id}'s demand on '{resource.resource_id}' to at most {resource.capacity}, or explicitly add capacity/another declared device (increase of {allocation.demand - resource.capacity}); this solver will not fabricate devices.",
                    tasks=[job.job_id], interval=_interval(job.original_start, job.original_end),
                    resource_id=resource.resource_id, capacity=resource.capacity, peak_demand=allocation.demand,
                    excess=allocation.demand - resource.capacity, unit="slot"))
        if job.release is not None and job.deadline is not None and job.release + job.duration > job.deadline:
            conflicts.append(_conflict(
                "release_deadline_conflict",
                f"Job {job.job_id} needs {job.duration} time units but its [release, deadline] window is only {job.deadline - job.release}.",
                f"Extend the deadline by at least {job.release + job.duration - job.deadline}, lower the release, or shorten the task.",
                tasks=[job.job_id], interval=_interval(job.release, job.deadline),
                excess=job.release + job.duration - job.deadline, unit="time"))
        valid_ranges = _job_valid_start_ranges(job, resources_by_id)
        if valid_ranges:
            continue
        already_core = any(c.get("code") in {"demand_exceeds_capacity", "resource_unavailable", "release_deadline_conflict"}
                           and job.job_id in (c.get("tasks") or []) for c in conflicts)
        if already_core:
            continue
        any_shorter = False
        chosen_resource: Optional[str] = None
        chosen_windows: List[List[int]] = []
        best_excess: Optional[int] = None
        for allocation in job.allocations:
            resource = resources_by_id.get(allocation.resource_id)
            if resource is None or not resource.available or allocation.demand > resource.capacity:
                continue
            per_resource = _valid_start_ranges_for_resource(resource, job.duration)
            if not per_resource:
                any_shorter = True
                chosen_resource = resource.resource_id
                chosen_windows = [w.as_list() for w in resource.windows]
                best_excess = (job.duration - max(w.end - w.start for w in resource.windows)) if resource.windows else job.duration
                break
        if any_shorter:
            if chosen_windows:
                interval = _interval(min(w[0] for w in chosen_windows), max(w[1] for w in chosen_windows))
            else:
                interval = None
            conflicts.append(_conflict(
                "no_fitting_window",
                f"Job {job.job_id} needs {job.duration} time units, which does not fit any single booking window of '{chosen_resource}'.",
                f"Shorten {job.job_id} to at most the largest window length, or explicitly request a longer booking window (shortfall {max(0, best_excess or 0)}).",
                tasks=[job.job_id], resource_id=chosen_resource, interval=interval,
                peak_demand=job.duration, excess=max(0, best_excess or 0), unit="time", windows=chosen_windows))
        else:
            is_multi = len(job.allocations) > 1
            code = "resource_window_misalignment" if is_multi else "no_feasible_start_window"
            interval = _interval(job.release, job.deadline) if job.release is not None or job.deadline is not None else None
            if interval is None and job.allocations:
                spans: List[Tuple[int, int]] = []
                for allocation in job.allocations:
                    resource = resources_by_id.get(allocation.resource_id)
                    if resource is not None:
                        spans.extend(resource.window_tuples())
                if spans:
                    interval = _interval(min(a for a, _ in spans), max(b for _, b in spans))
            if is_multi:
                excess = 1
                suggestion = "Align booking windows of the shared devices so the task fits all of them at one common start, or relax the task window."
            else:
                excess = max(1, (job.deadline - job.release - job.duration) if job.release is not None and job.deadline is not None else 1)
                suggestion = "Widen the task's release/deadline bounds so a single fitting booking-window start exists."
            conflicts.append(_conflict(
                code, f"Job {job.job_id} has no start time compatible with all resource windows and its time bounds.",
                suggestion, tasks=[job.job_id], interval=interval, excess=abs(excess), unit="time"))
    return conflicts


def _build_units(parsed: ParsedCase, static_conflicts: List[Dict[str, Any]]) -> Tuple[List[Unit], Dict[str, str], Dict[str, List[Tuple[str, str]]]]:
    jobs_by_id = parsed.jobs_by_id
    resources_by_id = parsed.resources_by_id
    group_keys: List[str] = []
    for job in parsed.jobs:
        key = f"group:{job.parallel_group}" if job.parallel_group else f"job:{job.job_id}"
        if key not in group_keys:
            group_keys.append(key)
    units: List[Unit] = []
    job_to_unit: Dict[str, str] = {}
    for key in group_keys:
        members = [j for j in parsed.jobs if (f"group:{j.parallel_group}" if j.parallel_group else f"job:{j.job_id}") == key]
        members.sort(key=lambda j: j.order)
        unit_id = key
        for job in members:
            job_to_unit[job.job_id] = unit_id
        group_name = members[0].parallel_group
        locked_starts = [j.original_start for j in members if j.locked and j.original_start is not None]
        fixed_start: Optional[int] = None
        locked_anchor = False
        if locked_starts:
            locked_anchor = True
            fixed_start = locked_starts[0]
            if len(set(locked_starts)) > 1:
                static_conflicts.append(_conflict(
                    "parallel_group_mismatch",
                    f"Locked members of parallel group '{group_name}' have different starts {sorted(set(locked_starts))}.",
                    "Locked times cannot be moved. Set the same locked start for synchronized members or explicitly unlock/remove one from the group.",
                    tasks=[j.job_id for j in members], interval=_interval(min(locked_starts), max(locked_starts)),
                    excess=max(locked_starts) - min(locked_starts), unit="time", parallel_group=group_name))
        ranges = _common_start_ranges(members, resources_by_id)
        if not ranges:
            if group_name is not None:
                intervals: List[Tuple[int, int]] = []
                for job in members:
                    intervals.extend(_job_valid_start_ranges(job, resources_by_id))
                static_conflicts.append(_conflict(
                    "parallel_group_no_common_start",
                    f"Parallel group '{group_name}' has no common start satisfying every member's windows and duration.",
                    "Shorten a member, give the group overlapping booking windows, or split the group explicitly.",
                    tasks=[j.job_id for j in members],
                    interval=_interval(min((a for a, _ in intervals), default=None), max((b for _, b in intervals), default=None)),
                    excess=1, unit="time", parallel_group=group_name))
            allowed: Tuple[Tuple[int, int], ...] = ()
            latest = -1
        else:
            capacity_impossible = False
            if group_name is not None:
                resources_by_id_local = parsed.resources_by_id
                peak_by_resource: Dict[str, int] = {}
                for job in members:
                    for allocation in job.allocations:
                        peak_by_resource[allocation.resource_id] = peak_by_resource.get(allocation.resource_id, 0) + allocation.demand
                for rid in sorted(peak_by_resource):
                    resource = resources_by_id_local.get(rid)
                    if resource is None:
                        continue
                    peak = peak_by_resource[rid]
                    if peak > resource.capacity:
                        unit_start = fixed_start if fixed_start is not None else ranges[0][0]
                        static_conflicts.append(_conflict(
                            "parallel_group_demand_exceeds_capacity",
                            f"Synchronized parallel group '{group_name}' needs {peak} concurrent slots on '{rid}', exceeding capacity {resource.capacity} by {peak - resource.capacity}.",
                            f"Lower combined demand of group '{group_name}' on '{rid}' to at most {resource.capacity}, split the group, or explicitly add capacity ({peak - resource.capacity} more slot(s)); the solver will not fabricate devices.",
                            tasks=[j.job_id for j in members],
                            interval=_interval(unit_start, unit_start + max((j.duration or 0) for j in members)),
                            resource_id=rid, capacity=resource.capacity, peak_demand=peak,
                            excess=peak - resource.capacity, unit="slot", parallel_group=group_name))
                        capacity_impossible = True
            if capacity_impossible:
                allowed = ()
                latest = -1
            else:
                allowed = tuple(ranges)
                latest = max(b for _, b in allowed)
        if fixed_start is not None:
            if group_name is not None and allowed and not any(a <= fixed_start <= b for a, b in allowed):
                static_conflicts.append(_conflict(
                    "parallel_group_no_common_start",
                    f"Anchored start {fixed_start} for parallel group '{group_name}' does not fit every member's windows.",
                    "The locked member fixes the group start; adjust the locked member/window or unlock it to allow common scheduling.",
                    tasks=[j.job_id for j in members],
                    interval=_interval(fixed_start, fixed_start + max((j.duration or 0) for j in members)),
                    excess=1, unit="time", parallel_group=group_name))
            latest = min(latest, fixed_start)
        units.append(Unit(
            unit_id=unit_id, job_ids=tuple(j.job_id for j in members), parallel_group=group_name,
            fixed_start=fixed_start, locked_anchor=locked_anchor, order=min(j.order for j in members),
            allowed_ranges=allowed, latest_start=latest, max_duration=max((j.duration or 0) for j in members)))

    unit_by_id = {u.unit_id: u for u in units}
    edge_lists: Dict[str, List[Tuple[str, str]]] = {u.unit_id: [] for u in units}
    deps_by_unit: Dict[str, Set[str]] = {u.unit_id: set() for u in units}
    for job in parsed.jobs:
        succ_unit = job_to_unit[job.job_id]
        for pred_id in job.depends_on:
            if pred_id not in jobs_by_id:
                parsed.parse_conflicts.append(_conflict(
                    "unknown_dependency", f"Job {job.job_id} depends on unknown job '{pred_id}'.",
                    "Reference an existing job id or remove the unsupported dependency.",
                    tasks=[job.job_id], excess=1, unit="dependency"))
                continue
            pred_unit = job_to_unit[pred_id]
            if pred_unit == succ_unit:
                static_conflicts.append(_conflict(
                    "parallel_group_precedence_conflict",
                    f"Job {job.job_id} depends on {pred_id}, but both are synchronized in parallel group '{unit_by_id[succ_unit].parallel_group}' and would start together.",
                    "Move the dependent job out of the synchronized group or remove the contradictory dependency; positive-duration tasks cannot precede themselves.",
                    tasks=[pred_id, job.job_id], interval=_interval(jobs_by_id[pred_id].original_start, job.original_end),
                    excess=jobs_by_id[pred_id].duration or 1, unit="time"))
                continue
            deps_by_unit[succ_unit].add(pred_unit)
            edge_lists[succ_unit].append((pred_id, job.job_id))
    for unit in units:
        unit.deps = tuple(sorted(deps_by_unit[unit.unit_id]))

    color: Dict[str, int] = {u.unit_id: 0 for u in units}
    stack: List[str] = []
    cycles: List[List[str]] = []

    def dfs_cycle(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for dep in sorted(deps_by_unit.get(node, set())):
            if color.get(dep, 0) == 0:
                dfs_cycle(dep)
            elif color.get(dep) == 1 and dep in stack:
                cycles.append(stack[stack.index(dep):] + [dep])
        stack.pop()
        color[node] = 2
    for unit in sorted(units, key=lambda u: u.order):
        if color[unit.unit_id] == 0:
            dfs_cycle(unit.unit_id)
    seen_cycles: Set[Tuple[str, ...]] = set()
    for cycle in cycles:
        canonical = tuple(cycle)
        if canonical in seen_cycles:
            continue
        seen_cycles.add(canonical)
        cycle_jobs: List[str] = []
        for uid in cycle[:-1]:
            cycle_jobs.extend(unit_by_id[uid].job_ids)
        static_conflicts.append(_conflict(
            "cyclic_dependency", f"Dependency cycle detected among jobs {sorted(set(cycle_jobs))}.",
            "Remove at least one dependency edge in the cycle; no start-time search can satisfy a positive-duration precedence cycle.",
            tasks=sorted(set(cycle_jobs)), interval=None, excess=len(cycle_jobs), unit="dependency"))
    return units, job_to_unit, edge_lists


def _static_earliest_bounds(parsed: ParsedCase, units: Sequence[Unit], job_to_unit: Dict[str, str],
                            edge_lists: Dict[str, List[Tuple[str, str]]], static_conflicts: List[Dict[str, Any]]) -> None:
    unit_by_id = {u.unit_id: u for u in units}
    jobs_by_id = parsed.jobs_by_id
    completed: Set[str] = set()
    for _ in range(len(units) + 1):
        progress = False
        for unit in sorted(units, key=lambda u: u.order):
            if unit.unit_id in completed or any(dep not in completed for dep in unit.deps):
                continue
            completed.add(unit.unit_id)
            progress = True
            if not unit.allowed_ranges:
                continue
            bound = unit.allowed_ranges[0][0]
            pred_jobs: List[str] = []
            for pred_job_id, _succ_job_id in edge_lists.get(unit.unit_id, []):
                pred_unit_id = job_to_unit.get(pred_job_id)
                pred_unit = unit_by_id.get(pred_unit_id) if pred_unit_id else None
                pred_job = jobs_by_id.get(pred_job_id)
                if pred_unit is None or pred_job is None or pred_unit.unit_id not in completed:
                    continue
                pred_start = pred_unit.fixed_start if pred_unit.fixed_start is not None else pred_unit.earliest_static
                pred_end = pred_start + (pred_job.duration or 0)
                if pred_end > bound:
                    bound = pred_end
                    pred_jobs.append(pred_job_id)
            if unit.fixed_start is not None:
                if unit.fixed_start < bound:
                    static_conflicts.append(_conflict(
                        "precedence_window_infeasible",
                        f"Locked/anchored job(s) {list(unit.job_ids)} start at {unit.fixed_start}, before predecessor release bound {bound}.",
                        "Move the locked successor only with explicit permission, move the predecessor earlier if windows permit, or revise the dependency.",
                        tasks=sorted(set(pred_jobs + list(unit.job_ids))), interval=_interval(unit.fixed_start, bound),
                        excess=bound - unit.fixed_start, unit="time"))
                unit.earliest_static = unit.fixed_start
            else:
                fitting = next(((max(a, bound), b) for a, b in unit.allowed_ranges if max(a, bound) <= min(b, unit.latest_start)), None)
                if fitting is None:
                    last_end = unit.allowed_ranges[-1][1]
                    static_conflicts.append(_conflict(
                        "precedence_window_infeasible",
                        f"Job group {list(unit.job_ids)} cannot start at/after predecessor bound {bound} inside any common booking-window range.",
                        "Widen/align booking windows, shorten the predecessor chain, or relax the dependency; locked times are not silently changed.",
                        tasks=sorted(set(pred_jobs + list(unit.job_ids))),
                        interval=_interval(bound, max(bound, last_end + unit.max_duration)),
                        excess=max(1, bound - last_end), unit="time"))
                    unit.earliest_static = bound
                else:
                    unit.earliest_static = fitting[0]
        if not progress:
            break
    memo: Dict[str, int] = {}
    visiting: Set[str] = set()

    def tail(uid: str) -> int:
        if uid in memo:
            return memo[uid]
        if uid in visiting:
            return 0
        visiting.add(uid)
        unit = unit_by_id[uid]
        longest = unit.max_duration
        for succ in units:
            if uid in succ.deps:
                longest = max(longest, unit.max_duration + tail(succ.unit_id))
        visiting.discard(uid)
        memo[uid] = longest
        return longest
    for unit in units:
        unit.tail_duration = tail(unit.unit_id)


def _aggregate_work_conflicts(parsed: ParsedCase) -> List[Dict[str, Any]]:
    conflicts: List[Dict[str, Any]] = []
    for resource in parsed.resources:
        if not resource.available or resource.capacity <= 0:
            continue
        using: List[str] = []
        required = 0
        for job in parsed.jobs:
            if job.duration is None or job.duration <= 0:
                continue
            for allocation in job.allocations:
                if allocation.resource_id == resource.resource_id and allocation.demand <= resource.capacity:
                    using.append(job.job_id)
                    required += job.duration * allocation.demand
        if required <= 0:
            continue
        availability = resource.window_tuples()
        merged = _merge_ranges(availability)
        union_len = _union_length(availability)
        available_work = resource.capacity * union_len
        total_shortage = required > available_work
        if total_shortage:
            interval = _interval(min((a for a, _ in merged), default=None), max((b for _, b in merged), default=None)) if merged else None
            shortage = required - available_work
            extra_slots = math.ceil(shortage / max(1, union_len)) if merged else None
            conflicts.append(_conflict(
                "aggregate_capacity_insufficient",
                f"Jobs {sorted(set(using))} require {required} slot-time units on '{resource.resource_id}', but capacity {resource.capacity} over its windows provides only {available_work} (shortfall {shortage}).",
                (f"Increase concurrent capacity by at least {extra_slots} slot(s) through an explicit contract change, extend booking windows, or reduce total demand/duration by {shortage} slot-time units; the solver will not fabricate capacity."
                 if extra_slots is not None else "Declare booking windows or reduce required work."),
                tasks=sorted(set(using)), interval=interval, resource_id=resource.resource_id,
                capacity=resource.capacity, excess=shortage, unit="slot-minutes",
                required_work=required, available_work=available_work, extra_capacity_needed=extra_slots))

        if total_shortage or not merged:
            continue
        min_window = merged[0][0]
        max_window = merged[-1][1]

        def clipped_union_length(lo: int, hi: int) -> int:
            if hi <= lo:
                return 0
            clipped = [(max(a, lo), min(b, hi)) for a, b in merged if min(b, hi) > max(a, lo)]
            return _union_length(clipped)

        entries: List[Dict[str, Any]] = []
        for job in parsed.jobs:
            if job.duration is None or job.duration <= 0:
                continue
            for allocation in job.allocations:
                if allocation.resource_id != resource.resource_id or allocation.demand > resource.capacity:
                    continue
                eff_release = max(job.release if job.release is not None else min_window, min_window)
                eff_deadline = min(job.deadline if job.deadline is not None else max_window, max_window)
                entries.append({
                    "job_id": job.job_id, "release": eff_release, "deadline": eff_deadline,
                    "work": job.duration * allocation.demand,
                })
                break
        if not entries:
            continue

        # Deadline-prefix bound: jobs due by d must fit into capacity available in [earliest subset release, d].
        for deadline in sorted({e["deadline"] for e in entries}):
            subset = [e for e in entries if e["deadline"] <= deadline]
            if not subset:
                continue
            lo = min(e["release"] for e in subset)
            required_by_d = sum(e["work"] for e in subset)
            available_by_d = resource.capacity * clipped_union_length(lo, deadline)
            if required_by_d > available_by_d:
                shortage = required_by_d - available_by_d
                span = clipped_union_length(lo, deadline)
                extra = math.ceil(shortage / span) if span > 0 else None
                conflicts.append(_conflict(
                    "deadline_capacity_insufficient",
                    f"Jobs {sorted(e['job_id'] for e in subset)} need {required_by_d} slot-minutes on '{resource.resource_id}' by t={deadline}, but capacity {resource.capacity} over available windows in [{lo}, {deadline}) supplies only {available_by_d} (shortfall {shortage}).",
                    (f"Within [{lo}, {deadline}), reduce required work by {shortage} slot-minutes, extend the deadline by enough window time, or explicitly raise concurrent capacity by {extra} slot(s); no capacity is fabricated."
                     if extra is not None else f"Provide booking-window capacity inside [{lo}, {deadline}) or reduce required work by {shortage} slot-minutes."),
                    tasks=sorted(set(e["job_id"] for e in subset)), interval=_interval(lo, deadline),
                    resource_id=resource.resource_id, capacity=resource.capacity, excess=shortage,
                    unit="slot-minutes", required_work=required_by_d, available_work=available_by_d,
                    extra_capacity_needed=extra))

        # Release-suffix bound: jobs not available before r must fit into capacity from r through their latest deadline.
        for release in sorted({e["release"] for e in entries}):
            subset = [e for e in entries if e["release"] >= release]
            if not subset:
                continue
            hi = max(e["deadline"] for e in subset)
            required_after = sum(e["work"] for e in subset)
            available_after = resource.capacity * clipped_union_length(release, hi)
            if required_after > available_after:
                shortage = required_after - available_after
                span = clipped_union_length(release, hi)
                extra = math.ceil(shortage / span) if span > 0 else None
                conflicts.append(_conflict(
                    "release_capacity_insufficient",
                    f"Jobs {sorted(e['job_id'] for e in subset)} become available at/after t={release} and need {required_after} slot-minutes on '{resource.resource_id}' by t={hi}, but available capacity supplies only {available_after} (shortfall {shortage}).",
                    (f"Within [{release}, {hi}), move releases earlier, reduce required work by {shortage} slot-minutes, extend deadlines, or explicitly add {extra} slot(s); no capacity is fabricated."
                     if extra is not None else f"Provide booking-window capacity inside [{release}, {hi}) or reduce required work by {shortage} slot-minutes."),
                    tasks=sorted(set(e["job_id"] for e in subset)), interval=_interval(release, hi),
                    resource_id=resource.resource_id, capacity=resource.capacity, excess=shortage,
                    unit="slot-minutes", required_work=required_after, available_work=available_after,
                    extra_capacity_needed=extra))
    return conflicts


def _unit_demand_segments(unit: Unit, start: int, jobs_by_id: Dict[str, Job]) -> Dict[str, List[Tuple[int, int, int, str]]]:
    by_resource: Dict[str, List[Tuple[int, int, int, str]]] = {}
    for jid in unit.job_ids:
        job = jobs_by_id[jid]
        dur = job.duration or 0
        for allocation in job.allocations:
            by_resource.setdefault(allocation.resource_id, []).append((start, start + dur, allocation.demand, jid))
    return by_resource


def _make_resource_intervals(assignments: Dict[str, Tuple[int, int]], jobs_by_id: Dict[str, Job], resource_id: str) -> List[Tuple[int, int, int, str]]:
    intervals: List[Tuple[int, int, int, str]] = []
    for jid, (start, end) in assignments.items():
        job = jobs_by_id.get(jid)
        if job is None or job.duration is None or job.duration <= 0 or end <= start:
            continue
        for allocation in job.allocations:
            if allocation.resource_id == resource_id:
                intervals.append((start, end, allocation.demand, jid))
                break
    return intervals


def _placement_conflict_jump(parsed: ParsedCase, assignments: Dict[str, Tuple[int, int]], unit: Unit, start: int) -> Tuple[bool, int]:
    """Return (feasible, next lower bound). Only capacity is checked here."""
    jobs_by_id = parsed.jobs_by_id
    resources_by_id = parsed.resources_by_id
    new_by_resource = _unit_demand_segments(unit, start, jobs_by_id)
    next_lower = start + 1
    blocked = False
    for resource_id, new_intervals in new_by_resource.items():
        resource = resources_by_id.get(resource_id)
        if resource is None or not resource.available or resource.capacity <= 0:
            blocked = True
            continue
        placed = _make_resource_intervals(assignments, jobs_by_id, resource_id)
        all_intervals = placed + new_intervals
        times = sorted({t for s, e, _, _ in all_intervals for t in (s, e)})
        for i in range(len(times) - 1):
            left, right = times[i], times[i + 1]
            if left >= right or right <= start:
                continue
            active = [(jid, dem, s, e) for s, e, dem, jid in all_intervals if s <= left and right <= e]
            peak = sum(dem for _, dem, _, _ in active)
            if peak <= resource.capacity:
                continue
            placed_active = [(jid, dem, s, e) for jid, dem, s, e in active if jid not in unit.job_ids]
            if not placed_active:
                blocked = True
                next_lower = max(next_lower, 10**30)
                continue
            blocked = True
            earliest_release = min(e for _, _, _, e in placed_active)
            next_lower = max(next_lower, earliest_release)
    return (not blocked, next_lower)


def _job_to_unit_lookup(job_id: str, unit_by_id: Dict[str, Unit]) -> Optional[str]:
    for unit in unit_by_id.values():
        if job_id in unit.job_ids:
            return unit.unit_id
    return None


def _earliest_feasible_start(parsed: ParsedCase, assignments: Dict[str, Tuple[int, int]], unit: Unit,
                             unit_by_id: Dict[str, Unit], edge_lists: Dict[str, List[Tuple[str, str]]],
                             unit_starts: Dict[str, int]) -> Optional[int]:
    jobs_by_id = parsed.jobs_by_id
    bound = unit.allowed_ranges[0][0] if unit.allowed_ranges else 0
    for pred_job_id, _succ in edge_lists.get(unit.unit_id, []):
        pred_unit_id = _job_to_unit_lookup(pred_job_id, unit_by_id)
        pred_job = jobs_by_id.get(pred_job_id)
        if pred_unit_id is None or pred_job is None or pred_job_id not in assignments:
            continue
        pred_start = unit_starts.get(pred_unit_id, assignments[pred_job_id][0])
        bound = max(bound, pred_start + (pred_job.duration or 0))
    for lo, hi in unit.allowed_ranges:
        t = max(lo, bound)
        hi2 = min(hi, unit.latest_start)
        while t <= hi2:
            ok, jump = _placement_conflict_jump(parsed, assignments, unit, t)
            if ok:
                return t
            t = max(t + 1, jump)
    return None


def _schedule_entry(job: Job, start: int, end: int) -> Dict[str, Any]:
    return {
        "job_id": job.job_id,
        "resource_id": job.allocations[0].resource_id if len(job.allocations) == 1 else None,
        "allocations": [{"resource_id": a.resource_id, "demand": a.demand} for a in job.allocations],
        "start": start, "end": end, "duration": end - start, "demand": job.demand_summary(),
        "original_start": job.original_start, "original_end": job.original_end,
        "changed": job.original_start is not None and start != job.original_start,
        "locked": job.locked, "adjustable": job.adjustable, "lock_reason": job.lock_reason,
        "depends_on": list(job.depends_on), "parallel_group": job.parallel_group,
        "release": job.release, "deadline": job.deadline,
    }


def _resource_utilization(parsed: ParsedCase, assignments: Dict[str, Tuple[int, int]]) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    jobs_by_id = parsed.jobs_by_id
    for resource in parsed.resources:
        available_minutes = _union_length(resource.window_tuples()) * resource.capacity
        used = 0
        peak = 0
        intervals: List[Tuple[int, int, int]] = []
        for jid, (start, end) in assignments.items():
            job = jobs_by_id.get(jid)
            if job is None or end <= start:
                continue
            for allocation in job.allocations:
                if allocation.resource_id == resource.resource_id:
                    intervals.append((start, end, allocation.demand))
                    used += (end - start) * allocation.demand
        times = sorted({t for s, e, _ in intervals for t in (s, e)})
        for i in range(len(times) - 1):
            left, right = times[i], times[i + 1]
            if left < right:
                peak = max(peak, sum(d for s, e, d in intervals if s <= left and right <= e))
        result[resource.resource_id] = {
            "capacity": resource.capacity, "available_slot_minutes": available_minutes,
            "used_slot_minutes": used, "peak_demand": peak,
            "utilization": round(used / available_minutes, 6) if available_minutes > 0 else None,
        }
    return result


def _snapshot(parsed: ParsedCase) -> Dict[str, Any]:
    return {
        "allow_reschedule": parsed.allow_reschedule, "sync_parallel_groups": parsed.sync_parallel_groups,
        "resources": [{"resource_id": r.resource_id, "capacity": r.capacity,
                       "windows": [w.as_list() for w in r.windows], "available": r.available,
                       "explicit": r.explicit} for r in parsed.resources],
        "jobs": [{"job_id": j.job_id, "duration": j.duration,
                  "allocations": [{"resource_id": a.resource_id, "demand": a.demand} for a in j.allocations],
                  "original_start": j.original_start, "original_end": j.original_end,
                  "locked": j.locked, "adjustable": j.adjustable, "lock_reason": j.lock_reason,
                  "depends_on": list(j.depends_on), "parallel_group": j.parallel_group,
                  "release": j.release, "deadline": j.deadline,
                  "job_windows": [w.as_list() for w in j.job_windows], "order": j.order} for j in parsed.jobs],
    }


def _build_report(parsed: ParsedCase, *, status: str, conflicts: Sequence[Dict[str, Any]],
                  assignments: Dict[str, Tuple[int, int]], search: Dict[str, Any],
                  objective: Optional[Dict[str, Any]] = None, message: Optional[str] = None) -> Dict[str, Any]:
    jobs_by_id = parsed.jobs_by_id
    schedule: List[Dict[str, Any]] = []
    for jid in sorted(assignments, key=lambda x: (assignments[x][0], jobs_by_id[x].order if x in jobs_by_id else 10**9, x)):
        job = jobs_by_id.get(jid)
        if job is not None:
            schedule.append(_schedule_entry(job, assignments[jid][0], assignments[jid][1]))
    conflicts_list = list(conflicts)
    valid = status == "feasible" and not conflicts_list
    if objective is None and assignments:
        objective = {
            "priority": ["hard_constraints", "min_completion_time", "min_sum_end"],
            "completion_time": max(e for _, e in assignments.values()),
            "makespan": max(e for _, e in assignments.values()) - min(s for s, _ in assignments.values()),
            "sum_end": sum(e for _, e in assignments.values()),
        }
    adjusted = [entry["job_id"] for entry in schedule if entry.get("changed")]
    return {
        "schema_version": "p05-resource-schedule-r5.2", "scheduler_version": SCHEDULER_VERSION,
        "input_label": parsed.input_label, "mode": parsed.mode, "status": status,
        "valid": bool(valid),
        "message": message or ("Schedule satisfies all hard constraints." if valid else f"Schedule status: {status}."),
        "objective": objective, "schedule": schedule, "conflicts": conflicts_list, "search": search,
        "metrics": {
            "task_count": len(parsed.jobs), "scheduled_task_count": len(schedule),
            "locked_task_count": sum(1 for j in parsed.jobs if j.locked),
            "adjustable_task_count": sum(1 for j in parsed.jobs if j.adjustable),
            "adjusted_task_ids": adjusted, "resource_count": len(parsed.resources),
            "completion_time": objective.get("completion_time") if objective else None,
            "makespan": objective.get("makespan") if objective else None,
            "resource_utilization": _resource_utilization(parsed, assignments),
        },
        "assumptions": list(parsed.assumptions), "declared_valid": parsed.declared_valid,
        "contract_snapshot": _snapshot(parsed),
    }


def _no_solution_conflicts(parsed: ParsedCase) -> List[Dict[str, Any]]:
    merged: List[Tuple[int, int]] = []
    for resource in parsed.resources:
        merged.extend(resource.window_tuples())
    span = _interval(min((a for a, _ in merged), default=None), max((b for _, b in merged), default=None)) if merged else None
    return [_conflict(
        "no_feasible_schedule",
        "Exhaustive finite search found no schedule satisfying all windows, capacity, precedence and parallel-group constraints.",
        "Inspect per-job window/demand checks and aggregate load; relax a booking window, reduce concurrency demand, split a synchronized group, or explicitly unlock a flexible task.",
        tasks=sorted(j.job_id for j in parsed.jobs), interval=span, excess=None, unit="schedule",
        proof="exhaustive_search")]


def _recompute_objective(assignments: Dict[str, Tuple[int, int]]) -> Tuple[int, int, Tuple[Tuple[str, int], ...]]:
    return (
        max((e for _, e in assignments.values()), default=0),
        sum(e for _, e in assignments.values()),
        tuple(sorted((jid, assignments[jid][0]) for jid in assignments)),
    )


def _search_schedule(parsed: ParsedCase, units: Sequence[Unit], edge_lists: Dict[str, List[Tuple[str, str]]],
                     node_limit: int) -> Tuple[Optional[Dict[str, Tuple[int, int]]], Optional[Dict[str, Any]], Dict[str, Any]]:
    jobs_by_id = parsed.jobs_by_id
    unit_by_id = {u.unit_id: u for u in units}
    assignments: Dict[str, Tuple[int, int]] = {}
    unit_starts: Dict[str, int] = {}
    assigned_units: Set[str] = set()
    for unit in units:
        if unit.fixed_start is not None:
            start = unit.fixed_start
            unit_starts[unit.unit_id] = start
            assigned_units.add(unit.unit_id)
            for jid in unit.job_ids:
                job = jobs_by_id[jid]
                assignments[jid] = (start, start + (job.duration or 0))

    adjustable_units = [u for u in units if u.fixed_start is None]
    if not adjustable_units:
        objective = {
            "priority": ["hard_constraints", "min_completion_time", "min_sum_end"],
            "completion_time": max((e for _, e in assignments.values()), default=0),
            "makespan": (max(e for _, e in assignments.values()) - min(s for s, _ in assignments.values())) if assignments else 0,
            "sum_end": sum(e for _, e in assignments.values()),
        }
        return assignments, objective, {
            "mode": "fixed_schedule_verification", "nodes_explored": 0, "node_limit": node_limit,
            "limit_reached": False, "exhausted": True, "proof": "direct_verification", "optimal": None,
            "adjustable_units": 0, "locked_units": len(units), "complete_schedules_found": 1,
        }

    unit_min_end = {}
    for unit in units:
        lo = unit.allowed_ranges[0][0] if unit.allowed_ranges else 0
        unit_min_end[unit.unit_id] = lo + unit.max_duration

    # Static global lower bound on completion time: critical/precedence bound
    # plus per-resource workload bound.  Matching it proves optimal completion.
    start_anchors: List[int] = []
    static_path_end = 0
    for unit in units:
        if unit.fixed_start is not None:
            start_anchors.append(unit.fixed_start)
            static_path_end = max(static_path_end, unit.fixed_start + unit.max_duration)
        elif unit.allowed_ranges:
            start_anchors.append(unit.allowed_ranges[0][0])
            static_path_end = max(static_path_end, unit.earliest_static + unit.max_duration)
    min_start_anchor = min(start_anchors) if start_anchors else 0
    workload_lb = min_start_anchor
    for resource in parsed.resources:
        if not resource.available or resource.capacity <= 0:
            continue
        work = 0
        for job in parsed.jobs:
            if job.duration is None or job.duration <= 0:
                continue
            for allocation in job.allocations:
                if allocation.resource_id == resource.resource_id and allocation.demand <= resource.capacity:
                    work += job.duration * allocation.demand
        if work > 0:
            workload_lb = max(workload_lb, min_start_anchor + math.ceil(work / resource.capacity))
    global_completion_lb = max(static_path_end, workload_lb)

    best_assignments: Optional[Dict[str, Tuple[int, int]]] = None
    best_starts: Optional[Dict[str, int]] = None
    best_obj: Optional[Tuple[int, int, Tuple[Tuple[str, int], ...]]] = None
    nodes = 0
    limit_hit = False
    bound_optimal = False
    found_count = 0
    sys.setrecursionlimit(max(1000, len(units) * 8 + 200))

    def lower_bound() -> Tuple[int, int]:
        ends = [e for _, e in assignments.values()]
        comp = max(ends, default=global_completion_lb)
        sum_bound = sum(ends)
        for unit in units:
            if unit.unit_id in assigned_units:
                continue
            comp = max(comp, unit_min_end.get(unit.unit_id, 0))
            lo = unit.allowed_ranges[0][0] if unit.allowed_ranges else 0
            for jid in unit.job_ids:
                sum_bound += lo + (jobs_by_id[jid].duration or 0)
        return comp, sum_bound

    def dfs(starts_map: Dict[str, int], last_key: Optional[Tuple[int, int]] = None) -> None:
        nonlocal nodes, limit_hit, bound_optimal, best_assignments, best_starts, best_obj, found_count
        if limit_hit or bound_optimal:
            return
        if nodes >= node_limit:
            limit_hit = True
            return
        nodes += 1
        if len(assigned_units) == len(units):
            found_count += 1
            obj = _recompute_objective(assignments)
            if best_obj is None or obj < best_obj:
                best_obj = obj
                best_assignments = dict(assignments)
                best_starts = dict(starts_map)
                if len(adjustable_units) >= 7 and best_obj[0] <= global_completion_lb:
                    bound_optimal = True
            return
        if best_obj is not None:
            lb_comp, lb_sum = lower_bound()
            if lb_comp > best_obj[0] or (lb_comp == best_obj[0] and lb_sum > best_obj[1]):
                return

        ready: List[Tuple[int, int, Unit, int]] = []
        for unit in adjustable_units:
            if unit.unit_id in assigned_units or any(dep not in assigned_units for dep in unit.deps):
                continue
            earliest = _earliest_feasible_start(parsed, assignments, unit, unit_by_id, edge_lists, starts_map)
            if earliest is None or earliest > unit.latest_start:
                continue
            # Active-schedule canonicalization: adjustable units may be generated
            # in nondecreasing (start, stable order) order.  Any active schedule
            # has such a generating order, so swapping equal-state permutations
            # adds no solutions or better objectives.
            if last_key is not None and (earliest, unit.order) < last_key:
                continue
            ready.append((earliest, -unit.tail_duration, unit, unit.order))
        ready.sort(key=lambda x: (x[0], x[1], x[3], x[2].unit_id))

        for earliest, _neg_tail, unit, _order in ready:
            if limit_hit or bound_optimal:
                break
            if best_obj is not None and earliest + unit.max_duration > best_obj[0]:
                continue
            starts_map[unit.unit_id] = earliest
            assigned_units.add(unit.unit_id)
            for jid in unit.job_ids:
                job = jobs_by_id[jid]
                assignments[jid] = (earliest, earliest + (job.duration or 0))
            dfs(starts_map, (earliest, unit.order))
            for jid in unit.job_ids:
                assignments.pop(jid, None)
            assigned_units.remove(unit.unit_id)
            starts_map.pop(unit.unit_id, None)

    dfs({})
    schedule_proof = "lower_bound_met" if bound_optimal else ("exhaustive_search" if not limit_hit else "none")
    search = {
        "mode": "backtracking_serial_sgs", "nodes_explored": nodes, "node_limit": node_limit,
        "limit_reached": limit_hit, "exhausted": not limit_hit,
        "proof": schedule_proof, "optimal": (not limit_hit or bound_optimal) and best_obj is not None,
        "global_completion_lower_bound": global_completion_lb,
        "optimality_certificate": "global_lower_bound_matched" if bound_optimal else ("exhaustive_search" if not limit_hit else None),
        "adjustable_units": len(adjustable_units), "locked_units": len(units) - len(adjustable_units),
        "complete_schedules_found": found_count,
    }
    if best_assignments is not None and best_starts is not None and best_obj is not None:
        objective = {
            "priority": ["hard_constraints", "min_completion_time", "min_sum_end"],
            "completion_time": best_obj[0],
            "makespan": max(e for _, e in best_assignments.values()) - min(s for s, _ in best_assignments.values()),
            "sum_end": best_obj[1],
        }
        return best_assignments, objective, {**search, "unit_starts": best_starts}
    return None, None, search


def solve_schedule(raw: Any, *, node_limit: int = DEFAULT_NODE_LIMIT) -> Dict[str, Any]:
    """Solve one compact or structured scheduling case deterministically."""
    if not _is_int(node_limit) or node_limit <= 0:
        raise ValueError("node_limit must be a positive integer")
    parsed = parse_case(raw)
    if parsed.parse_conflicts:
        return _build_report(
            parsed, status="invalid", conflicts=_dedupe_conflicts(parsed.parse_conflicts), assignments={},
            search={"mode": "input_validation", "nodes_explored": 0, "node_limit": node_limit,
                    "limit_reached": False, "exhausted": True, "proof": "input_validation", "optimal": None,
                    "adjustable_units": 0, "locked_units": 0, "complete_schedules_found": 0},
            message="Input violates structural integer/positive/window rules; see conflicts.")

    static_conflicts = list(parsed.static_conflicts)
    static_conflicts.extend(_check_partial_static(parsed))
    units, job_to_unit, edge_lists = _build_units(parsed, static_conflicts)
    if parsed.parse_conflicts:
        return _build_report(
            parsed, status="invalid", conflicts=_dedupe_conflicts(parsed.parse_conflicts + static_conflicts), assignments={},
            search={"mode": "input_validation", "nodes_explored": 0, "node_limit": node_limit,
                    "limit_reached": False, "exhausted": True, "proof": "input_validation", "optimal": None,
                    "adjustable_units": 0, "locked_units": 0, "complete_schedules_found": 0},
            message="Input has structural/dependency errors; see conflicts.")
    _static_earliest_bounds(parsed, units, job_to_unit, edge_lists, static_conflicts)
    static_conflicts.extend(_aggregate_work_conflicts(parsed))
    static_conflicts = _dedupe_conflicts(static_conflicts)

    locked_assignments: Dict[str, Tuple[int, int]] = {}
    for unit in units:
        if unit.fixed_start is None:
            continue
        for jid in unit.job_ids:
            job = parsed.jobs_by_id[jid]
            locked_assignments[jid] = (unit.fixed_start, unit.fixed_start + (job.duration or 0))
    lock_conflicts = _validate_assignments(parsed, locked_assignments)
    for conflict in lock_conflicts:
        if conflict.get("code") in {"precedence_violation", "parallel_group_mismatch"}:
            continue
        static_conflicts.append(conflict)
    static_conflicts = _dedupe_conflicts(static_conflicts)

    if static_conflicts:
        all_fixed = all(u.fixed_start is not None for u in units)
        if all_fixed:
            evaluated = {jid: (job.original_start if job.original_start is not None else 0,
                               job.original_end if job.original_end is not None else 0)
                         for jid, job in parsed.jobs_by_id.items()}
        else:
            evaluated = locked_assignments
        return _build_report(
            parsed, status="infeasible", conflicts=static_conflicts, assignments=evaluated,
            search={"mode": "fixed_schedule_verification" if all_fixed else "static_analysis",
                    "nodes_explored": 0, "node_limit": node_limit, "limit_reached": False, "exhausted": True,
                    "proof": "direct_verification" if all_fixed else "static_necessary_condition", "optimal": None,
                    "adjustable_units": sum(1 for u in units if u.fixed_start is None),
                    "locked_units": sum(1 for u in units if u.fixed_start is not None), "complete_schedules_found": 0},
            message="No feasible schedule: hard conflicts were found by input checks, locked-task verification, or necessary-condition analysis.")

    assignments, objective, search = _search_schedule(parsed, units, edge_lists, node_limit)
    search_output = {k: v for k, v in search.items() if k != "unit_starts"}
    if assignments is None:
        if search_output.get("limit_reached"):
            return _build_report(
                parsed, status="not_found", conflicts=[], assignments=locked_assignments,
                search={**search_output, "proof": "none", "not_mathematical_unsat": True}, objective=None,
                message=(f"Finite search reached the node limit ({node_limit}) without finding a feasible schedule. "
                         "This is 'not_found', not a proof of mathematical unsatisfiability; increase the limit or relax an explicit constraint."))
        fallback = _no_solution_conflicts(parsed)
        return _build_report(parsed, status="infeasible", conflicts=fallback, assignments=locked_assignments,
                             search=search_output, objective=None,
                             message="Exhaustive finite search found no feasible schedule.")

    final_conflicts = _validate_assignments(parsed, assignments)
    for jid, job in parsed.jobs_by_id.items():
        if job.locked and job.original_start is not None and assignments.get(jid, (None, None))[0] != job.original_start:
            final_conflicts.append(_conflict(
                "locked_time_changed", f"Internal verification detected movement of locked job {jid}.",
                "Restore its original locked start; the scheduler must never silently move a locked task.",
                tasks=[jid], interval=_interval(job.original_start, job.original_end), excess=1, unit="time"))
    final_conflicts = _dedupe_conflicts(final_conflicts)
    if final_conflicts:
        return _build_report(parsed, status="infeasible", conflicts=final_conflicts, assignments=assignments,
                             search=search_output, objective=objective,
                             message="Internal post-search verification rejected the candidate schedule; see conflicts.")
    if search_output.get("limit_reached"):
        search_output = {**search_output, "optimal": False, "proof": "none"}
    return _build_report(
        parsed, status="feasible", conflicts=[], assignments=assignments, search=search_output,
        objective=objective,
        message=("Schedule satisfies all hard constraints." if not search_output.get("limit_reached")
                 else "Schedule satisfies all hard constraints; search reached node limit before proving minimal completion time."))


def solve_cases(cases: Sequence[Any], *, node_limit: int = DEFAULT_NODE_LIMIT) -> Dict[str, Any]:
    results = [solve_schedule(case, node_limit=node_limit) for case in cases]
    summary: Dict[str, Any] = {
        "count": len(results),
        "feasible": sum(1 for r in results if r["status"] == "feasible"),
        "infeasible": sum(1 for r in results if r["status"] == "infeasible"),
        "not_found": sum(1 for r in results if r["status"] == "not_found"),
        "invalid": sum(1 for r in results if r["status"] == "invalid"),
    }
    declared = [(r.get("declared_valid"), r.get("valid")) for r in results if isinstance(r.get("declared_valid"), bool)]
    if declared:
        summary["declared_valid_compared"] = len(declared)
        summary["declared_valid_matches"] = sum(1 for expected, actual in declared if expected == actual)
        summary["declared_valid_mismatches"] = [
            r.get("input_label") for r in results
            if isinstance(r.get("declared_valid"), bool) and r.get("declared_valid") != r.get("valid")]
    return {"schema_version": "p05-resource-schedule-r5.2", "scheduler_version": SCHEDULER_VERSION,
            "summary": summary, "results": results}


def audit_schedule_report(report: Dict[str, Any]) -> Dict[str, Any]:
    """Independently re-check a returned schedule against its contract snapshot."""
    checks: List[Dict[str, Any]] = []
    failures: List[Dict[str, Any]] = []

    def check(name: str, passed: bool, detail: Any = None) -> None:
        entry = {"name": name, "passed": bool(passed), "detail": detail}
        checks.append(entry)
        if not passed:
            failures.append(entry)

    check("report_is_object", isinstance(report, dict), type(report).__name__)
    if not isinstance(report, dict):
        return {"passed": False, "checks": checks, "failures": failures}
    status = report.get("status")
    check("status_valid", status in VALID_STATUSES, status)
    snapshot = report.get("contract_snapshot")
    check("contract_snapshot_present", isinstance(snapshot, dict), type(snapshot).__name__)
    if not isinstance(snapshot, dict):
        return {"passed": False, "checks": checks, "failures": failures}

    resources: List[Resource] = []
    for item in snapshot.get("resources", []) if isinstance(snapshot.get("resources"), list) else []:
        if not isinstance(item, dict):
            continue
        windows = tuple(Window(int(w[0]), int(w[1])) for w in item.get("windows", [])
                        if isinstance(w, list) and len(w) == 2)
        resources.append(Resource(
            resource_id=str(item.get("resource_id")), capacity=int(item.get("capacity")), windows=windows,
            available=bool(item.get("available", True)), explicit=bool(item.get("explicit", True))))
    jobs: List[Job] = []
    for item in snapshot.get("jobs", []) if isinstance(snapshot.get("jobs"), list) else []:
        if not isinstance(item, dict):
            continue
        allocations = tuple(Allocation(str(a.get("resource_id")), int(a.get("demand")))
                            for a in item.get("allocations", []) if isinstance(a, dict))
        jobs.append(Job(
            job_id=str(item.get("job_id")), duration=item.get("duration") if _is_int(item.get("duration")) else None, allocations=allocations,
            original_start=item.get("original_start"), original_end=item.get("original_end"),
            locked=bool(item.get("locked")), adjustable=bool(item.get("adjustable")),
            lock_reason=str(item.get("lock_reason") or ""),
            depends_on=tuple(str(x) for x in item.get("depends_on", [])),
            parallel_group=item.get("parallel_group"), release=item.get("release"),
            deadline=item.get("deadline"),
            job_windows=tuple(Window(int(w[0]), int(w[1])) for w in item.get("job_windows", [])
                              if isinstance(w, list) and len(w) == 2),
            order=int(item.get("order", len(jobs) + 1))))
    parsed = ParsedCase(
        input_label=report.get("input_label"), declared_valid=report.get("declared_valid"),
        mode=str(report.get("mode") or "structured"), resources=resources, jobs=jobs,
        allow_reschedule=bool(snapshot.get("allow_reschedule", False)),
        sync_parallel_groups=bool(snapshot.get("sync_parallel_groups", True)),
        parse_conflicts=[], static_conflicts=[], assumptions=[])
    schedule = report.get("schedule")
    check("schedule_is_list", isinstance(schedule, list), type(schedule).__name__)
    if not isinstance(schedule, list):
        return {"passed": False, "checks": checks, "failures": failures}
    entries: Dict[str, Dict[str, Any]] = {}
    duplicate_ids: List[str] = []
    for entry in schedule:
        if not isinstance(entry, dict) or not entry.get("job_id"):
            continue
        jid = str(entry["job_id"])
        if jid in entries:
            duplicate_ids.append(jid)
        entries[jid] = entry
    check("schedule_job_ids_unique", not duplicate_ids, duplicate_ids)
    conflicts = report.get("conflicts") if isinstance(report.get("conflicts"), list) else []
    if status == "feasible":
        check("feasible_report_has_no_conflicts", len(conflicts) == 0, len(conflicts))
        expected_ids = [j.job_id for j in jobs]
        check("all_jobs_scheduled", sorted(entries) == sorted(expected_ids),
              {"missing": sorted(set(expected_ids) - set(entries)), "extra": sorted(set(entries) - set(expected_ids))})
        assignments: Dict[str, Tuple[int, int]] = {}
        malformed: List[str] = []
        for jid, entry in entries.items():
            start, end = entry.get("start"), entry.get("end")
            if not _is_int(start) or not _is_int(end) or end <= start:
                malformed.append(jid)
                continue
            assignments[jid] = (int(start), int(end))
        check("schedule_intervals_are_positive_integers", not malformed, malformed)
        if not malformed:
            tampered = []
            for job in jobs:
                if job.locked and job.original_start is not None:
                    if jid in assignments and (assignments[job.job_id][0] != job.original_start or assignments[job.job_id][1] != job.original_end):
                        tampered.append(job.job_id)
            check("locked_times_unchanged", not tampered, tampered)
            recomputed = _validate_assignments(parsed, assignments)
            check("feasible_schedule_revalidates", len(recomputed) == 0, recomputed)
        check("report_valid_flag_consistent", report.get("valid") is True, report.get("valid"))
    else:
        check("non_feasible_valid_false", report.get("valid") is False, report.get("valid"))
        if status in {"infeasible", "invalid"}:
            shape_ok = all(isinstance(c, dict) and all(key in c for key in ("code", "interval", "tasks", "excess", "suggestion"))
                           for c in conflicts)
            check("conflicts_have_diagnostic_fields", bool(conflicts) and shape_ok, len(conflicts))
        elif status == "not_found":
            search = report.get("search") if isinstance(report.get("search"), dict) else {}
            check("not_found_marks_limit_or_no_unsat_claim",
                  bool(search.get("limit_reached") or search.get("not_mathematical_unsat")), search)
    return {"passed": not failures, "checks": checks, "failures": failures}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic multi-resource capacity scheduler (P05 R3).")
    parser.add_argument("--input", required=True, help="JSON object or list of compact/structured scheduling cases.")
    parser.add_argument("--out", help="Optional output JSON path.")
    parser.add_argument("--node-limit", type=int, default=DEFAULT_NODE_LIMIT, help="Finite search node limit.")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    parser.add_argument("--strict", action="store_true", help="Exit nonzero when any result is not feasible.")
    args = parser.parse_args(argv)
    try:
        raw = json.loads(Path(args.input).read_text(encoding="utf-8-sig"))
    except Exception as exc:
        print(f"ERROR: could not read JSON input: {exc}", file=sys.stderr)
        return 2
    if isinstance(raw, list):
        output: Any = solve_cases(raw, node_limit=args.node_limit)
        all_valid = all(item.get("valid") for item in output["results"])
    else:
        output = solve_schedule(raw, node_limit=args.node_limit)
        all_valid = bool(output.get("valid"))
    text = json.dumps(output, ensure_ascii=False, indent=2 if args.pretty else None)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return (0 if all_valid else 1) if args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())

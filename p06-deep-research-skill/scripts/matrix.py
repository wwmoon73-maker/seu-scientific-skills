#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P06 文献证据矩阵与冲突报告生成器（仅标准库，Python 3.9+）。

输入：与 audit.py 同源的 JSON 对象
  sources    {来源ID: {定位: 原文段落}}      必需
  claims     [{id, text, kind?, refs:[...]}]  必需
  screening  [{source, title, doi, year, study, record_type, decision, reason,
               duplicate_of?, sample_n?, bias?, ...}]  可选筛选记录
  case_id / question / limitations  可选
输出：
  evidence_matrix.csv  UTF-8 证据矩阵（每条引用一行，未被引用的来源单独成行）
  conflict_report.md   Markdown 冲突报告（相反结论、方向不一致、非可比差异、缺口）
  summary.json         机器可读计数、审计状态与输出清单

本程序只做机械核对：引文命中、字段齐备、条件可比、方向是否由材料明确给出、
研究是否独立。它不评价研究质量，不裁决冲突，不投票，不生成原文之外的引文。
退出码：0=已生成；1=输入或读写错误；2=已生成但结构审计未通过（含空材料）。
"""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import unicodedata
from collections import OrderedDict, defaultdict

try:
    import audit as _audit
except ImportError:  # 允许从任意工作目录调用
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import audit as _audit

MISSING = {"", "unknown", "n/a", "na", "nr", "not reported", "未报告", "未知",
           "不明确", "未提供", "无", "?"}
RECORD_TYPE = {
    "full": "全文", "full_text": "全文", "fulltext": "全文", "article": "全文",
    "全文": "全文", "abstract": "仅摘要", "abstract_only": "仅摘要",
    "仅摘要": "仅摘要", "preprint": "预印本", "预印本": "预印本", "": "未标注",
}
DECISION = {"include": "纳入", "included": "纳入", "纳入": "纳入",
            "exclude": "排除", "excluded": "排除", "排除": "排除",
            "pending": "待定", "undetermined": "待定", "待定": "待定", "": "未筛选"}
DIRECTION_ALIAS = {
    "favor": {"favor", "favour", "benefit", "beneficial", "effective", "efficacious",
              "protective", "superior", "有效", "改善", "获益", "优于", "优效", "有益", "有利"},
    "harm": {"harm", "harmful", "adverse", "inferior", "detrimental", "不利",
             "有害", "恶化", "劣于", "较差"},
    # 注意：无显著差异不等于无差异，未明确等效时按未知处理，需人工判断
    "null": {"null", "neutral", "no difference", "no-effect", "no effect",
             "无差异", "未见差异", "无效", "相当"},
}
DIRECTION_LABEL = {"favor": "有利", "harm": "不利", "null": "无差异", "unknown": "未知"}
WINDOW_UNITS = [
    (r"(\d+(?:\.\d+)?)\s*(?:-|\s)?(?:d|day|days|天|日)", 1.0, True),
    (r"(\d+(?:\.\d+)?)\s*(?:-|\s)?(?:w|wk|week|weeks|周|星期)", 7.0, True),
    (r"(\d+(?:\.\d+)?)\s*(?:-|\s)?(?:mo|month|months|月)", 30.0, False),
    (r"(\d+(?:\.\d+)?)\s*(?:-|\s)?(?:y|yr|year|years|年)", 365.0, False),
]
COMPARATOR_ALIAS = {"placebo": "安慰剂", "plc": "安慰剂", "sham": "安慰剂",
                    "standard of care": "标准治疗", "standard therapy": "标准治疗",
                    "usual care": "常规治疗", "no treatment": "无治疗"}
UNIT_ALIAS = {"％": "%", "每千人": "per 1000", "‰": "per 1000", "/1000": "per 1000",
              "每百人": "%", "percentage": "%"}
COMPARISON_FIELDS = (("outcome", "结局"), ("population", "人群"),
                     ("comparator", "对照"), ("unit", "单位"), ("window", "时间窗"))


def norm_key(value):
    """归一化比较键：全半角、空白、首尾标点。保留大小写（单位区分大小写）。"""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    text = " ".join(text.split())
    return text.strip(" \t\r\n。；;，,、")


def is_missing(value):
    return norm_key(value).casefold() in {m.casefold() for m in MISSING}


def display(value, default=""):
    if value is None or is_missing(value):
        return default
    return " ".join(str(value).split())


def map_alias(value, table):
    key = norm_key(value)
    if not key:
        return "", key
    hit = table.get(key.casefold())
    return (hit if hit else key), key


def direction_of(value):
    """把材料给出的方向词归一为 favor/harm/null/unknown。不做语义推断。"""
    if value is None:
        return "unknown"
    key = norm_key(value).casefold()
    if not key or key in {m.casefold() for m in MISSING}:
        return "unknown"
    for name, words in DIRECTION_ALIAS.items():
        if key in words:
            return name
    return "unknown"


def parse_window(value):
    """返回 (天数, 是否精确, 说明)。月/年换算视为近似，不用于判定冲突。"""
    if is_missing(value):
        return None, False, "缺失"
    text = norm_key(value).casefold()
    for word in ("随访期", "观察期", "随访", "时间窗", "follow-up", "follow up", "window"):
        text = text.replace(word, " ")
    text = " ".join(text.split()).strip("第")
    if not text:
        return None, False, "缺失"
    for pattern, factor, exact in WINDOW_UNITS:
        match = re.fullmatch(pattern, text)
        if match:
            days = float(match.group(1)) * factor
            return days, exact, ("精确" if exact else "近似换算")
    return None, False, "无法解析"


def window_label(value, days, exact):
    if is_missing(value):
        return "未报告"
    if days is None:
        return display(value) + "（无法解析）"
    return "%g%s" % (days, "天" if exact else "天（近似）")


def load_json(path):
    with open(path, encoding="utf-8-sig") as handle:
        return json.load(handle)


def as_source_table(sources):
    """兼容 {id:{loc:text}} 与 {id:"text"} 两种写法，返回 {id:{loc:text}}。"""
    table = OrderedDict()
    for sid in sorted(sources, key=lambda x: str(x)):
        value = sources[sid]
        if isinstance(value, dict):
            table[str(sid)] = OrderedDict(
                (str(loc), "" if val is None else str(val)) for loc, val in value.items())
        else:
            table[str(sid)] = {"": "" if value is None else str(value)}
    return table


def load_case(path):
    """读取可选 case.json，仅用于回填 case_id 与 output_contract，不替代 result.json。"""
    if not path:
        return {}
    data = load_json(path)
    if not isinstance(data, dict):
        raise ValueError("case.json 必须是对象")
    return data
COLUMNS = [
    ("claim_id", "判断ID"), ("claim_kind", "判断类型"), ("claim_text", "判断原文"),
    ("source", "来源ID"), ("title", "来源标题"), ("year", "年份"), ("doi", "DOI"),
    ("record_type", "记录类型"), ("study", "独立研究ID"), ("dedup_role", "研究去重"),
    ("dedup_map", "重复映射"), ("decision", "筛选决定"), ("reason", "纳排理由"),
    ("locator", "定位"), ("quote", "摘录"), ("verify", "引文核验"),
    ("question", "比较问题"), ("outcome", "结局"), ("population", "人群"),
    ("comparator", "对照"), ("unit", "单位"), ("window_raw", "时间窗(原文)"),
    ("window_norm", "时间窗(统一)"), ("direction_raw", "方向(原文)"),
    ("direction", "方向(统一)"), ("effect", "效应值"), ("effect_ci", "区间"),
    ("sample_n", "样本量"), ("group_id", "比较组ID"), ("conflict_id", "冲突组ID"),
    ("conflict_mark", "冲突标记"), ("conflict_note", "冲突说明"),
    ("bias", "偏倚(材料)"), ("note", "备注"),
]
DECISION_RANK = {"纳入": 0, "待定": 1, "未筛选": 2, "排除": 3}
TYPE_RANK = {"全文": 0, "预印本": 1, "仅摘要": 2, "未标注": 3}
DEFAULT_RECORD = {
    "source": "", "title": "", "doi": "", "year": "", "study": "",
    "record_type": "", "decision": "未筛选", "reason": "缺少筛选记录",
    "duplicate_of": "", "sample_n": "", "bias": "", "design": "",
    "authors": "", "institution": "", "enrollment": "", "notes": "",
}


def default_record(sid):
    record = dict(DEFAULT_RECORD)
    record["source"] = sid
    return record


def build_records(data, sources):
    """合并来源表与筛选记录；未登记筛选的来源标记为未筛选，而不是排除。"""
    records = OrderedDict((sid, default_record(sid)) for sid in sources)
    screening = data.get("screening") or data.get("records") or []
    if not isinstance(screening, list):
        raise ValueError("screening 必须是数组")
    for item in screening:
        if not isinstance(item, dict):
            continue
        sid = display(item.get("source"))
        if not sid:
            continue
        record = records.setdefault(sid, default_record(sid))
        for field in DEFAULT_RECORD:
            if field == "source":
                continue
            value = item.get(field)
            if value not in (None, "") and not is_missing(value):
                record[field] = value
        if is_missing(item.get("reason")):
            record.setdefault("reason", "")
        if record.get("decision") == "未筛选" and not is_missing(item.get("decision")):
            record["decision"] = item.get("decision")
    for record in records.values():
        record["record_type"] = RECORD_TYPE.get(
            norm_key(record.get("record_type")).casefold(),
            "未标注" if is_missing(record.get("record_type")) else display(record["record_type"]))
        decision = record.get("decision")
        record["decision"] = DECISION.get(
            norm_key(decision).casefold(),
            "未筛选" if is_missing(decision) else display(decision))
    return records


def resolve_dedup(records):
    """按独立研究归并重复报告，返回 {来源ID: {study, role, map_to, group}}。"""
    resolved = {}
    for sid, record in records.items():
        study = "" if is_missing(record.get("study")) else norm_key(record["study"])
        if not study and not is_missing(record.get("duplicate_of")):
            target = display(record["duplicate_of"])
            if target in records and not is_missing(records[target].get("study")):
                study = norm_key(records[target]["study"])
        resolved[sid] = study
    groups = defaultdict(list)
    for sid, study in resolved.items():
        if study:
            groups[study].append(sid)
    info = {}
    for study, members in groups.items():
        members.sort(key=lambda s: (DECISION_RANK.get(records[s]["decision"], 9),
                                    TYPE_RANK.get(records[s]["record_type"], 9), s))
        head = members[0]
        for sid in members:
            info[sid] = {"study": study, "map_to": head if sid != head else "",
                         "role": ("代表报告" if sid == head else "重复报告")
                         if len(members) > 1 else "独立报告",
                         "group": study}
    for sid, study in resolved.items():
        if not study:
            info[sid] = {"study": "", "map_to": "", "role": "未知", "group": ""}
    return info


def comparison_of(ref):
    """提取比较条件。返回 (显示值字典, 归一键字典, 缺失字段列表)。"""
    shown, keys, missing = {}, {}, []
    for field, label in COMPARISON_FIELDS:
        raw = ref.get(field)
        if field == "comparator":
            norm, _ = map_alias(raw, COMPARATOR_ALIAS)
        elif field == "unit":
            norm, _ = map_alias(raw, UNIT_ALIAS)
        else:
            norm = norm_key(raw)
        shown[field] = display(raw, "未报告")
        if is_missing(raw) or not norm:
            missing.append(label)
            keys[field] = ""
        else:
            keys[field] = norm
    return shown, keys, missing


def verify_ref(sources, ref):
    """返回 (核验标记, 说明)。只做原文包含检查，不判断语义。"""
    sid = display(ref.get("source"))
    locator = display(ref.get("locator"))
    quote = " ".join(str(ref.get("quote") or "").split())
    if not sid or sid not in sources:
        return "来源缺失", "来源ID未在 sources 中登记"
    passage_map = sources[sid]
    if locator not in passage_map:
        return "定位缺失", "定位不在来源的段落表中"
    passage = " ".join(passage_map[locator].split())
    if not quote:
        return "引文为空", "quote 为空"
    if quote not in passage:
        return "引文未命中", "quote 不是该定位段落的子串"
    return "命中", ""


def build_items(data, sources):
    records = build_records(data, sources)
    dedup = resolve_dedup(records)
    items, rows = [], []
    claims = data.get("claims") or []
    for claim in claims:
        if not isinstance(claim, dict):
            continue
        cid = display(claim.get("id"))
        refs = claim.get("refs") or []
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            sid = display(ref.get("source"))
            record = records.get(sid)
            if record is None:
                record = default_record(sid)
                record["decision"] = "来源缺失"
                record["reason"] = "来源ID未在 sources 登记"
            info = dedup.get(sid, {"study": "", "map_to": "", "role": "来源缺失", "group": ""})
            mark, note = verify_ref(sources, ref)
            shown, keys, missing = comparison_of(ref)
            days, exact, wnote = parse_window(ref.get("window"))
            direction = direction_of(ref.get("direction"))
            if is_missing(ref.get("direction")):
                direction_note = "材料未给出方向"
            elif direction == "unknown":
                direction_note = "方向词不在可识别词表，需人工确认"
            else:
                direction_note = "材料明确给出"
            window_key = ("days", days, exact) if days is not None else ("raw", keys["window"])
            question = display(ref.get("question") or claim.get("question"), "")
            row = {
                "claim_id": cid,
                "claim_kind": display(claim.get("kind"), "未标注"),
                "claim_text": display(claim.get("text")),
                "source": sid,
                "title": display(record.get("title")),
                "year": display(record.get("year")),
                "doi": display(record.get("doi")),
                "record_type": record.get("record_type") or "未标注",
                "study": info["study"],
                "dedup_role": info["role"],
                "dedup_map": display(info["map_to"]),
                "decision": record.get("decision", "未筛选"),
                "reason": display(record.get("reason")),
                "locator": display(ref.get("locator")),
                "quote": display(ref.get("quote")),
                "verify": mark,
                "question": question,
                "outcome": shown["outcome"], "population": shown["population"],
                "comparator": shown["comparator"], "unit": shown["unit"],
                "window_raw": shown["window"],
                "window_norm": window_label(ref.get("window"), days, exact),
                "direction_raw": display(ref.get("direction"), "未报告"),
                "direction": DIRECTION_LABEL[direction],
                "effect": display(ref.get("effect")),
                "effect_ci": display(ref.get("ci")),
                "sample_n": display(ref.get("n") or record.get("sample_n")),
                "group_id": "", "conflict_id": "", "conflict_mark": "", "conflict_note": "",
                "bias": display(record.get("bias"), "未提供"),
                "note": "；".join(x for x in (
                    direction_note, wnote if wnote != "精确" else "",
                    record.get("notes")) if x),
            }
            item = {
                "row": row, "claim_id": cid, "source": sid, "study": info["study"],
                "direction": direction, "missing": missing, "verify": mark,
                "window_key": window_key, "window_raw": shown["window"],
                "window_days": days, "window_exact": exact, "record_type": row["record_type"],
                "group_key": (question, keys["outcome"], keys["population"],
                              keys["comparator"], keys["unit"]) if not missing else None,
                "question": question,
            }
            items.append(item)
            rows.append(row)
        if not refs:
            rows.append({
                "claim_id": cid, "claim_kind": display(claim.get("kind"), "未标注"),
                "claim_text": display(claim.get("text")), "source": "", "title": "",
                "year": "", "doi": "", "record_type": "", "study": "", "dedup_role": "",
                "dedup_map": "", "decision": "", "reason": "", "locator": "", "quote": "",
                "verify": "无引用", "question": display(claim.get("question"), ""),
                "outcome": "", "population": "", "comparator": "", "unit": "",
                "window_raw": "", "window_norm": "", "direction_raw": "", "direction": "",
                "effect": "", "effect_ci": "", "sample_n": "", "group_id": "",
                "conflict_id": "", "conflict_mark": "", "conflict_note": "",
                "bias": "", "note": "判断没有任何证据引用，应补证据或撤回",
            })
    return records, dedup, items, rows
def analyze(records, items):
    """按比较问题与时间窗分组，只在独立研究、条件可比、方向明确时标记冲突。"""
    for item in items:
        item["record"] = records.get(item["source"], default_record(item["source"]))
    buckets = defaultdict(list)
    for index, item in enumerate(items):
        # 只有引文命中的证据才参与比较与冲突判定，避免未核验引用制造冲突
        if item["group_key"] is not None and item["verify"] == "命中" and item["record"].get("decision") not in ("排除","待定"):
            buckets[item["group_key"]].append(index)
    conflicts, noncomp = [], []
    for group_key in sorted(buckets, key=lambda k: tuple(str(x) for x in k)):
        members = buckets[group_key]
        partitions = defaultdict(list)
        for index in members:
            partitions[items[index]["window_key"]].append(index)
        windows = sorted(partitions, key=lambda w: str(w))
        if len(windows) > 1:
            studies = sorted({items[i]["study"] for i in members if items[i]["study"]})
            if len(studies) >= 2:
                labels = {w: (items[partitions[w][0]]["window_raw"] or "未报告") for w in windows}
                depth = {w: len({items[i]["study"] for i in partitions[w] if items[i]["study"]})
                         for w in windows}
                best = max(depth.values())
                majority = [w for w in windows if depth[w] == best]
                minority = [w for w in windows if w not in majority]
                marked = [i for w in minority for i in partitions[w]] if minority else members
                noncomp.append({
                    "id": "NG%02d" % (len(noncomp) + 1), "kind": "随访不同",
                    "group_key": group_key, "windows": [labels[w] for w in windows],
                    "items": marked, "studies": studies,
                    "note": "同一比较问题下随访窗口不同（%s）；仅标出与多数窗口不一致的报告，"
                            "不并入同一冲突" % "、".join(labels[w] for w in windows),
                })
        for window in windows:
            partition = partitions[window]
            by_study = defaultdict(set)
            for index in partition:
                item = items[index]
                if item["study"] and item["direction"] != "unknown":
                    by_study[item["study"]].add(item["direction"])
            internal = sorted(s for s, d in by_study.items() if len(d) > 1)
            usable = {s: sorted(d)[0] for s, d in by_study.items() if len(d) == 1}
            directions = set(usable.values())
            unknown_here = [i for i in partition
                            if not items[i]["study"] or items[i]["direction"] == "unknown"]
            if internal:
                chosen = [i for i in partition if items[i]["study"] in internal]
                conflicts.append({
                    "id": "CG%02d" % (len(conflicts) + 1), "kind": "internal",
                    "mark": "同研究内部方向不一致",
                    "group_key": group_key, "window": window,
                    "items": chosen, "studies": internal,
                    "directions": sorted({items[i]["direction"] for i in chosen}),
                    "note": "同一独立研究报告内出现不同方向，先回原文核对提取，暂不参与跨研究冲突判定",
                })
            if len(usable) >= 2 and {"favor", "harm"} <= directions:
                chosen = [i for i in partition if items[i]["study"] in usable]
                conflicts.append({
                    "id": "CG%02d" % (len(conflicts) + 1), "kind": "opposite",
                    "mark": "相反结论",
                    "group_key": group_key, "window": window,
                    "items": chosen, "studies": sorted(usable),
                    "directions": sorted(directions),
                    "note": "同一比较问题、条件可比的独立研究给出相反方向",
                })
            elif len(usable) >= 2 and len(directions) >= 2:
                chosen = [i for i in partition if items[i]["study"] in usable]
                conflicts.append({
                    "id": "CG%02d" % (len(conflicts) + 1), "kind": "disagreement",
                    "mark": "方向不一致",
                    "group_key": group_key, "window": window,
                    "items": chosen, "studies": sorted(usable),
                    "directions": sorted(directions),
                    "note": "方向不同但并非有利/不利相反（例如一组无差异），需人工判断是否构成冲突",
                })
            elif len(usable) >= 2 and unknown_here:
                noncomp.append({
                    "id": "NG%02d" % (len(noncomp) + 1), "kind": "方向未知",
                    "group_key": group_key, "windows": [items[partition[0]]["window_raw"] or "未报告"],
                    "items": unknown_here,
                    "studies": sorted({items[i]["study"] for i in partition if items[i]["study"]}),
                    "note": "存在方向未由材料给出的研究，未纳入冲突判定，也不视为无效",
                })
    for conflict in conflicts:
        for index in conflict["items"]:
            row = items[index]["row"]
            row["conflict_id"] = conflict["id"]
            row["conflict_mark"] = conflict["mark"]
            row["conflict_note"] = conflict["note"]
    for entry in noncomp:
        for index in entry["items"]:
            row = items[index]["row"]
            if not row["conflict_id"]:
                row["conflict_id"] = entry["id"]
                row["conflict_mark"] = "非可比（%s）" % entry["kind"]
                row["conflict_note"] = entry["note"]
    for number,key in enumerate(sorted(buckets,key=lambda k:tuple(map(str,k))),1):
        for index in buckets[key]:
            items[index]["row"]["group_id"]="G%02d" % number
    return conflicts, noncomp


def collect_gaps(records, items, conflicts, noncomp):
    cited = {item["source"] for item in items}
    gaps = OrderedDict()
    gaps["未被任何判断引用的来源"] = [sid for sid in records if sid not in cited]
    gaps["缺少筛选记录的来源"] = [sid for sid, r in records.items() if r["decision"] == "未筛选"]
    gaps["独立研究未知的来源"] = [sid for sid, r in records.items() if not r.get("study")]
    gaps["引文未命中或来源缺失"] = [
        "%s/%s/%s" % (i["claim_id"], i["source"], i["row"]["locator"])
        for i in items if i["verify"] != "命中"]
    gaps["方向未由材料给出的引用"] = [
        "%s/%s" % (i["claim_id"], i["source"]) for i in items if i["direction"] == "unknown"]
    gaps["比较字段缺失的引用"] = [
        "%s/%s（缺 %s）" % (i["claim_id"], i["source"], "、".join(i["missing"]))
        for i in items if i["missing"]]
    gaps["仅摘要来源"] = [sid for sid, r in records.items() if r["record_type"] == "仅摘要"]
    gaps["相反结论组"] = [c["id"] for c in conflicts if c["kind"] == "opposite"]
    gaps["方向不一致组"] = [c["id"] for c in conflicts if c["kind"] == "disagreement"]
    gaps["非可比差异组"] = ["%s（%s）" % (n["id"], n["kind"]) for n in noncomp]
    return gaps


def make_counts(records, dedup, items, conflicts, noncomp, claims):
    decisions = defaultdict(int)
    for record in records.values():
        decisions[record["decision"]] += 1
    studies = {info["study"] for info in dedup.values() if info["study"]}
    verify = defaultdict(int)
    for item in items:
        verify[item["verify"]] += 1
    return OrderedDict([
        ("records", len(records)),
        ("records_screened", sum(1 for r in records.values() if r["decision"] != "未筛选")),
        ("independent_studies", len(studies)),
        ("records_unknown_study", sum(1 for info in dedup.values() if not info["study"])),
        ("duplicate_reports", sum(1 for info in dedup.values() if info["role"] == "重复报告")),
        ("decision_include", decisions.get("纳入", 0)),
        ("decision_exclude", decisions.get("排除", 0)),
        ("decision_pending", decisions.get("待定", 0)),
        ("decision_unscreened", decisions.get("未筛选", 0)),
        ("abstract_only_records", sum(1 for r in records.values() if r["record_type"] == "仅摘要")),
        ("claims", len(claims)),
        ("claim_refs", len(items)),
        ("quote_hit", verify.get("命中", 0)),
        ("quote_miss", verify.get("引文未命中", 0)),
        ("source_missing", verify.get("来源缺失", 0)),
        ("locator_missing", verify.get("定位缺失", 0)),
        ("quote_empty", verify.get("引文为空", 0)),
        ("direction_unknown", sum(1 for i in items if i["direction"] == "unknown")),
        ("comparison_fields_missing", sum(1 for i in items if i["missing"])),
        ("conflict_opposite_groups", sum(1 for c in conflicts if c["kind"] == "opposite")),
        ("conflict_disagreement_groups", sum(1 for c in conflicts if c["kind"] == "disagreement")),
        ("conflict_internal_groups", sum(1 for c in conflicts if c["kind"] == "internal")),
        ("noncomparable_groups", len(noncomp)),
    ])


COUNT_LABELS = OrderedDict([
    ("records", "来源记录数（文献数）"), ("records_screened", "已有筛选记录的来源"),
    ("independent_studies", "独立研究/队列数"), ("records_unknown_study", "研究归属未知的来源"),
    ("duplicate_reports", "重复报告数"), ("decision_include", "纳入"),
    ("decision_exclude", "排除"), ("decision_pending", "待定"),
    ("decision_unscreened", "未筛选"), ("abstract_only_records", "仅摘要来源"),
    ("claims", "判断数"), ("claim_refs", "证据行数（引用条数）"),
    ("quote_hit", "引文命中"), ("quote_miss", "引文未命中"),
    ("source_missing", "来源缺失"), ("locator_missing", "定位缺失"),
    ("quote_empty", "引文为空"), ("direction_unknown", "方向未知引用"),
    ("comparison_fields_missing", "比较字段缺失引用"),
    ("conflict_opposite_groups", "相反结论组"), ("conflict_disagreement_groups", "方向不一致组"),
    ("conflict_internal_groups", "同研究内部不一致组"), ("noncomparable_groups", "非可比差异组"),
])


AUDIT_HINTS = (
    ("check ", "该判断的引文未能在指定来源与定位的段落中命中，或来源/定位不存在"),
    ("no evidence ", "该判断没有任何证据引用，应补证据或撤回判断"),
    ("invalid claim ", "判断 ID 为空或重复，或判断正文为空"),
    ("insufficient studies ", "合并判断引用的独立研究少于两项"),
    ("duplicate study ", "同一合并判断中重复出现同一独立研究，应去重"),
    ("missing ", "合并判断缺少结局、单位、人群、对照或时间窗字段"),
    ("incompatible ", "合并判断的字段取值不一致，不能直接合并"),
    ("empty review", "材料为空，没有任何判断"),
)


def explain_error(error):
    text = str(error)
    for prefix, hint in AUDIT_HINTS:
        if text.startswith(prefix):
            return hint
    return "需回原文核对"


def md_cell(value):
    text = display(value, "—")
    return str(text).replace("|", "\\|").replace("\n", " ")


def md_table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |",
             "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(md_cell(c) for c in row) + " |")
    return "\n".join(lines)
def describe_group(group_key):
    question, outcome, population, comparator, unit = group_key
    parts = []
    if question:
        parts.append("比较问题=" + question)
    parts += ["结局=" + outcome, "人群=" + population, "对照=" + comparator, "单位=" + unit]
    return "｜".join(parts)


def side_rows(conflict, items):
    rows = []
    for index in conflict["items"]:
        item = items[index]
        row = item["row"]
        record = item["record"]
        design_bias = "；".join(x for x in (display(record.get("design")),
                                            display(record.get("bias"))) if x)
        rows.append([DIRECTION_LABEL[item["direction"]], item["study"] or "未知",
                     item["source"], row["locator"], row["quote"], row["effect"],
                     row["record_type"], design_bias or "未提供"])
    rows.sort(key=lambda r: ({"favor": 0, "harm": 1, "null": 2}.get(
        [k for k, v in DIRECTION_LABEL.items() if v == r[0]][0], 3), str(r[1])))
    return rows


def render_conflict(conflict, items):
    first = items[conflict["items"][0]]
    row = first["row"]
    record = first["record"]
    lines = ["### %s　%s" % (conflict["id"], conflict["mark"]), ""]
    lines.append("比较条件：%s｜时间窗：%s" % (describe_group(conflict["group_key"]),
                                              row["window_norm"]))
    lines.append("")
    lines.append(md_table(["方向", "独立研究", "来源ID", "定位", "原文摘录", "效应值",
                           "记录类型", "设计/偏倚"], side_rows(conflict, items)))
    lines.append("")
    bias = display(record.get("bias"))
    bias_status = "材料未提供" if not bias else "材料提供"
    if row["record_type"] == "仅摘要" and not bias:
        bias_status = "未知（仅摘要，不得推定偏倚低）"
    design = display(record.get("design"))
    sample = display(row.get("sample_n"), "未报告")
    lines.append("解释差异的核对项：")
    lines.append("")
    lines.append(md_table(["核对项", "状态", "材料中的取值"], [
        ["人群", "一致（归一化后）", row["population"]],
        ["对照", "一致（归一化后）", row["comparator"]],
        ["结局", "一致（归一化后）", row["outcome"]],
        ["单位", "一致（归一化后）", row["unit"]],
        ["时间窗", "一致", row["window_norm"]],
        ["研究设计（首条研究）", "材料未提供" if not design else "材料提供", design],
        ["偏倚风险（首条研究）", bias_status, bias],
        ["样本量", "材料未提供" if sample == "未报告" else "材料提供", sample],
    ]))
    lines.append("")
    lines.append("**人工判断区（程序不代填，不投票）**")
    lines.append("")
    lines.append("- 权重理由：未判定。需依据设计、样本量、偏倚与效应精度人工给出。")
    lines.append("- 反证：未判定。双方已并列；已查范围内未见反证时应写明检索范围。")
    lines.append("- 撤掉最强证据后结论是否改变：未判定。")
    lines.append("- 说明：字段一致只说明字符串可比，不证明研究设计、样本重叠或统计异质性可比。")
    lines.append("")
    return "\n".join(lines)


def render_case(case):
    if not case:
        return ""
    lines = ["## 0　案例标识与输出合同", ""]
    lines.append("- case_id：`%s`" % display(case.get("case_id"), "未提供"))
    contract = case.get("output_contract")
    if isinstance(contract, (dict, list)):
        lines.append("- output_contract：`%s`" % json.dumps(contract, ensure_ascii=False))
    else:
        lines.append("- output_contract：`%s`" % display(contract, "未提供"))
    lines.append("- 本报告、证据矩阵和 summary.json 都是附加文件，**不能替代**按原合同生成的 result.json。")
    lines.append("")
    return "\n".join(lines)


def render_report(data, sources, records, dedup, items, conflicts, noncomp, gaps,
                  counts, audit_errors, case, input_name, digest):
    claims = data.get("claims") or []
    lines = ["# 文献证据冲突报告", ""]
    lines.append("> 本报告由 matrix.py 机械生成：只核对引文命中、字段齐备、条件可比、"
                 "方向是否由材料明确给出、研究是否独立；不评价研究质量，不裁决冲突，不投票。")
    lines.append("> 输入：`%s`（SHA-256 前 16 位 `%s`）｜来源 %d 条｜判断 %d 条｜证据行 %d 条"
                 % (input_name, digest, len(records), len(claims), len(items)))
    lines.append("")
    case_block = render_case(case)
    if case_block:
        lines.append(case_block)
    lines.append("## 1　概览")
    lines.append("")
    lines.append(md_table(["指标", "数量"], [[label, counts[key]] for key, label in COUNT_LABELS.items()]))
    lines.append("")
    if not records and not claims:
        lines.append("**状态：空材料。** 输入没有来源和判断，未生成任何证据行；"
                     "这是材料缺失，不是“没有证据支持某结论”。")
        lines.append("")
    lines.append("说明：文献数按来源记录计，独立研究数按归并后的队列计；重复报告保留映射，"
                 "不重复计为独立证据；研究归属未知计入未知数，不按无效处理。")
    lines.append("")
    lines.append("## 2　结构审计")
    lines.append("")
    if audit_errors:
        lines.append("审计未通过，共 %d 项。矩阵仍已生成，但下列引用需回原文修复或撤回：" % len(audit_errors))
        lines.append("")
        for error in audit_errors:
            lines.append("- `%s`：%s" % (md_cell(error), explain_error(error)))
    else:
        lines.append("audit.py 检查通过：判断 ID 唯一、均有证据、合并字段齐备、引文可在定位段落命中。"
                     "字符串命中不证明语义成立。")
    lines.append("")
    lines.append("## 3　研究去重与独立计数")
    lines.append("")
    groups = OrderedDict()
    for sid, info in dedup.items():
        groups.setdefault(info["study"] or "（未知）", []).append(sid)
    table = []
    for study, members in groups.items():
        head = [s for s in members if dedup[s]["role"] == "代表报告"]
        head = head[0] if head else members[0]
        dups = [s for s in members if s != head]
        record = records.get(head, {})
        table.append([study, head, "、".join(dups) if dups else "—",
                      record.get("record_type", ""), record.get("decision", ""),
                      record.get("reason", "")])
    lines.append(md_table(["独立研究", "代表报告", "重复报告", "记录类型", "筛选决定", "纳排理由"], table))
    lines.append("")
    opposite = [c for c in conflicts if c["kind"] == "opposite"]
    disagree = [c for c in conflicts if c["kind"] == "disagreement"]
    internal = [c for c in conflicts if c["kind"] == "internal"]
    lines.append("## 4　相反结论")
    lines.append("")
    lines.append("标记条件：同一比较问题（结局、人群、对照、单位、时间窗归一化后相同）、"
                 "不同独立研究、方向由材料明确给出，且同时出现有利与不利。")
    lines.append("")
    if opposite:
        for conflict in opposite:
            lines.append(render_conflict(conflict, items))
    else:
        lines.append("已查范围内未发现满足上述条件的相反结论。这不等于不存在冲突："
                     "方向未给出、随访不同或字段缺失的研究列在第 6 节。")
        lines.append("")
    lines.append("## 5　方向不一致但非相反")
    lines.append("")
    if disagree:
        for conflict in disagree:
            lines.append(render_conflict(conflict, items))
    else:
        lines.append("无。")
        lines.append("")
    if internal:
        lines.append("### 同一研究报告内部方向不一致")
        lines.append("")
        for conflict in internal:
            lines.append("- `%s`：%s" % (conflict["id"], conflict["note"]))
            for row in side_rows(conflict, items):
                lines.append("  - %s｜%s｜%s｜%s" % (row[0], row[1], row[2], row[3]))
        lines.append("")
    lines.append("## 6　非可比差异与未知项")
    lines.append("")
    lines.append("这些差异不并入冲突判定，也不视为无效证据；需要统一随访、补齐字段或回原文确认方向后再比较。")
    lines.append("")
    if noncomp:
        lines.append(md_table(["编号", "类型", "比较条件", "涉及研究", "说明"], [
            [n["id"], n["kind"], describe_group(n["group_key"]),
             "、".join(n["studies"]) or "未知", n["note"]] for n in noncomp]))
    else:
        lines.append("无。")
    lines.append("")
    lines.append("## 7　证据缺口与引用核验")
    lines.append("")
    gap_rows = [[name, "；".join(values) if values else "无"] for name, values in gaps.items()]
    lines.append(md_table(["缺口类型", "条目"], gap_rows))
    lines.append("")
    lines.append("## 8　研究空白（仅限已查范围）")
    lines.append("")
    lines.append("以上缺口是检索与提取覆盖的空白，不是关于研究问题本身的科学结论。"
                 "未引用的来源需说明是未读、排除还是遗漏；方向未知需回原文确认，不能默认为无效。")
    lines.append("")
    limitations = data.get("limitations") or []
    if limitations:
        lines.append("输入中声明的材料边界：")
        lines.append("")
        for item in limitations:
            lines.append("- %s" % md_cell(item))
        lines.append("")
    lines.append("## 9　边界声明")
    lines.append("")
    lines.append("- 摘录全部来自输入 sources，程序不改写、不补写、不生成原文之外的引文。")
    lines.append("- 冲突双方并列呈现，程序不给出胜负、不计算合并效应、不自动投票。")
    lines.append("- 字段一致仅为字符串层面的可比，设计、样本重叠与统计异质性仍需人工核对。")
    lines.append("- 仅摘要来源不推定偏倚低；来源缺失、引文未命中与仅摘要分别标注。")
    lines.append("")
    return "\n".join(lines)


def write_csv(path, rows, encoding):
    with open(path, "w", encoding=encoding, newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow([header for _, header in COLUMNS])
        for row in rows:
            writer.writerow([row.get(key, "") for key, _ in COLUMNS])


def main(argv=None):
    parser = argparse.ArgumentParser(description="生成文献证据矩阵与冲突报告")
    parser.add_argument("input", help="audit.json 同源 JSON")
    parser.add_argument("--out", default="out", help="输出目录")
    parser.add_argument("--matrix", default="evidence_matrix.csv")
    parser.add_argument("--report", default="conflict_report.md")
    parser.add_argument("--summary", default="summary.json")
    parser.add_argument("--case", default=None, help="可选 case.json，仅回填 case_id 与合同")
    parser.add_argument("--sources-index", default=None, help="可选 sources_index.json，自动合并原文段落避免手抄")
    parser.add_argument("--encoding", default="utf-8-sig", choices=["utf-8", "utf-8-sig"])
    args = parser.parse_args(argv)
    try:
        data = load_json(args.input)
        if not isinstance(data, dict):
            raise ValueError("输入必须是 JSON 对象")
        if "claims" not in data:
            raise ValueError("输入缺少 claims")
        if "sources" not in data:
            data["sources"] = {}
        if args.sources_index:
            idx_obj = load_json(args.sources_index)
            merged = {k: dict(v) for k, v in (idx_obj.get("sources") or {}).items() if isinstance(v, dict)}
            for sid, locs in (data.get("sources") or {}).items():
                if isinstance(locs, dict):
                    merged.setdefault(sid, {}).update(locs)
            data["sources"] = merged
        sources = as_source_table(data.get("sources") or {})
        claims = data.get("claims")
        if not isinstance(claims, list):
            raise ValueError("claims 必须是数组")
        case = load_case(args.case)
    except Exception as exc:
        print("输入错误：%s" % exc, file=sys.stderr)
        return 1
    try:
        audit_errors = _audit.audit(data)
    except Exception as exc:
        audit_errors = ["审计器异常：%s" % exc]
    records, dedup, items, rows = build_items(data, sources)
    for sid in records:
        if sid not in {item["source"] for item in items}:
            record = records[sid]
            info = dedup.get(sid, {})
            rows.append({
                "claim_id": "", "claim_kind": "", "claim_text": "（未被任何判断引用）",
                "source": sid, "title": display(record.get("title")),
                "year": display(record.get("year")), "doi": display(record.get("doi")),
                "record_type": record.get("record_type", ""),
                "study": info.get("study", ""), "dedup_role": info.get("role", ""),
                "dedup_map": display(info.get("map_to")), "decision": record.get("decision", ""),
                "reason": display(record.get("reason")), "locator": "", "quote": "",
                "verify": "未被引用", "question": "", "outcome": "", "population": "",
                "comparator": "", "unit": "", "window_raw": "", "window_norm": "",
                "direction_raw": "", "direction": "", "effect": "", "effect_ci": "",
                "sample_n": display(record.get("sample_n")), "group_id": "", "conflict_id": "",
                "conflict_mark": "", "conflict_note": "", "bias": display(record.get("bias"), "未提供"),
                "note": "来源已登记但无判断引用",
            })
    conflicts, noncomp = analyze(records, items)
    gaps = collect_gaps(records, items, conflicts, noncomp)
    counts = make_counts(records, dedup, items, conflicts, noncomp, claims)
    with open(args.input, "rb") as handle:
        digest = hashlib.sha256(handle.read()).hexdigest()[:16]
    status = "ok"
    if not records and not claims:
        status = "empty_material"
    elif audit_errors:
        status = "audit_failed"
    outdir = args.out
    try:
        os.makedirs(outdir, exist_ok=True)
        matrix_path = os.path.join(outdir, args.matrix)
        report_path = os.path.join(outdir, args.report)
        summary_path = os.path.join(outdir, args.summary)
        write_csv(matrix_path, rows, args.encoding)
        report = render_report(data, sources, records, dedup, items, conflicts, noncomp,
                               gaps, counts, audit_errors, case,
                               os.path.basename(args.input), digest)
        with open(report_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(report)
        summary = OrderedDict([
            ("input", OrderedDict([
                ("file", os.path.basename(args.input)), ("sha256_16", digest),
                ("case_id", display((case or {}).get("case_id") or data.get("case_id"))),
                ("sources", len(records)), ("claims", len(claims)), ("claim_refs", len(items)),
                ("output_contract", (case or {}).get("output_contract")),
            ])),
            ("counts", counts),
            ("audit", OrderedDict([("passed", not audit_errors), ("errors", audit_errors)])),
            ("status", status),
            ("outputs", OrderedDict([("matrix", args.matrix), ("report", args.report),
                                     ("summary", args.summary)])),
            ("notes", [
                "附加文件，不替代按 output_contract 生成的 result.json",
                "冲突双方并列，不投票，不生成原文之外的引文",
                "字段一致仅为字符串可比，设计、样本重叠与异质性需人工核对",
            ]),
        ])
        with open(summary_path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(summary, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except Exception as exc:
        print("写出失败：%s" % exc, file=sys.stderr)
        return 1
    print("已生成 %s、%s、%s；相反结论 %d 组，方向不一致 %d 组，非可比 %d 组；审计%s"
          % (matrix_path, report_path, summary_path,
             counts["conflict_opposite_groups"], counts["conflict_disagreement_groups"],
             counts["noncomparable_groups"], "通过" if not audit_errors else "未通过"))
    return 0 if status == "ok" else 2


if __name__ == "__main__":
    sys.exit(main())
#!/usr/bin/env python3
"""ingest_sources.py - Deterministic source indexer & keyword locator (std-lib only).

Extracts verbatim passages by page/section/row from PDFs (via pdftotext -layout),
TXT/MD/TEX/HTML/JSON/CSV files into a reusable sources_index.json so the agent
never wastes tokens or introduces paraphrase drift by manually retyping quotes.

Usage:
  python ingest_sources.py --input-dir /input --out /app/work/sources_index.json
  python ingest_sources.py --index /app/work/sources_index.json --search "mortality" --top 12
  python ingest_sources.py --index /app/work/sources_index.json --get S1:p2
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

SKIP_DEFAULT = {"case.json", "task.md"}
TEXT_EXTS = {".md", ".txt", ".tex", ".rst", ".bib", ".ris", ".csv", ".tsv", ".xml", ".html", ".htm"}


def sha256_16(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def chunk_text(text: str, prefix: str = "sec", max_chars: int = 2400) -> dict[str, str]:
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return {}
    # Split on markdown headings first when present
    if prefix == "sec" and re.search(r"^#{1,3}\s+", text, re.M):
        parts = re.split(r"(?=^#{1,3}\s+)", text, flags=re.M)
        out: dict[str, str] = {}
        idx = 1
        for part in parts:
            part = part.strip()
            if not part:
                continue
            if len(part) <= max_chars:
                out[f"sec{idx}"] = part
                idx += 1
            else:
                for start in range(0, len(part), max_chars):
                    out[f"sec{idx}"] = part[start:start + max_chars].strip()
                    idx += 1
        return out
    # Paragraph-grouped chunking
    paras = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    out = {}
    buf: list[str] = []
    cur = 0
    idx = 1
    for p in paras:
        if buf and cur + len(p) + 2 > max_chars:
            out[f"{prefix}{idx}"] = "\n\n".join(buf)
            idx += 1
            buf, cur = [], 0
        if len(p) > max_chars:
            if buf:
                out[f"{prefix}{idx}"] = "\n\n".join(buf)
                idx += 1
                buf, cur = [], 0
            for start in range(0, len(p), max_chars):
                out[f"{prefix}{idx}"] = p[start:start + max_chars].strip()
                idx += 1
        else:
            buf.append(p)
            cur += len(p) + 2
    if buf:
        out[f"{prefix}{idx}"] = "\n\n".join(buf)
    return out


def extract_pdf(path: Path) -> tuple[dict[str, str], list[str]]:
    warnings: list[str] = []
    pdftotext = shutil.which("pdftotext")
    if not pdftotext:
        warnings.append("pdftotext not found; install/use pdf-text-tool or OCR fallback")
        return {}, warnings
    try:
        proc = subprocess.run(
            [pdftotext, "-layout", str(path), "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90
        )
    except Exception as exc:
        warnings.append(f"pdftotext failed: {exc}")
        return {}, warnings
    if proc.returncode != 0:
        warnings.append(f"pdftotext rc={proc.returncode}: {(proc.stderr or '').strip()[:200]}")
        return {}, warnings
    pages = proc.stdout.split("\f")
    passages: dict[str, str] = {}
    empty_pages = []
    for i, pg in enumerate(pages, 1):
        cleaned = pg.strip()
        if cleaned:
            passages[f"p{i}"] = cleaned
        elif i < len(pages):
            empty_pages.append(i)
    if empty_pages:
        warnings.append(f"empty_or_scanned_pages={empty_pages}")
    if not passages:
        warnings.append("pdf extracted zero text; try OCR tool")
    return passages, warnings


def extract_csv(path: Path, rows_per_chunk: int = 25) -> tuple[dict[str, str], list[str]]:
    delim = "\t" if path.suffix.lower() == ".tsv" else ","
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f, delimiter=delim))
    except Exception as exc:
        return {}, [f"csv read error: {exc}"]
    if not rows:
        return {}, ["empty table"]
    header = " | ".join(rows[0])
    body = rows[1:]
    if not body:
        return {"rows1-1": header}, []
    out: dict[str, str] = {}
    for start in range(0, len(body), rows_per_chunk):
        end = min(start + rows_per_chunk, len(body))
        lines = [header] + [" | ".join(r) for r in body[start:end]]
        out[f"rows{start+2}-{end+1}"] = "\n".join(lines)
    return out, []


def extract_json_file(path: Path) -> tuple[dict[str, str], list[str]]:
    try:
        txt = path.read_text(encoding="utf-8-sig", errors="replace")
        if path.suffix.lower() == ".jsonl":
            out = {}
            for i, line in enumerate(txt.splitlines(), 1):
                if line.strip():
                    out[f"line{i}"] = line.strip()
            return out, []
        obj = json.loads(txt)
    except Exception as exc:
        return {}, [f"json parse error: {exc}"]
    if isinstance(obj, dict):
        return {str(k): json.dumps(v, ensure_ascii=False) for k, v in obj.items()}, []
    if isinstance(obj, list):
        return {f"item{i}": json.dumps(v, ensure_ascii=False) for i, v in enumerate(obj, 1)}, []
    return {"value": str(obj)}, []


def extract_text_file(path: Path) -> tuple[dict[str, str], list[str]]:
    try:
        txt = path.read_text(encoding="utf-8-sig", errors="replace")
    except Exception as exc:
        return {}, [f"text read error: {exc}"]
    if path.suffix.lower() in {".html", ".htm"}:
        txt = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", txt, flags=re.S | re.I)
        txt = re.sub(r"<[^>]+>", " ", txt)
        txt = re.sub(r"[ \t]+", " ", txt)
    passages = chunk_text(txt, prefix="sec")
    return passages, [] if passages else ["empty text file"]


def build_index(input_dir: Path, include_case: bool = False) -> dict:
    sources: dict[str, dict[str, str]] = {}
    manifest: list[dict] = []
    if not input_dir.is_dir():
        raise FileNotFoundError(f"input directory not found: {input_dir}")

    idx = 0
    for p in sorted(input_dir.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        if not include_case and p.parent == input_dir and p.name in SKIP_DEFAULT:
            continue
        rel = p.relative_to(input_dir).as_posix()
        ext = p.suffix.lower()
        idx += 1
        sid = f"S{idx}"
        if ext == ".pdf":
            passages, warns = extract_pdf(p)
        elif ext in {".csv", ".tsv"}:
            passages, warns = extract_csv(p)
        elif ext in {".json", ".jsonl"}:
            passages, warns = extract_json_file(p)
        elif ext in TEXT_EXTS:
            passages, warns = extract_text_file(p)
        else:
            passages, warns = {}, [f"unsupported_binary_or_ext:{ext}"]
        sources[sid] = passages
        manifest.append({
            "source_id": sid,
            "rel_path": rel,
            "bytes": p.stat().st_size,
            "sha256_16": sha256_16(p),
            "passage_count": len(passages),
            "chars": sum(len(v) for v in passages.values()),
            "status": "ok" if passages else "blocked",
            "warnings": warns,
        })

    return {
        "schema": "p06-sources-index/v4",
        "input_dir": str(input_dir),
        "source_count": len(manifest),
        "readable_count": sum(1 for m in manifest if m["status"] == "ok"),
        "blocked_count": sum(1 for m in manifest if m["status"] != "ok"),
        "manifest": manifest,
        "sources": sources,
    }


def search_index(index: dict, query: str, top: int = 12) -> list[dict]:
    terms = [t.casefold() for t in re.split(r"\s+", query.strip()) if t]
    if not terms:
        return []
    hits = []
    manifest_map = {m["source_id"]: m["rel_path"] for m in index.get("manifest", [])}
    for sid, passages in index.get("sources", {}).items():
        for loc, text in passages.items():
            low = text.casefold()
            score = sum(low.count(t) for t in terms)
            distinct = sum(1 for t in terms if t in low)
            if score > 0:
                pos = min(low.find(t) for t in terms if t in low)
                s0 = max(0, pos - 90)
                s1 = min(len(text), pos + 210)
                snippet = " ".join(text[s0:s1].split())
                hits.append({
                    "source": sid,
                    "file": manifest_map.get(sid, sid),
                    "locator": loc,
                    "distinct_terms": distinct,
                    "term_hits": score,
                    "snippet": snippet,
                })
    hits.sort(key=lambda h: (h["distinct_terms"], h["term_hits"]), reverse=True)
    return hits[:top]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input-dir", type=Path, help="Build index from directory")
    ap.add_argument("--out", type=Path, help="Output JSON path for sources_index.json")
    ap.add_argument("--include-case", action="store_true", help="Also index case.json/task.md")
    ap.add_argument("--index", type=Path, help="Existing sources_index.json for search/get")
    ap.add_argument("--search", type=str, help="Keyword query")
    ap.add_argument("--top", type=int, default=12)
    ap.add_argument("--get", type=str, help="Fetch exact passage as SID:LOCATOR")
    args = ap.parse_args()

    if args.input_dir:
        idx_obj = build_index(args.input_dir, include_case=args.include_case)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(idx_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({
            "source_count": idx_obj["source_count"],
            "readable_count": idx_obj["readable_count"],
            "blocked_count": idx_obj["blocked_count"],
            "manifest": idx_obj["manifest"],
        }, ensure_ascii=False, indent=2))
        return 0 if idx_obj["source_count"] > 0 else 2

    if args.index:
        idx_obj = json.loads(args.index.read_text(encoding="utf-8-sig"))
        if args.get:
            if ":" not in args.get:
                print("ERROR: use SID:LOCATOR", file=sys.stderr)
                return 1
            sid, loc = args.get.split(":", 1)
            val = idx_obj.get("sources", {}).get(sid, {}).get(loc)
            if val is None:
                print(json.dumps({"error": f"not found: {args.get}"}, ensure_ascii=False))
                return 2
            print(json.dumps({"source": sid, "locator": loc, "text": val}, ensure_ascii=False, indent=2))
            return 0
        if args.search:
            print(json.dumps(search_index(idx_obj, args.search, args.top), ensure_ascii=False, indent=2))
            return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())

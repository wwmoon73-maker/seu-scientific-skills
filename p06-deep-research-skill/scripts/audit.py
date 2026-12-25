import json,sys
def audit(d):
    errors=[]
    sources=d["sources"]
    seen=set()
    for c in d["claims"]:
        k=c["id"]
        if not k or k in seen or not c["text"].strip(): errors.append("invalid claim "+k)
        seen.add(k)
        if not c["refs"]: errors.append("no evidence "+k)
        if c.get("pool"):
            refs=c["refs"]
            if len(refs)<2: errors.append("insufficient studies "+k)
            for field in ("study","window","outcome","unit","population","comparator"):
                vals=[r.get(field) for r in refs]
                if any(not isinstance(v,str) or not v.strip() or v.strip().lower() in {"unknown","n/a","未知","未报告","?"} for v in vals):
                    errors.append("missing "+field+" "+k)
                    continue
                values={" ".join(v.split()) for v in vals}
                if field=="study":
                    if len(values)!=len(vals): errors.append("duplicate study "+k)
                elif len(values)!=1:
                    errors.append("incompatible "+field+" "+k)
        for r in c["refs"]:
            passage=sources.get(r["source"],{}).get(r["locator"],"")
            norm=lambda t:" ".join(t.split())
            if not r["locator"].strip() or not norm(r["quote"]) or norm(r["quote"]) not in norm(passage):
                errors.append("check "+k+" "+r["source"]+" "+r["locator"])
    if not seen: errors.append("empty review")
    return errors
if __name__=="__main__":
    with open(sys.argv[1],encoding="utf-8-sig") as f: d=json.load(f)
    errors=audit(d)
    print(json.dumps(dict(claims=len(d["claims"]),errors=errors),ensure_ascii=False))
    sys.exit(int(bool(errors)))

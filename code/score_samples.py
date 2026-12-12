"""Score an output CSV against dataset/sample_output.csv on the sample cases.

    python code/score_samples.py code/cache/sample_output_run.csv
    python code/score_samples.py code/cache/sample_output_run.csv --json scores.json

Dimensions (each 0-1; "n/a" when the official row has nothing to compare and is left out of averages):
  allocation        per (ad, scope) in either plan: 1 same amount, 0.5 different amount, 0 missing/extra
  unallocated       1 if equal within $0.01
  decision_metrics  per (ad, scope) in either list: share of 5 checks (present, primary value and
                    status, secondary value and status, meets_limit) that agree; values within 0.01
  comparisons       mean of: share of official analyzed comparison_ids found, and a proposed test
                    present when the official row proposes one
  evidence_refs     recall of official source_ids
  creative          0.5 for having an entry when the official has one + 0.5 x share of official
                    ad_variant_ids also recommended
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
DATA_DIR = CODE_DIR.parent / "dataset"
DIMS = ["allocation", "unallocated", "decision_metrics", "comparisons", "evidence_refs", "creative"]


def _load(path: Path) -> dict[str, dict]:
    with path.open(encoding="utf-8", newline="") as f:
        return {r["case_id"]: r for r in csv.DictReader(f)}


def _j(row: dict | None, col: str) -> list:
    try:
        v = json.loads((row or {}).get(col) or "[]")
        return v if isinstance(v, list) else []
    except json.JSONDecodeError:
        return []


def _key(e: dict) -> tuple:
    return (e.get("ad_variant_id"), (e.get("scope") or {}).get("scope_id"))


def _close(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) <= 0.01
    except (TypeError, ValueError):
        return a == b


def score_allocation(ours, off):
    o = {_key(a): a.get("allocation_usd") for a in ours}
    e = {_key(a): a.get("allocation_usd") for a in off}
    keys = set(o) | set(e)
    if not keys:
        return 1.0, ""
    pts = [(1.0 if _close(o[k], e[k]) else 0.5) if k in o and k in e else 0.0 for k in keys]
    miss = [f"{k[0]}@{k[1]}" for k in keys if k not in o]
    extra = [f"{k[0]}@{k[1]}" for k in keys if k not in e]
    diff = [f"{k[0]}@{k[1]} {o[k]} vs {e[k]}" for k in keys if k in o and k in e and not _close(o[k], e[k])]
    why = "; ".join(x for x in (f"missing {miss}" if miss else "", f"extra {extra}" if extra else "",
                                f"amount {diff}" if diff else "") if x)
    return sum(pts) / len(keys), why


def score_metrics(ours, off):
    o = {_key(d): d for d in ours}
    e = {_key(d): d for d in off}
    keys = set(o) | set(e)
    if not keys:
        return 1.0, ""
    total, issues = 0.0, []
    for k in keys:
        if k not in o or k not in e:
            issues.append(f"{'missing' if k not in o else 'extra'} {k[0]}@{k[1]}")
            continue
        a, b = o[k], e[k]
        pa, pb = a.get("primary") or {}, b.get("primary") or {}
        sa, sb = a.get("secondary") or {}, b.get("secondary") or {}
        checks = [True, _close(pa.get("value"), pb.get("value")) and pa.get("status") == pb.get("status"),
                  _close(sa.get("value"), sb.get("value")), sa.get("status") == sb.get("status"),
                  sa.get("meets_limit") == sb.get("meets_limit")]
        total += sum(checks) / len(checks)
        if not all(checks):
            issues.append(f"{k[0]}@{k[1]} primary {pa.get('value')}/{pa.get('status')} vs {pb.get('value')}/{pb.get('status')}, "
                          f"secondary {sa.get('value')}/{sa.get('status')}/{sa.get('meets_limit')} vs "
                          f"{sb.get('value')}/{sb.get('status')}/{sb.get('meets_limit')}")
    return total / len(keys), "; ".join(issues[:3])


def score_comparisons(ours, off):
    off_ids = {c.get("comparison_id") for c in off if c.get("status") == "analyzed" and c.get("comparison_id")}
    off_prop = any(c.get("status") == "proposed" for c in off)
    if not off_ids and not off_prop:
        return None, ""
    our_ids = {c.get("comparison_id") for c in ours if c.get("status") == "analyzed"}
    parts, why = [], []
    if off_ids:
        parts.append(len(off_ids & our_ids) / len(off_ids))
        if off_ids - our_ids:
            why.append(f"missing analyzed {sorted(off_ids - our_ids)}")
    if off_prop:
        has = any(c.get("status") == "proposed" for c in ours)
        parts.append(1.0 if has else 0.0)
        if not has:
            why.append("no proposed test")
    return sum(parts) / len(parts), "; ".join(why)


def score_evidence(ours, off):
    off_ids = {r.get("source_id") for r in off if r.get("source_id")}
    if not off_ids:
        return None, ""
    our_ids = {r.get("source_id") for r in ours}
    miss = sorted(off_ids - our_ids)
    return len(off_ids & our_ids) / len(off_ids), (f"missing {miss[:6]}" if miss else "")


def score_creative(ours, off):
    if not off:
        return None, ""
    off_ads = {c.get("ad_variant_id") for c in off}
    our_ads = {c.get("ad_variant_id") for c in ours}
    s = (0.5 if ours else 0.0) + 0.5 * len(off_ads & our_ads) / len(off_ads)
    why = "" if s == 1 else ("no creative entry" if not ours else f"ads {sorted(map(str, our_ads))} vs {sorted(map(str, off_ads))}")
    return s, why


def score_case(ours: dict | None, off: dict) -> dict:
    if ours is None:
        return {d: (0.0 if d in ("allocation", "unallocated", "decision_metrics") else None) for d in DIMS} | \
               {"_why": {"allocation": "case missing from output"}}
    res, why = {}, {}
    res["allocation"], why["allocation"] = score_allocation(_j(ours, "allocations_json"), _j(off, "allocations_json"))
    try:
        res["unallocated"] = 1.0 if _close(ours.get("unallocated_budget_usd"), off.get("unallocated_budget_usd")) else 0.0
    except Exception:
        res["unallocated"] = 0.0
    why["unallocated"] = "" if res["unallocated"] else f"{ours.get('unallocated_budget_usd')} vs {off.get('unallocated_budget_usd')}"
    res["decision_metrics"], why["decision_metrics"] = score_metrics(_j(ours, "decision_metrics_json"), _j(off, "decision_metrics_json"))
    res["comparisons"], why["comparisons"] = score_comparisons(_j(ours, "comparisons_json"), _j(off, "comparisons_json"))
    res["evidence_refs"], why["evidence_refs"] = score_evidence(_j(ours, "evidence_refs_json"), _j(off, "evidence_refs_json"))
    res["creative"], why["creative"] = score_creative(_j(ours, "creative_recommendations_json"), _j(off, "creative_recommendations_json"))
    res["_why"] = why
    return res


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("output_csv")
    ap.add_argument("--json", help="also write per-case scores to this file")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    official = _load(DATA_DIR / "sample_output.csv")
    ours = _load(Path(args.output_csv))
    scores = {cid: score_case(ours.get(cid), off) for cid, off in official.items()}

    fmt = lambda v: " n/a" if v is None else f"{v:4.2f}"
    short = {"allocation": "alloc", "unallocated": "unalc", "decision_metrics": "metric", "comparisons": "compar",
             "evidence_refs": "evid", "creative": "creat"}
    print(f"{'case':<10}" + "".join(f"{short[d]:>8}" for d in DIMS) + f"{'total':>8}")
    for cid, s in scores.items():
        s["_total"] = _mean([s[d] for d in DIMS])
        print(f"{cid:<10}" + "".join(f"{fmt(s[d]):>8}" for d in DIMS) + f"{fmt(s['_total']):>8}")
    print("-" * (10 + 8 * (len(DIMS) + 1)))
    avgs = {d: _mean([s[d] for s in scores.values()]) for d in DIMS}
    overall = _mean([s["_total"] for s in scores.values()])
    print(f"{'AVERAGE':<10}" + "".join(f"{fmt(avgs[d]):>8}" for d in DIMS) + f"{fmt(overall):>8}")
    print(f"(applicable cases: " + ", ".join(f"{short[d]} {sum(s[d] is not None for s in scores.values())}" for d in DIMS) + ")")

    print("\n10 lowest-scoring cases (main reason = weakest dimension):")
    for cid, s in sorted(scores.items(), key=lambda kv: kv[1]["_total"])[:10]:
        dims = [(s[d], d) for d in DIMS if s[d] is not None]
        worst_score, worst = min(dims)
        print(f"  {cid:<9} total {s['_total']:.2f}  weakest {worst} {worst_score:.2f}: {s['_why'].get(worst) or '-'}")

    if args.json:
        Path(args.json).write_text(json.dumps({"averages": avgs, "overall": overall, "cases": scores},
                                              ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

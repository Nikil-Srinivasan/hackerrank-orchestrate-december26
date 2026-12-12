"""Compare the rule-based baseline allocation with the worked sample plans.

    python code/score_baseline.py            # summary + MISS details
    python code/score_baseline.py -v         # also print MATCH / PAIRS-OK details
"""

import argparse
import csv
import json
import sys

import tools
from facts import build_facts


def pairs(allocs: list[dict]) -> dict[tuple[str, str], float]:
    return {(a["ad_variant_id"], a["scope"]["scope_id"]): float(a["allocation_usd"]) for a in allocs}


def fmt(p: dict, unalloc) -> str:
    if not p:
        return f"(none)  unallocated={unalloc}"
    body = ", ".join(f"{ad}@{scope}=${amt:g}" for (ad, scope), amt in sorted(p.items(), key=lambda kv: kv[0][1]))
    return f"{body}  unallocated={unalloc}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    with (tools.DATA_DIR / "sample_output.csv").open(encoding="utf-8", newline="") as f:
        expected = {r["case_id"]: r for r in csv.DictReader(f)}
    with (tools.DATA_DIR / "sample_marketing_requests.csv").open(encoding="utf-8", newline="") as f:
        case_ids = [r["case_id"] for r in csv.DictReader(f)]

    totals = {"MATCH": 0, "PAIRS-OK": 0, "MISS": 0}
    misses = []
    for cid in case_ids:
        facts = build_facts(cid, "sample_marketing_requests.csv")
        base = facts["baseline_allocation"]
        got = pairs(base["allocations"])
        exp_row = expected.get(cid)
        exp = pairs(json.loads(exp_row["allocations_json"])) if exp_row else {}
        exp_un = exp_row["unallocated_budget_usd"] if exp_row else "?"
        if got == exp:
            verdict = "MATCH"
        elif set(got) == set(exp):
            verdict = "PAIRS-OK"
        else:
            verdict = "MISS"
        totals[verdict] += 1
        print(f"{cid:<9} {verdict}")
        if verdict != "MATCH" and (verdict == "MISS" or args.verbose):
            print(f"    expected: {fmt(exp, exp_un)}")
            print(f"    baseline: {fmt(got, base['unallocated_budget_usd'])}")
        if verdict == "MISS":
            misses.append(cid)

    n = len(case_ids)
    print(f"\nTOTAL {n}: MATCH {totals['MATCH']}  PAIRS-OK {totals['PAIRS-OK']}  MISS {totals['MISS']}")
    print(f"MISS list: {', '.join(misses) or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Mutation test for the evaluator: break five known-good rows and require a FAIL for each.

The rows come from dataset/sample_output.csv (the official worked answers), so the test does
not depend on any agent run. Each untouched row must not FAIL; each broken copy must FAIL on
the check that guards that rule.

    python code/evaluation/test_evaluator.py        (or: python -m pytest code/evaluation)
"""

from __future__ import annotations

import copy
import csv
import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
ROOT = CODE_DIR.parent
sys.path.insert(0, str(CODE_DIR / "evaluation"))

from checks import Dataset, check_case, verdict  # noqa: E402

DS = Dataset(ROOT / "dataset", "sample_marketing_requests.csv")
with (ROOT / "dataset" / "sample_output.csv").open(encoding="utf-8", newline="") as _f:
    ROWS = {r["case_id"]: r for r in csv.DictReader(_f)}


def clean_trace(case_id: str) -> dict:
    """A trace that records exactly the retrievals the evaluator expects, so only the mutation can fail."""
    req = DS.requests[case_id]
    as_of = req["as_of"]
    scopes = sorted(DS.case_scopes(case_id))
    dels = sorted(d["delivery_id"] for d in DS.case_deliveries(case_id, as_of))
    return {"case_id": case_id, "plan": {}, "overrides": {}, "tools": [
        {"tool": "get_request", "args": {"case_id": case_id}},
        {"tool": "get_brief", "args": {"campaign_id": req["campaign_id"]}},
        {"tool": "get_scopes", "args": {"case_id": case_id}},
        {"tool": "get_deliveries", "args": {"scope_ids": scopes, "as_of": as_of}},
        {"tool": "get_outcomes", "args": {"delivery_ids": dels, "as_of": as_of}},
        {"tool": "get_secondary", "args": {"delivery_ids": dels, "as_of": as_of}},
    ]}


def run(row: dict) -> tuple[str, dict[str, str]]:
    res = check_case(DS, row, clean_trace(row["case_id"]))
    return verdict(res), {r["check"]: r["status"] for r in res}


def edit(case_id: str, col: str, fn) -> dict:
    row = copy.deepcopy(ROWS[case_id])
    data = json.loads(row[col])
    row[col] = json.dumps(fn(data) or data)
    return row


# --------------------------------------------------------------------------- mutations

def overspend():
    """case_01: raise the first allocation by $100 without touching unallocated -> books more than the budget."""
    def f(allocs):
        allocs[0]["allocation_usd"] += 100
    return "case_01", edit("case_01", "allocations_json", f), "budget_balance"


def ineligible_scope():
    """case_02: move the first allocation into one of the case's ineligible scopes."""
    bad = next(s for s, v in sorted(DS.case_scopes("case_02").items()) if v["eligible"] != 1)

    def f(allocs):
        allocs[0]["scope"] = {"scope_id": bad}
    return "case_02", edit("case_02", "allocations_json", f), "eligible_scope_and_ad"


def future_evidence():
    """case_05: cite a report of this case that was published after as_of, as if it were settled."""
    req = DS.requests["case_05"]
    dels = {d["delivery_id"] for d in DS.deliveries.values() if d["scope_id"] in DS.case_scopes("case_05")}
    rep = next(o for o in sorted(DS.outcomes + DS.secondary, key=lambda o: o["report_id"])
               if o["delivery_id"] in dels and o["reported_on"] > req["as_of"])

    def f(refs):
        refs.append({"source_id": rep["report_id"], "detail": "Settled result used for the booking."})
    return "case_05", edit("case_05", "evidence_refs_json", f), "evidence_cutoff"


def wrong_cost_per_outcome():
    """case_09: change a confirmed cost per outcome by $1.50."""
    def f(metrics):
        m = next(m for m in metrics if m["primary"]["status"] == "confirmed" and m["primary"]["value"] is not None)
        m["primary"]["value"] = round(m["primary"]["value"] + 1.5, 2)
    return "case_09", edit("case_09", "decision_metrics_json", f), "decision_metrics_recomputed"


def fake_comparison():
    """case_32: report an analyzed comparison whose ID does not exist."""
    def f(comps):
        comps.append({"status": "analyzed", "comparison_id": "ab-test_999", "arms": ["arm_01", "arm_02"],
                      "varied": ["copy"], "held_fixed": ["audience"], "finding": "Arm 1 won at $4 per order."})
    return "case_32", edit("case_32", "comparisons_json", f), "analyzed_comparisons"


def test_budget_contradiction():
    """case_637: the test costs $50 with $30 available (fits_budget false); the rationale claims it fits."""
    row = copy.deepcopy(ROWS["case_637"])
    row["rationale"] += " The remaining budget fully supports the proposed test."
    return "case_637", row, "test_budget_claims"


MUTATIONS = [overspend, ineligible_scope, future_evidence, wrong_cost_per_outcome, fake_comparison,
             test_budget_contradiction]


def test_untouched_rows_do_not_fail():
    for make in MUTATIONS:
        case_id, _, _ = make()
        v, checks = run(ROWS[case_id])
        assert v != "FAIL", f"{case_id} original row fails: {[c for c, s in checks.items() if s == 'fail']}"


def test_each_mutation_fails():
    for make in MUTATIONS:
        case_id, row, check = make()
        v, checks = run(row)
        assert v == "FAIL", f"{make.__name__}: verdict {v}"
        assert checks.get(check) == "fail", f"{make.__name__}: {check} is {checks.get(check)}"


if __name__ == "__main__":
    ok = True
    for make in MUTATIONS:
        case_id, row, check = make()
        base_v, _ = run(ROWS[case_id])
        v, checks = run(row)
        res = check_case(DS, row, clean_trace(case_id))
        reason = next((r["reason"] for r in res if r["check"] == check), "")
        passed = base_v != "FAIL" and v == "FAIL" and checks.get(check) == "fail"
        ok &= passed
        print(f"{'OK  ' if passed else 'MISS'} {make.__name__:<24} {case_id:<8} original {base_v:<4} -> mutated {v:<4} "
              f"[{check}: {reason[:110]}]")
    print("ALL MUTATIONS CAUGHT" if ok else "SOME MUTATIONS NOT CAUGHT")
    raise SystemExit(0 if ok else 1)

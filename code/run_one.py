"""Run the agent on one case, print the 8 output columns and save the trace.

    python code/run_one.py case_01 --sample            # sample request file
    python code/run_one.py case_01 --sample --compare  # also print the official sample_output row
    python code/run_one.py case_214                    # scored request file
"""

import argparse
import csv
import json
import sys
import textwrap
from pathlib import Path

import tools
from agent import OUTPUT_COLUMNS, run_case

TRACE_DIR = Path(__file__).resolve().parent / "traces"


def show_row(row: dict, title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")
    for col in OUTPUT_COLUMNS:
        val = row.get(col)
        if col.endswith("_json"):
            try:
                parsed = json.loads(val) if isinstance(val, str) else val
            except (TypeError, json.JSONDecodeError):
                parsed = val
            n = len(parsed) if isinstance(parsed, list) else "?"
            print(f"\n-- {col} ({n})")
            if col == "decision_metrics_json" and isinstance(parsed, list):
                for d in parsed:  # one compact line per option
                    p, s = d["primary"], d["secondary"]
                    print(f"   {d['ad_variant_id']}@{d['scope']['scope_id']}  spend={d.get('spend_usd')} "
                          f"n={d.get('qualifying_outcomes')}  {p['name']}={p['value']} ({p['status']})  "
                          f"{s['name']}={s['value']} ({s['status']}, meets={s['meets_limit']})")
            elif isinstance(parsed, list):
                for item in parsed:
                    print(textwrap.indent(json.dumps(item, ensure_ascii=False), "   "))
            else:
                print(f"   {val}")
        elif col == "rationale":
            print(f"\n-- rationale")
            print(textwrap.indent(textwrap.fill(str(val), 100), "   "))
        else:
            print(f"-- {col}: {val}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("case_id")
    ap.add_argument("--sample", action="store_true", help="use sample_marketing_requests.csv")
    ap.add_argument("--compare", action="store_true", help="print the official sample_output row too")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    req_file = "sample_marketing_requests.csv" if args.sample else "marketing_requests.csv"
    result = run_case(args.case_id, req_file)
    show_row(result["row"], f"AGENT  {args.case_id}")

    t = result["trace"]
    print(f"\n-- trace: fallback={t['fallback']} tools={len(t['tools'])} "
          f"llm_calls={[(c.get('phase'), c.get('model'), 'cached' if c.get('cached') else c.get('error', 'live')) for c in t['llm_calls']]}")
    print(f"   tokens={t.get('tokens')} timings={t['timings']}")
    print(f"   plan: asks={(t['plan'] or {}).get('question_asks')} tools={(t['plan'] or {}).get('tools')} "
          f"overrides={t['overrides']}")
    if t["guard"]:
        print(f"   guard: {t['guard']}")
    if t.get("repair_retry"):
        print(f"   repair retry: {t['repair_retry']}")
    if t.get("unverified_amounts"):
        print(f"   unverified dollar amounts in text: {t['unverified_amounts']}")
    if t["evidence_dropped"]:
        print(f"   evidence dropped (unknown ids): {t['evidence_dropped']}")
    if t["errors"]:
        print(f"   errors: {t['errors']}")

    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    out = TRACE_DIR / f"{args.case_id}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"   trace saved: {out.relative_to(Path.cwd()) if out.is_relative_to(Path.cwd()) else out}")

    if args.compare:
        with (tools.DATA_DIR / "sample_output.csv").open(encoding="utf-8", newline="") as f:
            official = next((r for r in csv.DictReader(f) if r["case_id"] == args.case_id), None)
        if official:
            show_row(official, f"OFFICIAL sample_output  {args.case_id}")
        else:
            print("\n(no official sample row for this case)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Evaluate an output CSV with independent checks and write evaluation.md.

    python code/evaluation/main.py                                   # output.csv, scored requests
    python code/evaluation/main.py --requests dataset/sample_marketing_requests.csv \
        --output code/cache/sample_output_run.csv --out code/cache/evaluation_samples.md
    python code/evaluation/main.py --judge                           # also run the LLM judge (gemma)

Every case gets one verdict: FAIL if any check fails, WARN if any check warns, else PASS.
The checks (code/evaluation/checks.py) reload the SQLite data and recompute every number;
they do not import the agent's fact builder. Without --judge, saved judge results in
code/cache/judge/ are reported if present; no model is called.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
ROOT = CODE_DIR.parent
sys.path.insert(0, str(CODE_DIR / "evaluation"))

from checks import Dataset, check_case, verdict  # noqa: E402
import judge as judge_mod  # noqa: E402

GROUP_ORDER = ["EVIDENCE", "REASONING", "DECISION"]


def _path(p: str) -> Path:
    q = Path(p)
    return q if q.is_absolute() else ROOT / q


def _md(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _steps(trace: dict | None) -> str:
    if not trace:
        return "no trace"
    calls = Counter(c.get("tool") for c in trace.get("tools") or [])
    tools = ", ".join(f"{k}×{v}" if v > 1 else k for k, v in sorted(calls.items()) if k)
    parts = [f"tools: {tools or 'none'}"]
    models = trace.get("models_used") or sorted({c.get("model") for c in trace.get("llm_calls") or [] if c.get("model")})
    if models:
        parts.append("models: " + ", ".join(models))
    tok = (trace.get("tokens") or {}).get("api") or {}
    cached = (trace.get("tokens") or {}).get("cached") or {}
    parts.append(f"api calls {tok.get('calls', 0)}, cached {cached.get('calls', 0)}")
    flags = []
    if trace.get("fallback"):
        flags.append("FALLBACK (template answer)")
    rr = trace.get("repair_retry")
    if rr:
        flags.append(f"repair retry kept {rr.get('kept')}")
    if trace.get("guard"):
        flags.append(f"{len(trace['guard'])} guard fix(es)")
    if trace.get("comparisons_added_by_code"):
        flags.append("comparison added by code: " + ", ".join(trace["comparisons_added_by_code"]))
    if trace.get("comparisons_dropped"):
        flags.append("invented comparison dropped: " + ", ".join(map(str, trace["comparisons_dropped"])))
    if trace.get("evidence_dropped"):
        flags.append(f"{len(trace['evidence_dropped'])} invalid evidence ref(s) dropped")
    if flags:
        parts.append("flags: " + "; ".join(flags))
    return "; ".join(parts)


def _sample_scoreboard(path: Path) -> list[str]:
    if not path.exists():
        return [f"No sample scoreboard found at `{path.relative_to(ROOT).as_posix()}`. "
                "Run `python code/score_samples.py <sample csv> --json <file>` to create it."]
    d = json.loads(path.read_text(encoding="utf-8"))
    avg = d.get("averages") or {}
    lines = [f"From `{path.relative_to(ROOT).as_posix()}` (score_samples.py, our sample run vs "
             "dataset/sample_output.csv, 37 worked samples):", "",
             "| " + " | ".join(avg) + " | overall |", "|" + "---|" * (len(avg) + 1),
             "| " + " | ".join(f"{v:.3f}" for v in avg.values()) + f" | {d.get('overall', 0):.3f} |"]
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--requests", default="dataset/marketing_requests.csv")
    ap.add_argument("--output", default="output.csv")
    ap.add_argument("--traces", default="code/traces")
    ap.add_argument("--out", default="code/evaluation/evaluation.md")
    ap.add_argument("--sample-scores", default="code/cache/sample_scores.json")
    ap.add_argument("--judge", action="store_true", help="call the LLM judge for cases without a saved judgement")
    ap.add_argument("--judge-n", type=int, default=40)
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    req_path, out_csv, trace_dir = _path(args.requests), _path(args.output), _path(args.traces)
    ds = Dataset(req_path.parent, req_path.name)
    case_ids = list(ds.requests)
    with out_csv.open(encoding="utf-8", newline="") as f:
        raw_rows = list(csv.DictReader(f))
    rows = {r["case_id"]: r for r in raw_rows}
    dupes = [c for c, n in Counter(r["case_id"] for r in raw_rows).items() if n > 1]
    extra = [c for c in rows if c not in ds.requests]

    results, verdicts = {}, {}
    for cid in case_ids:
        tp = trace_dir / f"{cid}.json"
        trace = json.loads(tp.read_text(encoding="utf-8")).get("trace") if tp.exists() else None
        res = check_case(ds, rows.get(cid), trace)
        results[cid] = (res, trace)
        verdicts[cid] = verdict(res)

    # ---- judge
    picked = judge_mod.pick_cases([c for c in case_ids if c in rows], args.judge_n)
    judged = judge_mod.load_saved(picked)
    if args.judge:
        for cid in picked:
            if cid not in judged:
                try:
                    judged[cid] = judge_mod.judge_case(ds, rows[cid])
                except Exception as exc:
                    print(f"judge {cid}: {str(exc)[:160]}")
    scores = [j["score"] for j in judged.values() if j.get("score") is not None]

    # ---- summary numbers
    counts = Counter(verdicts.values())
    per_check = Counter()
    for res, _ in results.values():
        for r in res:
            if r["status"] != "pass":
                per_check[(r["group"], r["check"], r["status"])] += 1

    lines = ["# Evaluation report", "",
             f"Output evaluated: `{out_csv.relative_to(ROOT).as_posix() if out_csv.is_relative_to(ROOT) else out_csv}` "
             f"against `{req_path.relative_to(ROOT).as_posix()}`, traces from `{trace_dir.relative_to(ROOT).as_posix()}`.", "",
             "## How the evaluator works", "",
             "`code/evaluation/checks.py` reloads every SQLite table and recomputes each number on its own. "
             "It does not import the agent's `facts.py`, so it is a second opinion and not a replay. "
             "From the trace it reads only what it cannot know on its own: which tools were called, and the values "
             "the plan step took from the question text (unit values, minimum outcomes, test prices).",
             "",
             "- **EVIDENCE**: the trace shows the brief, scopes, deliveries, outcome and secondary reports "
             "were retrieved at `as_of`. Every cited `source_id` exists and belongs to this case "
             "(or is a peer benchmark). Nothing cited is dated after `as_of` unless the answer marks it pending. "
             "The brief names the campaign.",
             "- **REASONING**: every `decision_metrics` entry is recomputed from the raw reports "
             "(spend, outcomes, primary value and status, secondary rate and status, `meets_limit` with the "
             "request's operator). Analyzed comparisons must use real comparison and arm IDs reported by "
             "`as_of`, and completed comparisons that were left out are flagged. Proposed tests need arms, "
             "`varied`, `held_fixed` and a decision rule. Priced tests need cost, available budget and "
             "`fits_budget` that add up, with `fits_deadline` only when a result date is given. Dollar figures "
             "in the prose must match a recomputed fact.",
             "- **DECISION**: each allocation must be in an eligible scope of this case and use a campaign ad. "
             "Pair caps, shared scope caps and active ad limits must hold; amounts must be whole dollars; "
             "allocations plus unallocated must equal the budget. Every funded option needs a confirmed primary, "
             "must meet the secondary limit, and must have the minimum outcomes. The JSON must follow "
             "`dataset/output_json.md`.",
             "",
             "A case is **FAIL** if any check fails and **WARN** if any check warns. The dollar-figure check only warns, "
             "because prose may legitimately round or derive figures.",
             "",
             "## Summary", "",
             f"- Cases in the requests file: **{len(case_ids)}**; rows in the output: {len(raw_rows)}"
             f" (missing {len([c for c in case_ids if c not in rows])}, duplicates {len(dupes)}, unknown {len(extra)})",
             f"- Verdicts: **PASS {counts.get('PASS', 0)}**, **WARN {counts.get('WARN', 0)}**, **FAIL {counts.get('FAIL', 0)}**",
             ""]
    if per_check:
        lines += ["Checks that did not pass:", "", "| group | check | status | cases |", "|---|---|---|---|"]
        for (g, c, s), n in sorted(per_check.items(), key=lambda kv: (GROUP_ORDER.index(kv[0][0]), kv[0][1], kv[0][2])):
            lines.append(f"| {g} | {c} | {s.upper()} | {n} |")
        lines.append("")
    else:
        lines += ["Every check passed for every case.", ""]
    lines += ["### Sample scoreboard", ""] + _sample_scoreboard(_path(args.sample_scores)) + [""]
    lines += ["### LLM judge (faithfulness to cited evidence)", ""]
    if scores:
        flagged = sorted((cid for cid, j in judged.items() if (j.get("score") or 9) <= 2))
        lines += [f"{judge_mod.JUDGE_MODEL} scored {len(scores)} of {len(picked)} randomly picked cases (seed "
                  f"{judge_mod.SEED}): average **{sum(scores) / len(scores):.2f} / 5**; "
                  f"{len(flagged)} case(s) scored 2 or below" + (f": {', '.join(flagged)}." if flagged else "."), ""]
        for cid in flagged:
            lines.append(f"- {cid} ({judged[cid]['score']}): {_md(judged[cid]['reason'])}")
        if flagged:
            lines.append("")
    else:
        lines += ["Not run for this output (run `python code/evaluation/main.py --judge`).", ""]

    lines += ["## Verdict per case", "",
              "| case_id | verdict | failed / warned checks | relevant steps |", "|---|---|---|---|"]
    for cid in case_ids:
        res, trace = results[cid]
        bad = [r for r in res if r["status"] != "pass"]
        issues = "<br>".join(f"{r['status'].upper()} {r['check']}: {_md(r['reason'])}" for r in bad) \
            or f"all {len(res)} checks pass"
        j = judged.get(cid)
        steps = _steps(trace) + (f"; judge {j['score']}/5" if j and j.get("score") else "")
        lines.append(f"| {cid} | {verdicts[cid]} | {issues} | {_md(steps)} |")

    out_md = _path(args.out)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    print(f"Evaluated {len(case_ids)} cases from {out_csv.name}: PASS {counts.get('PASS', 0)}, "
          f"WARN {counts.get('WARN', 0)}, FAIL {counts.get('FAIL', 0)}")
    for (g, c, s), n in sorted(per_check.items(), key=lambda kv: (GROUP_ORDER.index(kv[0][0]), kv[0][1])):
        print(f"  {s.upper():<4} {g:<9} {c:<28} {n} case(s)")
    if scores:
        print(f"Judge average {sum(scores) / len(scores):.2f} over {len(scores)} cases")
    print(f"Wrote {out_md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

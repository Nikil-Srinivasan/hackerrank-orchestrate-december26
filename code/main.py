"""Entry point: run the agent on every request and write output.csv.

    python3 code/main.py                                   # all scored requests -> ./output.csv
    python3 code/main.py --requests dataset/sample_marketing_requests.csv --out code/cache/sample_output_run.csv
    python3 code/main.py --cases case_01 case_12 --force   # rerun selected cases
    python3 code/main.py --no-llm --limit 20               # baseline only, no model calls

Each finished case is saved to code/cache/results/<case_id>.json (code/cache/results_baseline/
with --no-llm) and its trace to code/traces/<case_id>.json (code/cache/traces_baseline/ with --no-llm). Cases with a saved result are skipped
unless --force, so an interrupted run resumes where it stopped. Ctrl+C stops cleanly.
"""

from __future__ import annotations

import argparse
import csv
import json
import signal
import sys
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CODE_DIR))

import agent  # noqa: E402
import llm  # noqa: E402
import tools  # noqa: E402

REPO_ROOT = CODE_DIR.parent
TRACE_DIR = CODE_DIR / "traces"
RUNS_LOG = CODE_DIR / "cache" / "runs.jsonl"  # one line per LLM batch run: run_id, start, requests file
JSON_COLUMNS = ["allocations_json", "decision_metrics_json", "creative_recommendations_json",
                "comparisons_json", "evidence_refs_json"]

_stop = threading.Event()


def _resolve(path: str) -> Path:
    p = Path(path)
    if p.is_absolute() or p.exists():
        return p.resolve()
    return (REPO_ROOT / p).resolve()


def load_requests(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def official_header() -> list[str]:
    with (tools.DATA_DIR / "output.csv").open(encoding="utf-8", newline="") as f:
        return next(csv.reader(f))


def _requests_arg(path: Path) -> str:
    """run_case looks requests up by file name inside dataset/ (or by absolute path via DATA_DIR)."""
    return path.name if path.parent == tools.DATA_DIR.resolve() else str(path)


# --------------------------------------------------------------------------- one case

def run_one(case_id: str, req_file: str, use_llm: bool, results_dir: Path) -> dict:
    trace_dir = TRACE_DIR if use_llm else CODE_DIR / "cache" / "traces_baseline"  # never overwrite LLM traces
    t0 = time.time()
    try:
        result = agent.run_case(case_id, req_file, use_llm=use_llm)
    except Exception as exc:  # last line of defence: never lose a case
        result = agent.run_case(case_id, req_file, use_llm=False)
        result["trace"]["fallback"] = True
        result["trace"]["errors"].append(f"run_case crashed: {type(exc).__name__}: {exc}"[:500])
    result["trace"]["wall_s"] = round(time.time() - t0, 2)
    results_dir.mkdir(parents=True, exist_ok=True)
    trace_dir.mkdir(parents=True, exist_ok=True)
    tmp = results_dir / f"{case_id}.json.tmp"
    tmp.write_text(json.dumps(result["row"], ensure_ascii=False, default=str), encoding="utf-8")
    tmp.replace(results_dir / f"{case_id}.json")
    (trace_dir / f"{case_id}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return result


# --------------------------------------------------------------------------- output + validation

def _whole_usd(v, key: str = ""):
    """Dollar amounts (keys ending in _usd) that are whole numbers are written as integers: 142, not 142.0."""
    if isinstance(v, dict):
        return {k: _whole_usd(x, k) for k, x in v.items()}
    if isinstance(v, list):
        return [_whole_usd(x, key) for x in v]
    if key.endswith("_usd") and isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _compact(cell) -> str:
    value = json.loads(cell) if isinstance(cell, str) else cell
    return json.dumps(_whole_usd(value), separators=(",", ":"), ensure_ascii=False)


def _number(x):
    x = float(x)
    return int(x) if x.is_integer() else round(x, 2)


def write_output(rows: list[dict], out: Path) -> None:
    header = official_header()
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        for row in rows:
            vals = []
            for col in header:
                v = row.get(col)
                if col in JSON_COLUMNS:
                    v = _compact(v if v is not None else "[]")
                elif col == "unallocated_budget_usd":
                    v = _number(v)
                vals.append(v)
            w.writerow(vals)


def validate(out: Path, requests: list[dict]) -> bool:
    results = []

    def check(name: str, ok: bool, detail: str = ""):
        results.append(ok)
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))

    raw = out.read_bytes()
    with out.open(encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        header = next(reader)
        rows = [dict(zip(header, r)) for r in reader]
    print(f"\nValidating {out}")
    check("header matches dataset/output.csv exactly", header == official_header())
    check("UTF-8, LF line endings", b"\r\n" not in raw and raw.decode("utf-8") is not None)
    check("row count == request count", len(rows) == len(requests), f"{len(rows)} vs {len(requests)}")
    ids = [r["case_id"] for r in rows]
    req_ids = [r["case_id"] for r in requests]
    check("case_ids unique", len(ids) == len(set(ids)), f"{len(ids) - len(set(ids))} duplicates")
    check("case_ids match requests (same order)", ids == req_ids,
          f"missing {len(set(req_ids) - set(ids))}, extra {len(set(ids) - set(req_ids))}")

    bad_json = []
    for r in rows:
        for col in JSON_COLUMNS:
            try:
                v = json.loads(r[col])
                if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
                    bad_json.append(f"{r['case_id']}.{col}")
            except (json.JSONDecodeError, KeyError):
                bad_json.append(f"{r['case_id']}.{col}")
    check("every _json cell is a list of objects", not bad_json, ", ".join(bad_json[:5]))

    budgets = {r["case_id"]: float(r["budget_usd"] or 0) for r in requests}
    bad_sum, bad_num = [], []
    for r in rows:
        try:
            unalloc = float(r["unallocated_budget_usd"])
        except ValueError:
            bad_num.append(r["case_id"])
            continue
        try:
            total = sum(float(a["allocation_usd"]) for a in json.loads(r["allocations_json"]))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            bad_sum.append(r["case_id"])
            continue
        if r["case_id"] in budgets and abs(total + unalloc - budgets[r["case_id"]]) > 0.01:
            bad_sum.append(r["case_id"])
    check("unallocated_budget_usd is a number", not bad_num, ", ".join(bad_num[:5]))
    check("sum(allocations) + unallocated == budget", not bad_sum, ", ".join(bad_sum[:5]))
    ok = all(results)
    print(f"  => {'ALL PASS' if ok else 'SOME CHECKS FAILED'}")
    return ok


# --------------------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--requests", default="dataset/marketing_requests.csv")
    ap.add_argument("--out", default="output.csv")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--cases", nargs="*", help="only these case_ids")
    ap.add_argument("--limit", type=int, help="only the first N requests")
    ap.add_argument("--no-llm", action="store_true", help="baseline allocation only, no model calls")
    ap.add_argument("--force", action="store_true", help="rerun cases that already have a saved result")
    ap.add_argument("--cache-only", action="store_true",
                    help="answer every model call from code/cache/llm/ and never send a request "
                         "(a cache miss makes that case fall back to the template answer)")
    args = ap.parse_args()
    if args.cache_only:
        llm.CACHE_ONLY = True
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

    req_path, out = _resolve(args.requests), _resolve(args.out)
    requests = load_requests(req_path)
    selected = [r for r in requests if not args.cases or r["case_id"] in set(args.cases)]
    if args.limit:
        selected = selected[: args.limit]
    req_file = _requests_arg(req_path)
    use_llm = not args.no_llm
    results_dir = CODE_DIR / "cache" / ("results" if use_llm else "results_baseline")

    todo = [r["case_id"] for r in selected if args.force or not (results_dir / f"{r['case_id']}.json").exists()]
    print(f"{len(selected)} cases selected from {req_path.name}; {len(selected) - len(todo)} already done, "
          f"{len(todo)} to run with {args.workers} workers ({'LLM' if use_llm else 'baseline only'})")

    run_id = None
    if use_llm and todo and not args.cache_only:
        run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + req_path.stem
        llm.RUN_ID = run_id  # every usage.jsonl entry of this run carries it
        RUNS_LOG.parent.mkdir(parents=True, exist_ok=True)
        with RUNS_LOG.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps({"run_id": run_id, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                "requests": req_path.name, "out": str(out.name), "workers": args.workers,
                                "cases": len(todo), "force": args.force}) + "\n")
        print(f"run_id {run_id} (usage entries are tagged with it)")

    signal.signal(signal.SIGINT, lambda *_: (_stop.set(), print("\nStopping after running cases finish...")))
    done, fallbacks, secs, models = 0, 0, [], Counter()
    t_start = time.time()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        pending = {}
        queue = list(todo)
        while (queue or pending) and not (_stop.is_set() and not pending):
            while queue and len(pending) < args.workers and not _stop.is_set():
                cid = queue.pop(0)
                pending[pool.submit(run_one, cid, req_file, use_llm, results_dir)] = cid
            finished, _ = wait(list(pending), timeout=1.0, return_when=FIRST_COMPLETED)
            for fut in finished:
                cid = pending.pop(fut)
                try:
                    res = fut.result()
                except Exception as exc:
                    print(f"  {cid}: worker error {exc}")
                    continue
                tr = res["trace"]
                done += 1
                fallbacks += int(bool(tr.get("fallback")))
                secs.append(tr.get("wall_s") or 0)
                used = tr.get("models_used") or []
                models.update(used)
                api = (tr.get("tokens") or {}).get("api", {})
                flags = ("FALLBACK " if tr.get("fallback") else "") + \
                        (f"repair-retry({tr['repair_retry'].get('kept')}) " if tr.get("repair_retry") else "")
                print(f"[{done}/{len(todo)}] {cid:<9} {tr.get('wall_s', 0):6.1f}s  {flags}"
                      f"models={','.join(used) or '-'} api_calls={api.get('calls', 0)}  | "
                      f"fallbacks={fallbacks} avg={sum(secs) / len(secs):.1f}s/case "
                      f"elapsed={time.time() - t_start:.0f}s")
    if _stop.is_set():
        print(f"Interrupted: {done} cases finished and saved. Rerun the same command to resume.")

    # the output always covers every request in the file: --cases/--limit only choose what to run,
    # so a partial rerun never shrinks output.csv to the rerun cases
    rows, missing = [], []
    for r in requests:
        f = results_dir / f"{r['case_id']}.json"
        if f.exists():
            rows.append(json.loads(f.read_text(encoding="utf-8")))
        else:
            missing.append(r["case_id"])
    write_output(rows, out)
    print(f"\nWrote {len(rows)} rows to {out}" + (f" ({len(missing)} cases missing)" if missing else ""))
    if secs:
        print(f"Run: {done} cases in {time.time() - t_start:.0f}s wall, avg {sum(secs) / len(secs):.1f}s per case "
              f"(per-case time; cases overlap across {args.workers} workers), fallbacks {fallbacks}")
        print(f"Models used this run: {dict(models)}")
    ok = validate(out, requests)
    return 0 if ok and not missing else 1


if __name__ == "__main__":
    sys.exit(main())

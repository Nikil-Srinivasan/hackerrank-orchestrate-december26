"""Rebuild the traces of cases an earlier job finished, from cached model answers only.

The first 500-case job ran before tool traces were kept per thread, so its traces can list
other cases' tool calls. Its answers are fine. This script reruns those cases with the agent
version that job used (agent_v1_snapshot/) in cache-only mode, so no request is sent and every
model answer is read back from code/cache/llm/. A rebuilt trace replaces the old one only if
the rerun reproduces the saved answer exactly.

    python code/regen_traces.py mark     # right after stopping the old job: list its finished cases
    python code/regen_traces.py regen    # any time later: rebuild their traces (no API calls)

Result files in code/cache/results/ and output.csv are never modified.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
ROOT = CODE_DIR.parent
SNAPSHOT = ROOT / "agent_v1_snapshot"
RESULTS = CODE_DIR / "cache" / "results"
TRACES = CODE_DIR / "traces"
LIST_FILE = CODE_DIR / "cache" / "old_job_cases.txt"


def scored_ids(requests: Path) -> list[str]:
    import csv
    with requests.open(encoding="utf-8", newline="") as f:
        return [r["case_id"] for r in csv.DictReader(f)]


def mark(args) -> int:
    ids = [c for c in scored_ids(ROOT / args.requests) if (RESULTS / f"{c}.json").exists()]
    if LIST_FILE.exists() and not args.overwrite:
        print(f"{LIST_FILE} already exists ({len(LIST_FILE.read_text().split())} cases). "
              "Pass --overwrite to replace it.")
        return 1
    LIST_FILE.write_text("\n".join(ids) + "\n", encoding="utf-8", newline="\n")
    print(f"Marked {len(ids)} finished cases in {LIST_FILE}")
    return 0


def regen(args) -> int:
    if not SNAPSHOT.exists():
        print(f"Missing {SNAPSHOT}: the agent version of the old job is needed to reproduce its prompts.")
        return 1
    if not LIST_FILE.exists():
        print(f"Missing {LIST_FILE}: run `python code/regen_traces.py mark` first.")
        return 1
    ids = LIST_FILE.read_text(encoding="utf-8").split()
    if args.cases:
        ids = [c for c in ids if c in set(args.cases)]
    # the snapshot keeps its own cache folder: give it a fresh copy of the model and creative caches
    for sub in ("llm", "creative"):
        src, dst = CODE_DIR / "cache" / sub, SNAPSHOT / "cache" / sub
        if dst.exists():
            shutil.rmtree(dst)
        if src.exists():
            shutil.copytree(src, dst)
    for sub in ("results", "traces"):
        shutil.rmtree(SNAPSHOT / ("cache" if sub == "results" else "") / sub, ignore_errors=True)

    print(f"Rerunning {len(ids)} cases with {SNAPSHOT.name} in cache-only mode (no requests are sent)...")
    cmd = [sys.executable, str(SNAPSHOT / "main.py"), "--requests", args.requests, "--out",
           str(SNAPSHOT / "cache" / "regen_output.csv"), "--workers", str(args.workers), "--force",
           "--cache-only", "--cases", *ids]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    (SNAPSHOT / "cache" / "regen_run.log").write_text(proc.stdout + proc.stderr, encoding="utf-8")

    same, differ, missing, misses = [], [], [], []
    for cid in ids:
        new_row = SNAPSHOT / "cache" / "results" / f"{cid}.json"
        new_trace = SNAPSHOT / "traces" / f"{cid}.json"
        old_row = RESULTS / f"{cid}.json"
        if not (new_row.exists() and new_trace.exists() and old_row.exists()):
            missing.append(cid)
            continue
        if json.loads(new_row.read_text(encoding="utf-8")) != json.loads(old_row.read_text(encoding="utf-8")):
            differ.append(cid)
            continue
        doc = json.loads(new_trace.read_text(encoding="utf-8"))
        tr = doc["trace"]
        if any("cache miss" in str(e) for e in (tr.get("errors") or []) + [c.get("error") for c in tr.get("llm_calls") or []]):
            misses.append(cid)
        tr["trace_regenerated"] = {
            "how": "rerun with the original agent version in cache-only mode; every model answer was read back "
                   "from the cache of the original job, and the rerun reproduced the saved output row exactly",
            "why": "the original job's tool trace was shared between worker threads",
            "note": "llm_calls here show cache hits; the original requests and tokens are in code/cache/usage.jsonl "
                    "and code/evaluation/usage_report.md"}
        if not args.dry_run:
            (TRACES / f"{cid}.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1, default=str),
                                                encoding="utf-8")
        same.append(cid)

    print(f"Rebuilt traces: {len(same)}{' (dry run, nothing written)' if args.dry_run else ''}")
    if misses:
        print(f"  {len(misses)} of them needed the JSON-retry prompt (the original first answer was invalid JSON): "
              f"{', '.join(misses[:10])}")
    if differ:
        print(f"Row differs from the saved answer, trace NOT replaced ({len(differ)}): {', '.join(differ[:20])}")
    if missing:
        print(f"Could not rerun ({len(missing)}): {', '.join(missing[:20])}  (see {SNAPSHOT.name}/cache/regen_run.log)")
    return 0 if not differ and not missing else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["mark", "regen"])
    ap.add_argument("--requests", default="dataset/marketing_requests.csv")
    ap.add_argument("--cases", nargs="*", help="regen: only these case_ids from the list")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--dry-run", action="store_true", help="regen: compare only, do not replace traces")
    ap.add_argument("--overwrite", action="store_true", help="mark: replace an existing list")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    return mark(args) if args.command == "mark" else regen(args)


if __name__ == "__main__":
    raise SystemExit(main())

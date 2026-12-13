"""Token and cost report for the run that produced a submitted CSV -> usage_report.md.

Reads code/cache/usage.jsonl, where llm.py logs every model request and every cache hit.
Entries are selected by case_id (the cases in the requests file) and, optionally, by run_id
(main.py tags each batch run; see code/cache/runs.jsonl) and by a time window.

    python code/evaluation/usage_report.py                                # all entries for scored cases
    python code/evaluation/usage_report.py --since 2026-12-12T17:39:00Z   # one run window
    python code/evaluation/usage_report.py --run-id 20261213T090000Z-marketing_requests

Real API calls and cache hits are reported separately: a cache hit sent nothing to the
provider and costs nothing, but its tokens show what a cold rerun would need.
Cost: the free tier costs $0. A paid-tier equivalent is computed only from prices filled in
code/model_config.json (prices_usd_per_1m_tokens); unset prices are reported as such.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
ROOT = CODE_DIR.parent
USAGE = CODE_DIR / "cache" / "usage.jsonl"
RUNS = CODE_DIR / "cache" / "runs.jsonl"
CONFIG = CODE_DIR / "model_config.json"


def _path(p: str) -> Path:
    q = Path(p)
    return q if q.is_absolute() else ROOT / q


def provider(model: str) -> str:
    return "Groq" if model.startswith("groq:") else "Google Gemini API (free tier)"


def error_kind(err: str | None) -> str:
    e = (err or "").lower()
    if e.startswith("invalid_json"):
        return "invalid_json"
    if "429" in e or "resource_exhausted" in e:
        return "429"
    if any(c in e for c in ("503", "504", "500", "unavailable", "deadline", "timeout")):
        return "5xx/timeout"
    return "other"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--requests", default="dataset/marketing_requests.csv")
    ap.add_argument("--usage", default=str(USAGE))
    ap.add_argument("--run-id", action="append", help="only entries tagged with this run_id (repeatable)")
    ap.add_argument("--since", help="only entries at or after this UTC time (ISO, e.g. 2026-12-12T17:39:00Z)")
    ap.add_argument("--until", help="only entries before this UTC time")
    ap.add_argument("--phases", default="plan,write,media", help="phases that belong to the agent run (judge excluded)")
    ap.add_argument("--out", default="code/evaluation/usage_report.md")
    ap.add_argument("--note", help="a short note printed under the header (for example, what the window includes)")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    req_path = _path(args.requests)
    with req_path.open(encoding="utf-8", newline="") as f:
        case_ids = [r["case_id"] for r in csv.DictReader(f)]
    wanted, phases = set(case_ids), set(args.phases.split(","))
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    prices = {k: v for k, v in (cfg.get("prices_usd_per_1m_tokens") or {}).items() if not k.startswith("_")}

    entries = []
    for line in _path(args.usage).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        if e.get("case_id") not in wanted or e.get("phase") not in phases:
            continue
        if args.run_id and e.get("run_id") not in set(args.run_id):
            continue
        if args.since and e["ts"] < args.since:
            continue
        if args.until and e["ts"] >= args.until:
            continue
        entries.append(e)
    if not entries:
        print("No usage entries match the selection.")
        return 1

    api = defaultdict(lambda: {"ok": 0, "429": 0, "5xx/timeout": 0, "invalid_json": 0, "other": 0,
                               "in": 0, "out": 0, "think": 0, "phases": set()})
    cached = defaultdict(lambda: {"hits": 0, "in": 0, "out": 0, "think": 0})
    by_phase = defaultdict(lambda: {"api_ok": 0, "in": 0, "out": 0, "think": 0, "cached": 0})
    cases_with_calls = set()
    for e in entries:
        m = e["model"]
        if e.get("cached"):
            c = cached[m]
            c["hits"] += 1
            c["in"] += e.get("prompt_tokens") or 0
            c["out"] += e.get("output_tokens") or 0
            c["think"] += e.get("thinking_tokens") or 0
            by_phase[e["phase"]]["cached"] += 1
            continue
        a = api[m]
        a["phases"].add(e["phase"])
        if e.get("ok"):
            a["ok"] += 1
            by_phase[e["phase"]]["api_ok"] += 1
            cases_with_calls.add(e["case_id"])
        else:
            a[error_kind(e.get("error"))] += 1
        # tokens are billed for answered requests (failed ones log 0; invalid JSON still used tokens)
        for k_src, k in (("prompt_tokens", "in"), ("output_tokens", "out"), ("thinking_tokens", "think")):
            a[k] += e.get(k_src) or 0
            by_phase[e["phase"]][k] += e.get(k_src) or 0

    n_cases = len(case_ids)
    tot = {k: sum(a[k] for a in api.values()) for k in ("ok", "429", "5xx/timeout", "invalid_json", "other", "in", "out", "think")}
    sent = tot["ok"] + tot["429"] + tot["5xx/timeout"] + tot["invalid_json"] + tot["other"]
    all_tokens = tot["in"] + tot["out"] + tot["think"]
    first, last = min(e["ts"] for e in entries), max(e["ts"] for e in entries)
    run_ids = sorted({e.get("run_id") for e in entries if e.get("run_id")})
    untagged = sum(1 for e in entries if not e.get("run_id"))

    def cost(m, a):
        p = prices.get(m) or {}
        if p.get("input") is None or p.get("output") is None:
            return None
        return (a["in"] * p["input"] + (a["out"] + a["think"]) * p["output"]) / 1e6

    paid = {m: cost(m, a) for m, a in api.items()}
    known = [v for v in paid.values() if v is not None]

    L = ["# Usage report", "",
         f"Run covered: the {n_cases} requests in `{req_path.relative_to(ROOT).as_posix()}`; usage entries from "
         f"`code/cache/usage.jsonl` with phase in {sorted(phases)}, timestamps {first} to {last} (UTC).",
         (f"Run IDs: {', '.join(run_ids)}" + (f"; {untagged} entries predate run tagging." if untagged else "."))
         if run_ids else "Entries carry no run_id (they predate run tagging); the selection is by case_id"
         + (f" and time window ({args.since or 'start'} to {args.until or 'end'})." if args.since or args.until else "."),
         "",
         *([f"> **Note.** {args.note}", ""] if args.note else []),
         "## Totals", "",
         f"- Real API requests sent: **{sent}**. Answered: {tot['ok']}. Rejected or failed: "
         f"{sent - tot['ok']} (429: {tot['429']}, 5xx/timeout: {tot['5xx/timeout']}, invalid JSON: {tot['invalid_json']}, "
         f"other: {tot['other']}).",
         f"- Tokens on real requests: input **{tot['in']:,}**, output **{tot['out']:,}**, thinking **{tot['think']:,}**; "
         f"total {all_tokens:,}.",
         f"- Average per request in the run ({n_cases} requests): **{all_tokens / n_cases:,.0f} tokens** "
         f"(input {tot['in'] / n_cases:,.0f}, output {tot['out'] / n_cases:,.0f}, thinking {tot['think'] / n_cases:,.0f}) "
         f"and {tot['ok'] / n_cases:.2f} answered API calls. {len(cases_with_calls)} of {n_cases} requests made at least "
         "one real API call; the rest were answered from the cache.",
         f"- Cache hits (no request sent, listed separately below): **{sum(c['hits'] for c in cached.values())}**.",
         "- Cost actually paid: **$0.00**, because every request used the free tier.",
         ("- Paid-tier equivalent: **${:,.4f}**".format(sum(known)) + (" (some models have no price set)" if len(known) < len(paid) else "")
          if known else "- Paid-tier equivalent: **not computed**. The per-model prices in `code/model_config.json` "
          "(`prices_usd_per_1m_tokens`) are unverified placeholders (null). Fill them in from the provider's "
          "pricing page to get this figure."),
         "",
         "## Real API calls by provider and model", "",
         "| provider | model | phases | answered | 429 | 5xx/timeout | invalid JSON | other errors | input tokens | output tokens | thinking tokens | paid-tier equivalent |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for m, a in sorted(api.items(), key=lambda kv: -kv[1]["ok"]):
        c = paid[m]
        L.append(f"| {provider(m)} | {m} | {', '.join(sorted(a['phases']))} | {a['ok']} | {a['429']} | {a['5xx/timeout']} | "
                 f"{a['invalid_json']} | {a['other']} | {a['in']:,} | {a['out']:,} | {a['think']:,} | "
                 f"{'price not set' if c is None else f'${c:,.4f}'} |")
    L += [f"| **total** | | | {tot['ok']} | {tot['429']} | {tot['5xx/timeout']} | {tot['invalid_json']} | {tot['other']} | "
          f"{tot['in']:,} | {tot['out']:,} | {tot['think']:,} | {'n/a' if not known else f'${sum(known):,.4f}'} |", "",
          "## Real API calls by phase", "",
          "| phase | answered | input tokens | output tokens | thinking tokens | cache hits |", "|---|---|---|---|---|---|"]
    for ph, b in sorted(by_phase.items()):
        L.append(f"| {ph} | {b['api_ok']} | {b['in']:,} | {b['out']:,} | {b['think']:,} | {b['cached']} |")
    L += ["", "## Cached calls (not sent to the provider, $0)", "",
          "These are earlier answers to identical prompts, read back from `code/cache/llm/`. "
          "The token columns show what the original request used.", "",
          "| model | cache hits | input tokens | output tokens | thinking tokens |", "|---|---|---|---|---|"]
    for m, c in sorted(cached.items(), key=lambda kv: -kv[1]["hits"]):
        L.append(f"| {m} | {c['hits']} | {c['in']:,} | {c['out']:,} | {c['think']:,} |")
    if not cached:
        L.append("| (none) | 0 | 0 | 0 | 0 |")
    L += ["", "## Notes", "",
          "- Token counts are the provider's own usage metadata for each answered request. Failed requests "
          "(429, 5xx) are logged with 0 tokens.",
          "- 429 rejections do not count toward the daily request quota. 5xx failures are counted locally, "
          "as a cautious choice.",
          "- The evaluator's optional LLM judge (phase `judge`) is not part of the agent run and is excluded here.",
          "- Prices: free tier, so $0 was paid. No paid-tier price is assumed unless it is filled in "
          "`code/model_config.json`."]

    out = _path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(L) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(entries)} entries ({first} .. {last}); API sent {sent}, answered {tot['ok']}, "
          f"cache hits {sum(c['hits'] for c in cached.values())}; tokens in/out/think {tot['in']:,}/{tot['out']:,}/{tot['think']:,}; "
          f"avg {all_tokens / n_cases:,.0f} tokens per request")
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

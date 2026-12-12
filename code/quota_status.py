"""Print today's (Pacific day) model usage from code/cache/usage.jsonl against the daily limits.

    python code/quota_status.py
"""

import json
import sys
from datetime import datetime, timezone

import llm


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    today = llm.pacific_date()
    reset = llm.next_pacific_midnight_utc().strftime("%Y-%m-%d %H:%M UTC")
    exhausted = {}
    if llm.QUOTA_FILE.exists():
        exhausted = json.loads(llm.QUOTA_FILE.read_text(encoding="utf-8")).get("exhausted", {})
    now = datetime.now(timezone.utc)

    stats: dict[str, dict] = {}
    for e in llm.read_usage():
        if not e.get("ts") or llm.pacific_date(llm._parse_ts(e["ts"])) != today:
            continue
        s = stats.setdefault(e["model"], {"requests": 0, "ok": 0, "r429": 0, "errors": 0, "cached": 0,
                                          "in": 0, "out": 0, "think": 0})
        if e.get("cached"):
            s["cached"] += 1
            continue
        err = str(e.get("error") or "")
        if err.startswith("429"):
            s["r429"] += 1
        else:
            s["requests"] += 1
            s["ok" if e.get("ok") else "errors"] += 1
        s["in"] += e.get("prompt_tokens") or 0
        s["out"] += e.get("output_tokens") or 0
        s["think"] += e.get("thinking_tokens") or 0

    models = list(dict.fromkeys([m for p in ("plan", "write", "media") for m in llm.model_chain(p)] + list(stats)))
    phases = {m: ",".join(p for p in ("plan", "write", "media") if m in llm.model_chain(p)) for m in models}
    print(f"Pacific day {today}  (resets {reset})\n")
    hdr = f"{'model':<24}{'phases':<18}{'used/limit':>12}{'left':>7}{'ok':>5}{'err':>5}{'429':>5}{'cache':>7}" \
          f"{'in_tok':>9}{'out_tok':>9}{'think':>8}  status"
    print(hdr)
    print("-" * len(hdr))
    for m in models:
        s = stats.get(m, {"requests": 0, "ok": 0, "r429": 0, "errors": 0, "cached": 0, "in": 0, "out": 0, "think": 0})
        rpd = llm.limits_for(m).get("rpd")
        left = "-" if rpd is None else max(rpd - s["requests"], 0)
        until = exhausted.get(m)
        if until and llm._parse_ts(until) > now:
            status = f"EXHAUSTED until {until}"
        elif rpd is not None and s["requests"] >= rpd:
            status = "AT LIMIT"
        else:
            status = "ok"
        used = f"{s['requests']}/{rpd if rpd is not None else '∞'}"
        print(f"{m:<24}{phases.get(m, ''):<18}{used:>12}{left:>7}{s['ok']:>5}{s['errors']:>5}{s['r429']:>5}"
              f"{s['cached']:>7}{s['in']:>9}{s['out']:>9}{s['think']:>8}  {status}")
    print("\nused = requests sent today that count toward the daily limit (cache hits and 429 rejections excluded).")
    return 0


if __name__ == "__main__":
    sys.exit(main())

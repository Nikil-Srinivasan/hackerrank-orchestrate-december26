"""Print every data tool's output for one case.

Usage:
    python code/inspect_case.py case_01 --sample   # reads sample_marketing_requests.csv
    python code/inspect_case.py case_123           # reads marketing_requests.csv
"""

import argparse
import json
import sys
import textwrap

import tools

WIDTH = 60  # max chars per table cell


def section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def cell(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).replace("\n", " ")
    return s if len(s) <= WIDTH else s[: WIDTH - 1] + "…"


def table(rows: list[dict], cols: list[str] | None = None) -> None:
    if not rows:
        print("  (none)")
        return
    cols = cols or list(rows[0].keys())
    data = [[cell(r.get(c)) for c in cols] for r in rows]
    widths = [max(len(c), *(len(row[i]) for row in data)) for i, c in enumerate(cols)]
    print("  " + "  ".join(c.ljust(w) for c, w in zip(cols, widths)))
    print("  " + "  ".join("-" * w for w in widths))
    for row in data:
        print("  " + "  ".join(v.ljust(w) for v, w in zip(row, widths)))


def wrap(label: str, text: str | None, indent: int = 4) -> None:
    pad = " " * indent
    print(f"{pad}{label}:")
    for line in textwrap.wrap(text or "-", 100):
        print(f"{pad}  {line}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("case_id")
    ap.add_argument("--sample", action="store_true", help="use sample_marketing_requests.csv")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    req_file = "sample_marketing_requests.csv" if args.sample else "marketing_requests.csv"
    req = tools.get_request(args.case_id, req_file)
    section(f"get_request({args.case_id!r}, {req_file!r})")
    if not req:
        print("  case not found")
        return 1
    for k, v in req.items():
        if k == "question":
            wrap(k, v, 2)
        else:
            print(f"  {k:<22} {cell(v)}")
    as_of = req["as_of"]

    brief = tools.get_brief(req["campaign_id"])
    section(f"get_brief({req['campaign_id']!r})")
    if brief:
        print(f"  file: {brief['file']}\n")
        print(textwrap.indent(brief["text"].strip(), "  | "))
    else:
        print("  (no brief found)")

    scopes = tools.get_scopes(args.case_id)
    section(f"get_scopes({args.case_id!r})")
    table(scopes, ["scope_id", "country", "region", "platform", "channel", "device", "os",
                   "language", "age_band", "eligible", "max_spend_usd", "audience"])
    scope_ids = [s["scope_id"] for s in scopes]

    deliveries = tools.get_deliveries(scope_ids, as_of)
    section(f"get_deliveries({len(scope_ids)} scopes, as_of={as_of})")
    table(deliveries, ["delivery_id", "scope_id", "ad_id", "delivery_date", "impressions",
                       "clicks", "interactions", "video_starts", "spend_usd"])
    d_ids = [d["delivery_id"] for d in deliveries]

    section(f"get_outcomes({len(d_ids)} deliveries, as_of={as_of})")
    table(tools.get_outcomes(d_ids, as_of), ["delivery_id", "event", "stage", "count", "status",
                                             "reported_on", "settles_on", "report_id",
                                             "measurement_definition"])

    section(f"get_secondary({len(d_ids)} deliveries, as_of={as_of})")
    table(tools.get_secondary(d_ids, as_of), ["delivery_id", "metric", "numerator", "denominator",
                                              "rate_pct", "window_days", "status", "reported_on",
                                              "settles_on", "report_id"])

    section(f"get_ad_limits({len(scope_ids)} scopes, as_of={as_of})")
    table(tools.get_ad_limits(scope_ids, as_of), ["limit_id", "scope_id", "ad_id", "status",
                                                  "max_spend_usd", "remaining_capacity",
                                                  "effective_on", "reported_on", "reason"])

    section(f"get_ab_tests({len(d_ids)} deliveries, as_of={as_of})")
    tests = tools.get_ab_tests(d_ids, as_of)
    if not tests:
        print("  (none)")
    for t in tests:
        print(f"  {t['comparison_id']}  reported_on={t['reported_on']}")
        for arm, ids in t["arms"].items():
            print(f"    {arm}: {', '.join(ids)}")
            wrap("changed_element", t["changed_element"][arm], 6)
            wrap("held_fixed", t["held_fixed"][arm], 6)
            wrap("assignment_method", t["assignment_method"][arm], 6)

    section(f"get_video_segments({len(d_ids)} deliveries, as_of={as_of})")
    table(tools.get_video_segments(d_ids, as_of), ["segment_report_id", "delivery_id", "start", "end",
                                                   "playbacks_at_start", "playbacks_at_end",
                                                   "retention_pct", "cta_clicks", "reported_on"])

    ad_ids = sorted({d["ad_id"] for d in deliveries}, key=lambda a: (len(a), a))
    section(f"get_ad(...) for {len(ad_ids)} ads seen in deliveries")
    for ad_id in ad_ids:
        ad = tools.get_ad(ad_id)
        if not ad:
            print(f"  {ad_id}: not found")
            continue
        print(f"  {ad['ad_id']}  [{ad['ad_source']}] {ad['brand']}  cta={ad['cta']!r}")
        wrap("copy", ad["copy"])
        for m in ad["media_paths"]:
            print(f"    media: {m['path']}  exists={m['exists']}")

    peers = tools.get_peer_benchmarks(req["campaign_id"], as_of)
    section(f"get_peer_benchmarks({req['campaign_id']!r}, as_of={as_of})")
    if not peers:
        print("  (none)")
    for p in peers:
        print(f"  {p['ad_id']}  {p['brand']}  cta={p['cta']!r}")
        wrap("copy", p["ad_copy"])
        rows = [{**d, "where": f"{(d.get('scope') or {}).get('region')} / {(d.get('scope') or {}).get('channel')}"}
                for d in p["deliveries"]]
        table(rows, ["delivery_id", "where", "delivery_date", "impressions", "clicks", "spend_usd"])
        table(p["outcomes"], ["delivery_id", "event", "count", "status", "reported_on"])
        table(p["secondary"], ["delivery_id", "metric", "rate_pct", "status", "reported_on"])
        print()

    section("TRACE")
    for t in tools.TRACE:
        print("  " + json.dumps(t, default=str)[:160])
    return 0


if __name__ == "__main__":
    sys.exit(main())

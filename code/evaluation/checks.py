"""Independent checks of one output row against the raw SQLite data.

This module deliberately does not import facts.py, agent.py or tools.py: it reloads the
dataset itself and recomputes every number it checks, so it is a second opinion on the
agent rather than a replay of it. The only things taken from the agent's trace are what
the evaluator cannot know on its own: which tools were called, and the values the plan
step extracted from the question text (unit values, minimum outcomes, test prices).

    from evaluation.checks import Dataset, check_case
    ds = Dataset(dataset_dir, "marketing_requests.csv")
    results = check_case(ds, row, trace)   # -> list of {"check", "group", "status", "reason"}

Statuses: "pass", "warn" (looks wrong or unverifiable, needs a human look), "fail" (breaks a
hard rule of the task or the output contract).
"""

from __future__ import annotations

import csv
import json
import math
import re
import sqlite3
from pathlib import Path

PASS, WARN, FAIL = "pass", "warn", "fail"
PRIMARY_UNITS = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}
STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
                "nine": 9, "ten": 10, "fourteen": 14, "fifteen": 15, "twenty": 20, "thirty": 30,
                "sixty": 60, "ninety": 90}
MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)")


# --------------------------------------------------------------------------- data

def _rows(path: Path, table: str) -> list[dict]:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f"SELECT * FROM {table}")]
    finally:
        con.close()


def _num(v: str | None):
    if v is None or str(v).strip() == "":
        return None
    try:
        return float(v)
    except ValueError:
        return v


class Dataset:
    """Every table loaded once and indexed (the whole dataset is a few thousand rows)."""

    def __init__(self, dataset_dir: Path, requests_file: str):
        d = Path(dataset_dir)
        self.dir = d
        with (d / requests_file).open(encoding="utf-8", newline="") as f:
            self.requests = {r["case_id"]: {k: _num(v) if k not in ("case_id", "campaign_id", "question", "as_of",
                                                                     "decision_deadline", "objective", "success_event",
                                                                     "secondary_metric", "secondary_operator")
                                            else (v or None) for k, v in r.items()}
                             for r in csv.DictReader(f)}
        self.scopes = {r["scope_id"]: r for r in _rows(d / "case_scopes.sqlite", "case_scopes")}
        self.deliveries = {r["delivery_id"]: r for r in _rows(d / "delivery_report.sqlite", "delivery_report")}
        self.outcomes = _rows(d / "outcome_reports.sqlite", "outcome_reports")
        self.secondary = _rows(d / "secondary_reports.sqlite", "secondary_reports")
        self.ads = {r["ad_id"]: r for r in _rows(d / "ads.sqlite", "ads")}
        self.limits = _rows(d / "ad_limits.sqlite", "ad_limits")
        self.ab = _rows(d / "ab_tests.sqlite", "ab_tests")
        self.segments = {r["segment_report_id"]: r for r in _rows(d / "video_segment_metrics.sqlite",
                                                                  "video_segment_metrics")}
        self.outcome_by_id = {r["report_id"]: r for r in self.outcomes}
        self.secondary_by_id = {r["report_id"]: r for r in self.secondary}
        self.limit_by_id = {r["limit_id"]: r for r in self.limits}
        self.comparisons: dict[str, list[dict]] = {}
        for r in self.ab:
            self.comparisons.setdefault(r["comparison_id"], []).append(r)
        self.briefs = {p.name: p.read_text(encoding="utf-8") for p in sorted((d / "campaign_briefs").glob("*.md"))}

    # ---- case views
    def case_scopes(self, case_id: str) -> dict[str, dict]:
        return {k: v for k, v in self.scopes.items() if v["case_id"] == case_id}

    def case_deliveries(self, case_id: str, as_of: str) -> list[dict]:
        scopes = self.case_scopes(case_id)
        return [d for d in self.deliveries.values() if d["scope_id"] in scopes and d["delivery_date"] <= as_of]

    def latest(self, rows: list[dict], as_of: str) -> dict | None:
        visible = [r for r in rows if r["reported_on"] <= as_of]
        return max(visible, key=lambda r: r["reported_on"]) if visible else None

    def active_limit(self, scope_id: str, ad_id: str, as_of: str) -> dict | None:
        rows = [l for l in self.limits if l["scope_id"] == scope_id and l["ad_id"] == ad_id
                and l["reported_on"] <= as_of and l["effective_on"] <= as_of]
        return max(rows, key=lambda l: (l["reported_on"], l["effective_on"])) if rows else None

    def brief_for(self, campaign_id: str) -> str | None:
        pat = re.compile(rf"\b{re.escape(campaign_id)}\b")
        return next((name for name, text in self.briefs.items() if pat.search(text)), None)

    def peer_ad(self, ad_id: str) -> bool:
        return (self.ads.get(ad_id) or {}).get("ad_source") == "peer"


# --------------------------------------------------------------------------- independent metrics

def implied_window(metric: str | None) -> int | None:
    m = re.match(r"^([a-z]+|\d+)[_-]day", metric or "")
    if not m:
        return None
    return int(m.group(1)) if m.group(1).isdigit() else NUMBER_WORDS.get(m.group(1))


def option_metrics(ds: Dataset, req: dict, ad_id: str, scope_id: str, plan: dict, overrides: dict) -> dict | None:
    """Recompute spend, outcomes, primary and secondary for one (ad, scope) from raw rows."""
    as_of = req["as_of"]
    dels = [d for d in ds.deliveries.values() if d["ad_id"] == ad_id and d["scope_id"] == scope_id
            and d["delivery_date"] <= as_of]
    if not dels:
        return None
    ids = [d["delivery_id"] for d in dels]
    spend = round(sum(d["spend_usd"] for d in dels), 2)

    n, pending, missing, reported = 0, False, False, 0
    for d in ids:
        snap = ds.latest([o for o in ds.outcomes if o["delivery_id"] == d and o["event"] == req["success_event"]], as_of)
        if snap is None:
            missing = True
        elif snap["count"] is None:
            pending, reported = True, reported + 1
        else:
            n, reported = n + snap["count"], reported + 1
    p_status = "pending" if pending else "unavailable" if missing else "confirmed"
    objective = req["objective"]
    unit_value = req.get("outcome_value_usd")
    if unit_value is None:
        unit_value = ((overrides or {}).get("unit_values") or (plan or {}).get("unit_values") or {}).get(ad_id)
    incentive = req.get("incentive_cost_usd")
    if incentive is None:
        incentive = (overrides or {}).get("incentive_cost") or (plan or {}).get("incentive_cost") or 0.0
    p_value = None
    if objective == "cost_per_outcome":
        if p_status == "confirmed":
            if n > 0:
                p_value = round(spend / n, 2)
            else:
                p_status = "unavailable"
    elif objective == "net_value":
        if unit_value is None:
            p_status = "unavailable"
        elif p_status == "confirmed":
            p_value = round(n * (float(unit_value) - float(incentive)) - spend, 2)
    elif objective == "max_confirmed_outcomes":
        if p_status == "confirmed":
            p_value = n
    else:
        p_status = "unavailable"

    metric = req.get("secondary_metric")
    num = den = 0
    s_pending = s_missing = False
    windows, s_reported = [], 0
    for d in ids:
        snap = ds.latest([s for s in ds.secondary if s["delivery_id"] == d and s["metric"] == metric], as_of)
        if snap is None:
            s_missing = True
            continue
        s_reported += 1
        windows.append(snap["window_days"])
        if snap["numerator"] is None:
            s_pending = True
            continue
        num += snap["numerator"]
        den += snap["denominator"] or 0
    implied = implied_window(metric)
    if not metric:
        s_status = "unavailable"
    elif s_pending:
        s_status = "pending"
    elif s_missing or not s_reported:
        s_status = "unavailable"
    elif implied is not None and windows and min(windows) < implied:
        s_status = "partial_window"
    else:
        s_status = "confirmed"
    rate = round(num / den * 100, 2) if s_status in ("confirmed", "partial_window") and den > 0 else None
    # fixed-block bookings (the plan read "at most one complete block at its signed price" from the
    # question): project outcomes = floor(price x historical outcomes / historical spend)
    block_price = projected = None
    if ((overrides or {}).get("booking_mode") or (plan or {}).get("booking_mode")) == "fixed_blocks":
        lim = ds.active_limit(scope_id, ad_id, as_of)
        block_price = (lim or {}).get("max_spend_usd")
        if block_price and p_status == "confirmed" and spend > 0 and reported:
            projected = math.floor(block_price * n / spend + 1e-9)
            pv = None
            if objective == "net_value" and unit_value is not None:
                pv = round(projected * (float(unit_value) - float(incentive)) - block_price, 2)
            elif objective == "max_confirmed_outcomes":
                pv = projected
            elif objective == "cost_per_outcome" and projected > 0:
                pv = round(block_price / projected, 2)
            if pv is not None:
                p_value, p_status = pv, "projected"
    op, limit = req.get("secondary_operator"), req.get("secondary_limit_pct")
    meets = None
    if rate is not None and limit is not None:
        meets = rate <= limit if op == "<=" else rate >= limit if op == ">=" else None
    return {"delivery_ids": ids, "spend": spend, "outcomes": n if reported else None, "p_status": p_status,
            "p_value": p_value, "s_status": s_status, "s_value": rate, "meets": meets,
            "operator": op, "limit": limit, "unit_value": unit_value, "incentive": incentive,
            "block_price": block_price, "projected": projected}


def _close(a, b, tol=0.011) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return False
    return abs(a - b) <= max(tol, abs(b) * 0.001)


# --------------------------------------------------------------------------- check helpers

def _r(check: str, group: str, status: str, reason: str = "") -> dict:
    return {"check": check, "group": group, "status": status, "reason": reason}


def _worst(found: list[tuple[str, str]], check: str, group: str, ok_reason: str) -> dict:
    """Collapse (status, message) problems into one result for the check."""
    if not found:
        return _r(check, group, PASS, ok_reason)
    status = FAIL if any(s == FAIL for s, _ in found) else WARN
    msgs = [m for s, m in found if s == status] + [m for s, m in found if s != status]
    more = f" (+{len(msgs) - 3} more)" if len(msgs) > 3 else ""
    return _r(check, group, status, "; ".join(msgs[:3]) + more)


def _parse(row: dict, col: str):
    try:
        v = json.loads(row.get(col) or "[]")
    except (TypeError, json.JSONDecodeError) as exc:
        return None, f"{col} is not valid JSON ({exc})"
    if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
        return None, f"{col} is not a list of objects"
    return v, None


def _money(x) -> str:
    return f"${float(x):,.2f}".replace(".00", "")


# --------------------------------------------------------------------------- SCHEMA

def check_schema(row: dict, req: dict) -> tuple[dict, dict]:
    parsed, found = {}, []
    for col in ("allocations_json", "decision_metrics_json", "creative_recommendations_json",
                "comparisons_json", "evidence_refs_json"):
        v, err = _parse(row, col)
        parsed[col] = v or []
        if err:
            found.append((FAIL, err))
    try:
        float(row.get("unallocated_budget_usd"))
    except (TypeError, ValueError):
        found.append((FAIL, "unallocated_budget_usd is not a number"))
    if not str(row.get("rationale") or "").strip():
        found.append((FAIL, "rationale is empty"))

    def is_str_list(v):
        return isinstance(v, list) and all(isinstance(x, str) for x in v)

    for a in parsed["allocations_json"]:
        if not isinstance(a.get("ad_variant_id"), str) or not isinstance(a.get("scope"), dict) \
                or not isinstance((a.get("scope") or {}).get("scope_id"), str) \
                or not isinstance(a.get("allocation_usd"), (int, float)) or isinstance(a.get("allocation_usd"), bool):
            found.append((FAIL, f"allocation item malformed: {json.dumps(a)[:80]}"))
    for m in parsed["decision_metrics_json"]:
        p, s = m.get("primary"), m.get("secondary")
        if not isinstance(m.get("ad_variant_id"), str) or not isinstance((m.get("scope") or {}).get("scope_id"), str):
            found.append((FAIL, "decision_metrics item lacks ad_variant_id or scope.scope_id"))
        if not isinstance(p, dict) or not {"name", "value", "unit", "status"} <= set(p):
            found.append((FAIL, f"primary block incomplete for {m.get('ad_variant_id')}"))
        elif p["status"] not in STATUSES:
            found.append((FAIL, f"primary status '{p['status']}' not in the contract"))
        elif p["name"] != req.get("objective"):
            found.append((WARN, f"primary name {p['name']} differs from objective {req.get('objective')}"))
        if not isinstance(s, dict) or not {"name", "value", "unit", "status", "operator", "limit", "meets_limit"} <= set(s):
            found.append((FAIL, f"secondary block incomplete for {m.get('ad_variant_id')}"))
        elif s["status"] not in STATUSES:
            found.append((FAIL, f"secondary status '{s['status']}' not in the contract"))
        elif s["meets_limit"] not in (True, False, None):
            found.append((FAIL, "meets_limit must be true, false or null"))
    for c in parsed["creative_recommendations_json"]:
        if not ("ad_variant_id" in c and (c["ad_variant_id"] is None or isinstance(c["ad_variant_id"], str))):
            found.append((FAIL, "creative item needs ad_variant_id (string or null)"))
        if not str(c.get("element") or "").strip() or not str(c.get("proposed_change") or "").strip():
            found.append((FAIL, "creative item needs element and proposed_change"))
    for c in parsed["comparisons_json"]:
        if c.get("status") not in ("analyzed", "proposed"):
            found.append((FAIL, f"comparison status '{c.get('status')}' is not analyzed/proposed"))
            continue
        for k in ("arms", "varied", "held_fixed"):
            if not is_str_list(c.get(k)):
                found.append((FAIL, f"comparison {c.get('comparison_id')}: {k} is not a list of strings"))
        if c["status"] == "analyzed" and not str(c.get("finding") or "").strip():
            found.append((FAIL, f"analyzed comparison {c.get('comparison_id')} has no finding"))
        if c["status"] == "proposed" and c.get("comparison_id") is not None:
            found.append((FAIL, "proposed comparison must have a null comparison_id"))
    for e in parsed["evidence_refs_json"]:
        if not isinstance(e.get("source_id"), str) or not isinstance(e.get("detail"), str):
            found.append((FAIL, "evidence item needs string source_id and detail"))
    return _worst(found, "schema", "DECISION", "all five JSON fields match dataset/output_json.md"), parsed


# --------------------------------------------------------------------------- EVIDENCE

def check_retrieval(ds: Dataset, req: dict, trace: dict | None) -> list[dict]:
    if not trace:
        return [_r("retrieval", "EVIDENCE", FAIL, "no trace for this case")]
    calls = trace.get("tools") or []
    cid, as_of = req["case_id"], req["as_of"]
    scope_ids = set(ds.case_scopes(cid))
    del_ids = {d["delivery_id"] for d in ds.case_deliveries(cid, as_of)}
    found = []

    def has(tool, pred):
        return any(c.get("tool") == tool and pred(c.get("args") or {}) for c in calls)

    if not has("get_brief", lambda a: a.get("campaign_id") == req["campaign_id"]):
        found.append((FAIL, f"brief for {req['campaign_id']} not retrieved"))
    if not has("get_scopes", lambda a: a.get("case_id") == cid):
        found.append((FAIL, "scopes not retrieved"))
    if scope_ids and not has("get_deliveries", lambda a: scope_ids <= set(a.get("scope_ids") or []) and a.get("as_of") == as_of):
        found.append((FAIL, "deliveries not retrieved for all case scopes at as_of"))
    for tool in ("get_outcomes", "get_secondary"):
        if del_ids and not has(tool, lambda a: del_ids <= set(a.get("delivery_ids") or []) and a.get("as_of") == as_of):
            found.append((FAIL, f"{tool} not called for every delivery at as_of"))
    bad_cutoff = sorted({c["tool"] for c in calls if (c.get("args") or {}).get("as_of") not in (None, as_of)})
    other = sorted({(c.get("args") or {}).get("case_id") for c in calls
                    if (c.get("args") or {}).get("case_id") not in (None, cid)})
    if bad_cutoff:
        found.append((WARN, f"tool calls with an as_of other than {as_of}: {', '.join(bad_cutoff)}"))
    if other:
        found.append((WARN, f"trace also lists tool calls for {len(other)} other case(s) ({', '.join(other[:3])}): "
                            "shared trace buffer"))
    brief_file = ds.brief_for(req["campaign_id"])
    if brief_file is None:
        found.append((WARN, f"no campaign brief names {req['campaign_id']}"))
    return [_worst(found, "retrieval", "EVIDENCE",
                   f"brief ({brief_file}), {len(scope_ids)} scopes, {len(del_ids)} deliveries and their reports "
                   f"retrieved at {as_of}")]


def _source_record(ds: Dataset, sid: str) -> tuple[str, dict | None]:
    if sid in ds.ads:
        return "ad", ds.ads[sid]
    if sid in ds.scopes:
        return "scope", ds.scopes[sid]
    if sid in ds.deliveries:
        return "delivery", ds.deliveries[sid]
    if sid in ds.outcome_by_id:
        return "outcome", ds.outcome_by_id[sid]
    if sid in ds.secondary_by_id:
        return "secondary", ds.secondary_by_id[sid]
    if sid in ds.limit_by_id:
        return "limit", ds.limit_by_id[sid]
    if sid in ds.comparisons:
        return "comparison", {"rows": ds.comparisons[sid]}
    if sid in ds.segments:
        return "segment", ds.segments[sid]
    if sid in ds.requests:
        return "case", ds.requests[sid]
    name = sid.split("/")[-1]
    if name in ds.briefs:
        return "brief", {"file": name}
    return "unknown", None


def check_evidence_ids(ds: Dataset, req: dict, parsed: dict) -> list[dict]:
    cid, as_of = req["case_id"], req["as_of"]
    scopes = ds.case_scopes(cid)
    exists, cutoff, scope_owner, brief = [], [], [], []
    cited = [(e.get("source_id"), e.get("detail") or "") for e in parsed["evidence_refs_json"]]
    cited += [(c.get("source_id"), c.get("reason") or "") for c in parsed["creative_recommendations_json"]
              if c.get("source_id")]
    pending_ids = set()
    for sid, detail in cited:
        if not isinstance(sid, str):
            continue
        kind, rec = _source_record(ds, sid)
        if kind == "unknown":
            exists.append((FAIL, f"{sid} does not exist in the dataset"))
            continue
        # ---- cutoff
        date = None
        if kind == "delivery":
            date = rec["delivery_date"]
        elif kind in ("outcome", "secondary", "segment", "limit"):
            date = rec["reported_on"]
        elif kind == "comparison":
            date = min(r["reported_on"] for r in rec["rows"])
        if date and date > as_of and "pending" not in detail.lower():
            cutoff.append((FAIL, f"{sid} is dated {date}, after the {as_of} cutoff"))
        if kind in ("outcome", "secondary") and rec.get("settles_on") and "pending" in detail.lower():
            pending_ids.add(sid)
        # ---- belongs to this case
        if kind == "scope" and rec["case_id"] != cid:
            scope_owner.append((FAIL, f"{sid} is a scope of {rec['case_id']}, not {cid}"))
        elif kind == "delivery" and rec["scope_id"] not in scopes and not ds.peer_ad(rec["ad_id"]):
            scope_owner.append((FAIL, f"{sid} is not a delivery in this case's scopes"))
        elif kind in ("outcome", "secondary", "segment"):
            d = ds.deliveries.get(rec["delivery_id"]) or {}
            if d.get("scope_id") not in scopes and not ds.peer_ad(d.get("ad_id")):
                scope_owner.append((FAIL, f"{sid} reports on {rec['delivery_id']}, outside this case"))
        elif kind == "limit" and rec["scope_id"] not in scopes:
            scope_owner.append((FAIL, f"{sid} is a limit for another case's scope"))
        elif kind == "ad" and rec["campaign_id"] != req["campaign_id"] and rec["ad_source"] != "peer":
            scope_owner.append((FAIL, f"{sid} belongs to campaign {rec['campaign_id']}"))
        elif kind == "case" and sid != cid:
            scope_owner.append((FAIL, f"cites another case {sid}"))
        elif kind == "comparison" and not any(ds.deliveries.get(r["delivery_id"], {}).get("scope_id") in scopes
                                              for r in rec["rows"]):
            scope_owner.append((WARN, f"{sid} has no delivery in this case's scopes"))
        elif kind == "brief":
            text = ds.briefs.get(rec["file"], "")
            if not re.search(rf"\b{re.escape(req['campaign_id'])}\b", text):
                brief.append((FAIL, f"cited brief {rec['file']} does not name {req['campaign_id']}"))
    n = len([c for c in cited if c[0]])
    out = [
        _worst(exists, "source_ids_exist", "EVIDENCE", f"all {n} cited source_ids exist"),
        _worst(cutoff, "evidence_cutoff", "EVIDENCE",
               f"no cited record is dated after {as_of}" + (f" ({len(pending_ids)} pending reports marked)" if pending_ids else "")),
        _worst(scope_owner, "evidence_belongs_to_case", "EVIDENCE", "every cited record belongs to this case or a peer benchmark"),
    ]
    out.append(_worst(brief, "brief_matches_campaign", "EVIDENCE",
                      f"brief {ds.brief_for(req['campaign_id'])} names {req['campaign_id']}"))
    if not ds.brief_for(req["campaign_id"]):
        out[-1] = _r("brief_matches_campaign", "EVIDENCE", WARN, f"no brief names {req['campaign_id']}")
    return out


# --------------------------------------------------------------------------- REASONING

def check_decision_metrics(ds: Dataset, req: dict, parsed: dict, plan: dict, overrides: dict) -> dict:
    found = []
    seen = set()
    for m in parsed["decision_metrics_json"]:
        ad, sc = m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")
        key = f"{ad}@{sc}"
        if (ad, sc) in seen:
            found.append((WARN, f"{key} listed twice"))
        seen.add((ad, sc))
        ref = option_metrics(ds, req, ad, sc, plan, overrides)
        if ref is None:
            found.append((FAIL, f"{key} has no delivery by {req['as_of']}"))
            continue
        p, s = m.get("primary") or {}, m.get("secondary") or {}
        if "spend_usd" in m and not _close(m["spend_usd"], ref["spend"]):
            found.append((FAIL, f"{key} spend {m['spend_usd']} vs {ref['spend']}"))
        if "qualifying_outcomes" in m and m["qualifying_outcomes"] != ref["outcomes"] \
                and not (ref["outcomes"] is not None and _close(m["qualifying_outcomes"], ref["outcomes"])):
            found.append((FAIL, f"{key} outcomes {m['qualifying_outcomes']} vs {ref['outcomes']}"))
        if p.get("status") != ref["p_status"]:
            found.append((FAIL, f"{key} primary status {p.get('status')} vs {ref['p_status']}"))
        elif not _close(p.get("value"), ref["p_value"]):
            found.append((FAIL, f"{key} {p.get('name')} {p.get('value')} vs recomputed {ref['p_value']}"))
        unit = PRIMARY_UNITS.get(req["objective"])
        if p.get("unit") != unit:
            found.append((WARN, f"{key} primary unit {p.get('unit')} (expected {unit})"))
        if s.get("name") != req.get("secondary_metric"):
            found.append((FAIL, f"{key} secondary is {s.get('name')}, request limits {req.get('secondary_metric')}"))
        if s.get("status") != ref["s_status"]:
            found.append((FAIL, f"{key} secondary status {s.get('status')} vs {ref['s_status']}"))
        elif not _close(s.get("value"), ref["s_value"]):
            found.append((FAIL, f"{key} secondary {s.get('value')} vs recomputed {ref['s_value']}"))
        if s.get("operator") != ref["operator"] or not _close(s.get("limit"), ref["limit"]):
            found.append((FAIL, f"{key} limit {s.get('operator')} {s.get('limit')} vs request {ref['operator']} {ref['limit']}"))
        if s.get("meets_limit") != ref["meets"]:
            found.append((FAIL, f"{key} meets_limit {s.get('meets_limit')} vs {ref['meets']}"))
        if s.get("unit") != "percent":
            found.append((WARN, f"{key} secondary unit {s.get('unit')} (expected percent)"))
    n = len(parsed["decision_metrics_json"])
    if n == 0:
        found.append((WARN, "no decision_metrics entries"))
    return _worst(found, "decision_metrics_recomputed", "REASONING",
                  f"{n} entries recomputed from raw reports: values, statuses and meets_limit agree")


def check_analyzed(ds: Dataset, req: dict, parsed: dict) -> dict:
    cid, as_of = req["case_id"], req["as_of"]
    scopes = ds.case_scopes(cid)
    found = []
    reported = set()
    for c in parsed["comparisons_json"]:
        if c.get("status") != "analyzed":
            continue
        comp = c.get("comparison_id")
        rows = ds.comparisons.get(comp)
        if not rows:
            found.append((FAIL, f"analyzed comparison {comp} does not exist"))
            continue
        reported.add(comp)
        if min(r["reported_on"] for r in rows) > as_of:
            found.append((FAIL, f"{comp} was reported after {as_of}"))
        arms = {r["arm_id"] for r in rows}
        bad = [a for a in c.get("arms") or [] if a not in arms]
        if bad:
            found.append((FAIL, f"{comp} arms {bad} are not its recorded arms {sorted(arms)}"))
    # completed comparisons touching this case's deliveries that the answer did not report
    del_ids = {d["delivery_id"] for d in ds.case_deliveries(cid, as_of)}
    relevant = {r["comparison_id"] for r in ds.ab if r["delivery_id"] in del_ids and r["reported_on"] <= as_of}
    missing = sorted(relevant - reported)
    if missing:
        found.append((WARN, f"completed comparison(s) not reported: {', '.join(missing)}"))
    return _worst(found, "analyzed_comparisons", "REASONING",
                  f"{len(reported)} analyzed comparison(s) use real IDs and arms reported by {as_of}"
                  if reported or relevant else "no completed comparison applies")


PRICE_HINT = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?[^.;]{0,40}\b(arm|test|fee|per[- ]arm|minimum)\b|"
                        r"\b(arm|test|fee)s?\b[^.;]{0,40}\$\s?\d", re.I)


FITS_YES = re.compile(r"\b(supports?|supported|fits?|covers?|covered|affordable|enough|sufficient|"
                      r"can (?:fund|afford|cover))\b", re.I)
FITS_NO = re.compile(r"\b(not|n't|insufficient|short(?:fall)?|cannot|can't|unable|too little|falls? short|lacks?)\b",
                     re.I)


def check_test_budget_claims(row: dict, parsed: dict) -> dict:
    """Sentences in the rationale or comparison findings that say the proposed test does / does not fit the
    budget must agree with fits_budget, recomputed here as estimated_cost_usd <= available_for_test_usd."""
    priced = [c for c in parsed.get("comparisons_json") or [] if c.get("status") == "proposed"
              and isinstance(c.get("estimated_cost_usd"), (int, float))
              and isinstance(c.get("available_for_test_usd"), (int, float))]
    if not priced:
        return _worst([], "test_budget_claims", "REASONING", "no priced test to describe")
    c = priced[0]
    fits = c["estimated_cost_usd"] <= c["available_for_test_usd"] + 1e-9
    texts = [row.get("rationale") or ""] + [x.get("finding") or "" for x in parsed.get("comparisons_json") or []]
    found = []
    for text in texts:
        for sent in re.split(r"(?<=[.;!?])\s+", text):
            if not re.search(r"\b(test|comparison|slot|experiment|arms?)\b", sent, re.I) or not FITS_YES.search(sent):
                continue
            if re.search(r"\bexceed|\bmore than\b|\bless than\b", sent, re.I):  # direction ambiguous
                continue
            says_fits = not FITS_NO.search(sent)
            if says_fits != fits:
                found.append((FAIL, f"says the test {'fits' if says_fits else 'does not fit'} the budget, but it costs "
                                    f"{_money(c['estimated_cost_usd'])} and {_money(c['available_for_test_usd'])} "
                                    f"is available: \"{sent.strip()[:120]}\""))
    return _worst(found, "test_budget_claims", "REASONING",
                  "statements about the test budget agree with cost vs available")


def check_proposed(req: dict, parsed: dict, plan: dict, unallocated: float) -> list[dict]:
    proposed = [c for c in parsed["comparisons_json"] if c.get("status") == "proposed"]
    shape = []
    for c in proposed:
        for k in ("arms", "varied", "held_fixed"):
            v = c.get(k)
            if not isinstance(v, list) or not [x for x in v if str(x).strip()]:
                shape.append((FAIL, f"proposed test lacks {k}"))
        if len(c.get("arms") or []) < 2:
            shape.append((FAIL, "proposed test has fewer than two arms"))
        if not str(c.get("decision_rule") or "").strip():
            shape.append((FAIL, "proposed test has no decision_rule"))
        elif req.get("secondary_metric") and "%" not in c["decision_rule"] and not any(
                w in c["decision_rule"].lower() for w in str(req["secondary_metric"]).lower().split("_")
                if len(w) > 3 and w not in NUMBER_WORDS and w != "rate"):
            shape.append((WARN, "decision_rule does not mention the secondary limit"))
    out = [_worst(shape, "proposed_tests", "REASONING",
                  f"{len(proposed)} proposed test(s) have arms, varied, held_fixed and a decision rule"
                  if proposed else "no test proposed")]

    # ---- prices
    tp = (plan or {}).get("test_prices") or None
    question_prices = bool(PRICE_HINT.search(req.get("question") or ""))
    found = []
    if (tp or question_prices) and not proposed:
        found.append((WARN, "the question prices a test but no test is proposed"))
    for c in proposed:
        if not (tp or question_prices):
            if "estimated_cost_usd" in c and "fits_budget" not in c:
                found.append((WARN, "estimated_cost_usd without fits_budget"))
            continue
        missing = [k for k in ("estimated_cost_usd", "available_for_test_usd", "fits_budget") if k not in c]
        if missing:
            found.append((FAIL, f"priced test lacks {', '.join(missing)}"))
            continue
        est, avail, fits = c["estimated_cost_usd"], c["available_for_test_usd"], c["fits_budget"]
        if not isinstance(est, (int, float)) or not isinstance(avail, (int, float)) or not isinstance(fits, bool):
            found.append((FAIL, "test cost fields have the wrong types"))
            continue
        if fits != (est <= avail + 1e-9):
            found.append((FAIL, f"fits_budget {fits} but cost {_money(est)} vs available {_money(avail)}"))
        if not _close(avail, unallocated):
            found.append((WARN, f"available_for_test_usd {_money(avail)} is not the unallocated {_money(unallocated)}"))
        if tp:
            n_arms = tp.get("n_arms") or 2
            base = tp.get("total_usd") if tp.get("total_usd") is not None else \
                (tp.get("per_arm_usd") * n_arms if tp.get("per_arm_usd") is not None else None)
            if base is not None:
                expect = base + ((plan or {}).get("one_time_fees_usd") or 0)
                if not _close(est, expect):
                    found.append((WARN, f"estimated_cost_usd {_money(est)} vs prices in the question {_money(expect)}"))
        deadline = (plan or {}).get("result_needed_by")
        if "fits_deadline" in c and not deadline:
            found.append((WARN, "fits_deadline given but the request names no result deadline"))
        if deadline and "fits_deadline" not in c:
            found.append((WARN, f"result needed by {deadline} but fits_deadline is missing"))
    out.append(_worst(found, "test_pricing", "REASONING",
                      "test cost, available budget and fits_budget add up" if (tp or question_prices)
                      else "the question prices no test"))
    return out


def known_amounts(ds: Dataset, req: dict, parsed: dict, unallocated: float, plan: dict, overrides: dict) -> set[float]:
    """Dollar figures the raw data, the request and the answer's own booking can justify."""
    cid, as_of = req["case_id"], req["as_of"]
    vals = [req.get("budget_usd"), unallocated, req.get("outcome_value_usd"), req.get("incentive_cost_usd")]
    allocs = [a.get("allocation_usd") for a in parsed["allocations_json"]]
    vals += allocs + [sum(x for x in allocs if isinstance(x, (int, float)))]
    core = [v for v in [req.get("budget_usd"), unallocated, *allocs] if isinstance(v, (int, float))]
    scopes = ds.case_scopes(cid)
    for s in scopes.values():
        vals.append(s.get("max_spend_usd"))
    for l in ds.limits:
        if l["scope_id"] in scopes and l["reported_on"] <= as_of:
            vals.append(l["max_spend_usd"])
            core.append(l["max_spend_usd"])
    pairs = {(d["ad_id"], d["scope_id"]) for d in ds.case_deliveries(cid, as_of)}
    for d in ds.case_deliveries(cid, as_of):
        vals.append(d["spend_usd"])
    for ad, sc in pairs:
        m = option_metrics(ds, req, ad, sc, plan, overrides)
        if m:
            vals += [m["spend"], m["p_value"], m["unit_value"], m["incentive"]]
            if m["outcomes"]:
                vals.append(m["spend"] / m["outcomes"])
            if m["p_value"] is not None and m["spend"]:
                vals.append(m["p_value"] / m["spend"])  # net value (or outcomes) per dollar of spend
            if m["unit_value"] is not None and m["outcomes"] is not None:
                vals.append(m["outcomes"] * (float(m["unit_value"]) - float(m["incentive"] or 0)))
    # comparison arms pooled from raw rows
    del_ids = {d["delivery_id"] for d in ds.case_deliveries(cid, as_of)}
    for comp, rows in ds.comparisons.items():
        if not any(r["delivery_id"] in del_ids for r in rows):
            continue
        for arm in {r["arm_id"] for r in rows}:
            ds_ = [ds.deliveries[r["delivery_id"]] for r in rows if r["arm_id"] == arm and r["delivery_id"] in ds.deliveries]
            spend = sum(d["spend_usd"] for d in ds_)
            n = 0
            for d in ds_:
                snap = ds.latest([o for o in ds.outcomes if o["delivery_id"] == d["delivery_id"]
                                  and o["event"] == req["success_event"]], as_of)
                n += (snap or {}).get("count") or 0
            vals += [spend] + ([spend / n] if n else [])
    q = [float(x.replace(",", "")) for x in MONEY.findall(req.get("question") or "")]
    vals += q
    core += q
    for k in ("unit_values",):
        vals += list(((overrides or {}).get(k) or (plan or {}).get(k) or {}).values())
    tp = (plan or {}).get("test_prices") or {}
    for v in (tp.get("per_arm_usd"), tp.get("total_usd"), (plan or {}).get("one_time_fees_usd")):
        if isinstance(v, (int, float)):
            vals.append(v)
            core.append(v)
    for c in parsed["comparisons_json"]:
        for k in ("estimated_cost_usd", "available_for_test_usd"):
            if isinstance(c.get(k), (int, float)):
                core.append(c[k])
    per_scope_booked = {}
    for a in parsed["allocations_json"]:
        if isinstance(a.get("allocation_usd"), (int, float)):
            sid = (a.get("scope") or {}).get("scope_id")
            per_scope_booked[sid] = per_scope_booked.get(sid, 0) + a["allocation_usd"]
    for sid, sc in scopes.items():
        if sc.get("max_spend_usd") is not None:
            core.append(sc["max_spend_usd"])
            vals.append(sc["max_spend_usd"] - per_scope_booked.get(sid, 0))
    for ad, sc in pairs:
        m = option_metrics(ds, req, ad, sc, plan, overrides)
        if m and m["projected"] is not None and m["unit_value"] is not None:
            net = m["projected"] * (float(m["unit_value"]) - float(m["incentive"] or 0))
            vals += [m["block_price"], net]
            if m["block_price"]:  # projected net value per dollar of the block (net value objective)
                vals += [(net - m["block_price"]) / m["block_price"], net / m["block_price"]]
    core = [float(v) for v in core if isinstance(v, (int, float))]
    vals += core
    for i, a in enumerate(core):  # simple arithmetic people write in prose: sums, gaps, splits
        vals += [a / 2, a / 3, a * 2, a * 3]
        for b in core[i + 1:]:
            vals += [a + b, abs(a - b)]
    return {round(float(v), 2) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)}


def check_amounts(ds: Dataset, req: dict, parsed: dict, row: dict, unallocated: float, plan: dict,
                  overrides: dict) -> dict:
    known = known_amounts(ds, req, parsed, unallocated, plan, overrides)
    texts = [row.get("rationale") or ""]
    texts += [str(c.get("finding") or "") + " " + str(c.get("decision_rule") or "") for c in parsed["comparisons_json"]]
    figures = [float(x.replace(",", "")) for t in texts for x in MONEY.findall(t)]
    bad = []
    for f in figures:
        if any(abs(f - k) < 0.006 for k in known):
            continue
        if f.is_integer() and any(abs(f - k) < 0.5 for k in known):  # rounded to whole dollars in prose
            continue
        if not f.is_integer() and any(abs(f - k) < 0.05 for k in known):  # rounded to dimes
            continue
        bad.append(f)
    if bad:
        return _r("dollar_figures", "REASONING", WARN,
                  f"{len(bad)} of {len(figures)} figure(s) match no recomputed fact: "
                  + ", ".join(_money(b) for b in sorted(set(bad))[:5]))
    return _r("dollar_figures", "REASONING", PASS, f"all {len(figures)} dollar figure(s) in prose match recomputed facts")


# --------------------------------------------------------------------------- DECISION

FIXED_HINT = re.compile(r"at most one complete block|no partial blocks|full-budget alternatives|use at most one", re.I)


def check_allocations(ds: Dataset, req: dict, parsed: dict, row: dict, plan: dict, overrides: dict) -> list[dict]:
    cid, as_of = req["case_id"], req["as_of"]
    scopes = ds.case_scopes(cid)
    allocs = parsed["allocations_json"]
    elig, caps, whole, fund, minimum = [], [], [], [], []
    per_scope: dict[str, float] = {}
    seen = set()
    metrics_listed = {(m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id"))
                      for m in parsed["decision_metrics_json"]}
    min_out = (overrides or {}).get("min_outcomes") or (plan or {}).get("min_outcomes") or 1
    for a in allocs:
        ad, sc, amt = a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id"), a.get("allocation_usd")
        key = f"{ad}@{sc}"
        if not isinstance(amt, (int, float)):
            continue
        if (ad, sc) in seen:
            elig.append((FAIL, f"{key} funded twice"))
        seen.add((ad, sc))
        scope = scopes.get(sc)
        if scope is None:
            elig.append((FAIL, f"{sc} is not a scope of {cid}"))
        elif scope.get("eligible") != 1:
            elig.append((FAIL, f"{sc} is not eligible"))
        ad_row = ds.ads.get(ad)
        if ad_row is None or ad_row["campaign_id"] != req["campaign_id"] or ad_row["ad_source"] != "campaign":
            elig.append((FAIL, f"{ad} is not an ad of campaign {req['campaign_id']}"))
        if amt <= 0:
            whole.append((FAIL, f"{key} allocation {amt} is not positive"))
        if not float(amt).is_integer():
            whole.append((FAIL, f"{key} allocation {amt} is not whole dollars"))
        per_scope[sc] = per_scope.get(sc, 0) + amt
        limit = ds.active_limit(sc, ad, as_of)
        if limit is not None:
            if limit["max_spend_usd"] is not None and amt > limit["max_spend_usd"] + 1e-9:
                caps.append((FAIL, f"{key} {_money(amt)} exceeds ad limit {limit['limit_id']} ({_money(limit['max_spend_usd'])})"))
            if limit["remaining_capacity"] == 0:
                caps.append((FAIL, f"{key} funded but {limit['limit_id']} leaves no capacity"))
        m = option_metrics(ds, req, ad, sc, plan, overrides)
        if m is None:
            fund.append((FAIL, f"{key} has no delivery by the cutoff"))
            continue
        if m["p_status"] not in ("confirmed", "projected") or m["p_value"] is None:
            fund.append((FAIL, f"{key} funded without a confirmed {req['objective']} (status {m['p_status']})"))
        if m["p_status"] == "projected":
            if amt != m["block_price"]:
                fund.append((FAIL, f"{key} books {_money(amt)}, not the complete block price {_money(m['block_price'])}"))
            if req["objective"] == "net_value" and m["p_value"] <= 0:
                fund.append((FAIL, f"{key} booked with a projected net value of {_money(m['p_value'])}"))
        if m["meets"] is not True:
            fund.append((FAIL, f"{key} funded but secondary meets_limit is {m['meets']} ({m['s_status']}, {m['s_value']})"))
        if (ad, sc) not in metrics_listed:
            fund.append((WARN, f"{key} funded but missing from decision_metrics"))
        if (m["outcomes"] or 0) < min_out:
            minimum.append((FAIL, f"{key} has {m['outcomes'] or 0} confirmed outcomes, below the minimum {min_out}"))
    fixed = ((overrides or {}).get("booking_mode") or (plan or {}).get("booking_mode")) == "fixed_blocks" \
        or bool(FIXED_HINT.search(req.get("question") or ""))
    if fixed:
        for a in allocs:
            ad, sc, amt = a.get("ad_variant_id"), (a.get("scope") or {}).get("scope_id"), a.get("allocation_usd")
            lim = ds.active_limit(sc, ad, as_of)
            price = (lim or {}).get("max_spend_usd")
            if price is None:
                caps.append((FAIL, f"{ad}@{sc}: no signed block price, but the request books complete blocks only"))
            elif amt != price:
                caps.append((FAIL, f"{ad}@{sc} books {_money(amt)}, not its complete block price {_money(price)} ({lim['limit_id']})"))
    if fixed and len(allocs) > 1:
        caps.append((FAIL, f"{len(allocs)} blocks booked; the request allows at most one complete block"))
    for sc, total in per_scope.items():
        cap = (scopes.get(sc) or {}).get("max_spend_usd")
        if cap is not None and total > cap + 1e-9:
            caps.append((FAIL, f"{sc} total {_money(total)} exceeds its scope cap {_money(cap)}"))

    budget = req.get("budget_usd") or 0
    try:
        unalloc = float(row.get("unallocated_budget_usd"))
    except (TypeError, ValueError):
        unalloc = math.nan
    total = sum(a.get("allocation_usd") or 0 for a in allocs if isinstance(a.get("allocation_usd"), (int, float)))
    balance = []
    if math.isnan(unalloc) or abs(total + unalloc - budget) > 0.005:
        balance.append((FAIL, f"allocations {_money(total)} + unallocated {row.get('unallocated_budget_usd')} != budget {_money(budget)}"))
    elif unalloc < 0:
        balance.append((FAIL, "unallocated budget is negative"))

    return [
        _worst(elig, "eligible_scope_and_ad", "DECISION", f"{len(allocs)} allocation(s), all in eligible scopes of {cid} with campaign ads"),
        _worst(caps, "caps_and_limits", "DECISION", "scope caps, shared scope totals and active ad limits respected"),
        _worst(whole, "whole_dollars", "DECISION", "allocations are positive whole dollars"),
        _worst(balance, "budget_balance", "DECISION", f"{_money(total)} allocated + {_money(unalloc if not math.isnan(unalloc) else 0)} unallocated = {_money(budget)} budget"),
        _worst(fund, "funded_options_qualify", "DECISION", "every funded option has a confirmed primary and meets the secondary limit"),
        _worst(minimum, "min_outcomes", "DECISION", f"every funded option has at least {min_out} confirmed outcome(s)"),
    ]


# --------------------------------------------------------------------------- entry

def check_case(ds: Dataset, row: dict | None, trace: dict | None) -> list[dict]:
    """All checks for one case. row is the output.csv row (dict of strings); trace is the saved trace."""
    case_id = (row or {}).get("case_id") or (trace or {}).get("case_id")
    req = ds.requests.get(case_id)
    if req is None:
        return [_r("case_known", "DECISION", FAIL, f"{case_id} is not in the requests file")]
    if row is None:
        return [_r("row_present", "DECISION", FAIL, "no output row for this case")]
    plan = (trace or {}).get("plan") or {}
    overrides = (trace or {}).get("overrides") or {}
    schema, parsed = check_schema(row, req)
    try:
        unallocated = float(row.get("unallocated_budget_usd"))
    except (TypeError, ValueError):
        unallocated = 0.0
    results = []
    results += check_retrieval(ds, req, trace)
    results += check_evidence_ids(ds, req, parsed)
    results.append(check_decision_metrics(ds, req, parsed, plan, overrides))
    results.append(check_analyzed(ds, req, parsed))
    results += check_proposed(req, parsed, plan, unallocated)
    results.append(check_test_budget_claims(row, parsed))
    results.append(check_amounts(ds, req, parsed, row, unallocated, plan, overrides))
    results += check_allocations(ds, req, parsed, row, plan, overrides)
    results.append(schema)
    return results


def verdict(results: list[dict]) -> str:
    statuses = {r["status"] for r in results}
    return "FAIL" if FAIL in statuses else "WARN" if WARN in statuses else "PASS"

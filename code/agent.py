"""LLM agent for one case: plan (extraction + tool choice) -> code facts -> write -> code guards.

    from agent import run_case
    result = run_case("case_01", "sample_marketing_requests.csv")
    result["row"]    # the 8 output.csv columns
    result["trace"]  # tools, plan, guard decisions, LLM calls, fallback flag, timings

Money and metric numbers are always computed in code. The LLM extracts values from the
question, chooses extra tools and writes the recommendations, comparisons and rationale.
"""

from __future__ import annotations

import csv
import json
import math
import re
import time
from datetime import date, timedelta
from pathlib import Path

import llm
import tools
import facts as facts_mod
from facts import build_facts

CODE_DIR = Path(__file__).resolve().parent
PROMPTS = CODE_DIR / "prompts"
CREATIVE_CACHE = CODE_DIR / "cache" / "creative"

OUTPUT_COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
                  "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
EXAMPLE_CASES = ["case_01", "case_12", "case_02"]  # first two not equal to the case being run
PRIMARY_UNITS = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}
ASK_VALUES = {"allocation", "creative_edit", "new_creative", "ab_finding", "propose_test",
              "peer_benchmark", "language", "timestamp", "forecast", "explain_pending"}
PLAN_REQUIRED = {"required": ["question_asks", "tools"]}
WRITE_REQUIRED = {"required": ["creative_recommendations", "comparisons", "evidence_refs", "rationale"]}


def _dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"), default=str)


def _num(x):
    """Whole-number floats become ints for output (55.0 -> 55)."""
    if isinstance(x, float) and x.is_integer():
        return int(x)
    return x


def _usd(x) -> str:
    if x is None:
        return "n/a"
    return f"${x:,.0f}" if float(x).is_integer() else f"${x:,.2f}"


# --------------------------------------------------------------------------- prompt inputs

def _request_view(req: dict) -> dict:
    return {k: v for k, v in req.items() if v is not None}


def _brief_summary(brief: dict | None, limit: int = 600) -> str:
    """Brief text without markdown, headings or the campaign-ID line, cut to `limit` characters."""
    if not brief:
        return "(no brief found)"
    lines = []
    for line in brief["text"].splitlines():
        s = line.strip().lstrip("-").strip()
        if not s or s.startswith("#") or "Campaign ID" in s:
            continue
        lines.append(s.replace("**", "").replace("`", ""))
    text = " ".join(lines)
    return text[:limit - 1] + "…" if len(text) > limit else text


def _ads_view(facts: dict) -> list[dict]:
    seg_deliveries = {s["delivery_id"] for s in facts["video_segments"]}
    out = []
    for ad_id, ad in facts["ads"].items():
        if not ad:
            continue
        ad_deliveries = {d for o in facts["options"] if o["ad_id"] == ad_id for d in o["delivery_ids"]}
        out.append({
            "ad_id": ad_id,
            "cta": ad["cta"],
            "copy": (ad["copy"] or "")[:300],
            "media": [m["path"].rsplit("/", 1)[-1] for m in ad["media_paths"]],
            "has_media": any(m["exists"] for m in ad["media_paths"]),
            "has_segments": bool(ad_deliveries & seg_deliveries),
        })
    return out


def _options_view(facts: dict) -> list[dict]:
    rows = []
    for o in facts["options"]:
        p, s, sc = o["primary"], o["secondary"], o["scope"]
        rows.append({
            "ad": o["ad_id"], "scope": o["scope_id"],
            "where": " / ".join(str(x) for x in (sc.get("region"), sc.get("country"), sc.get("channel"),
                                                 sc.get("os"), sc.get("language")) if x),
            "eligible": o["eligible"], "deliveries": o["delivery_ids"], "spend": o["spend_usd"],
            "outcomes": p["outcomes"],
            "primary": {"name": p["name"], "value": p["value"], "status": p["status"],
                        **({"net_value_per_dollar": p["net_value_per_dollar"]} if "net_value_per_dollar" in p else {}),
                        "report_ids": p["report_ids"], **({"settles_on": p["settles_on"]} if p["settles_on"] else {})},
            "secondary": {"value": s["value"], "num": s["numerator"], "den": s["denominator"],
                          "status": s["status"], "meets_limit": s["meets_limit"],
                          "window_days": s["window_days"], "report_ids": s["report_ids"],
                          **({"settles_on": s["settles_on"]} if s["settles_on"] else {})},
            "pair_cap": o["pair_cap_usd"], "scope_cap": o["scope_cap_usd"],
            "ad_limit": o["active_limit"]["limit_id"] if o["active_limit"] else None,
            "fundable": o["fundable"],
            **({"excluded_because": o["exclusion_reasons"]} if o["exclusion_reasons"] else {}),
            **({"block": {"signed_price_usd": o["block"]["price"], "limit_id": o["block"]["limit_id"],
                          "historical_spend_usd": p["historical"]["spend_usd"],
                          "historical_outcomes": p["historical"]["outcomes"],
                          "projected_outcomes": o["block"]["projected_outcomes"],
                          "rule": "projected = floor(price x historical outcomes / historical spend); "
                                  "primary value is computed on the projection"}} if o.get("block") else {}),
        })
    return rows


def _facts_view(facts: dict) -> str:
    req = facts["request"]
    view = {
        "objective": req.get("objective"), "success_event": req.get("success_event"),
        "secondary": f"{req.get('secondary_metric')} {req.get('secondary_operator')} {req.get('secondary_limit_pct')}%",
        "budget_usd": req.get("budget_usd"), "as_of": req.get("as_of"),
        "scopes": [{k: s.get(k) for k in ("scope_id", "region", "country", "channel", "os", "language",
                                          "age_band", "eligible", "max_spend_usd")} for s in facts["scopes"]],
        "ads": _ads_view(facts),
        "options": _options_view(facts),
        "ad_limits": [{k: l.get(k) for k in ("limit_id", "scope_id", "ad_id", "status", "max_spend_usd",
                                             "remaining_capacity", "effective_on", "reason")}
                      for l in facts["ad_limits"]],
        "ab_test_ids": [t["comparison_id"] for t in facts["ab_tests"]],
        "peer_ads": [p["ad_id"] for p in facts["peer_benchmarks"]],
        "notes": facts["notes"],
    }
    return json.dumps(view, ensure_ascii=False, indent=None, default=str)


def _plan_facts_view(facts: dict) -> str:
    """Tight JSON for the plan call: tables as header + rows, short copy, no report IDs or notes."""
    seg_deliveries = {s["delivery_id"] for s in facts["video_segments"]}
    ads = []
    for ad_id, ad in facts["ads"].items():
        if not ad:
            continue
        ds = {d for o in facts["options"] if o["ad_id"] == ad_id for d in o["delivery_ids"]}
        ads.append([ad_id, ad["cta"], (ad["copy"] or "")[:140],
                    int(any(m["exists"] for m in ad["media_paths"])), int(bool(ds & seg_deliveries))])
    opts = []
    for o in facts["options"]:
        p, s = o["primary"], o["secondary"]
        opts.append([o["ad_id"], o["scope_id"], o["eligible"], o["spend_usd"], p["outcomes"], p["value"],
                     p["status"], s["value"], s["status"], s["meets_limit"], o["pair_cap_usd"], int(o["fundable"])])
    view = {
        "scopes": {"cols": ["scope", "region", "channel", "os", "lang", "eligible", "cap"],
                   "rows": [[s["scope_id"], s.get("region"), s.get("channel"), s.get("os"), s.get("language"),
                             s.get("eligible"), s.get("max_spend_usd")] for s in facts["scopes"]]},
        "ads": {"cols": ["ad", "cta", "copy", "has_media", "has_segments"], "rows": ads},
        "options": {"cols": ["ad", "scope", "eligible", "spend", "outcomes", "primary", "p_status",
                             "secondary_pct", "s_status", "meets_limit", "cap", "fundable"], "rows": opts},
        "limits": {"cols": ["limit", "scope", "ad", "status", "max_spend", "effective_on", "terms"],
                   "rows": [[l["limit_id"], l["scope_id"], l["ad_id"], l["status"], l["max_spend_usd"],
                             l["effective_on"], (l.get("reason") or "")[:220]] for l in facts["ad_limits"]]},
        "ab_tests": [t["comparison_id"] for t in facts["ab_tests"]],
        "peer_ads": len(facts["peer_benchmarks"]),
    }
    return json.dumps(view, ensure_ascii=False, separators=(",", ":"), default=str)


def room_after_booking(facts: dict, allocations: list[dict]) -> dict:
    """What is left after a booking, computed in code: per eligible scope its cap, amount booked and
    room left, the ad-limit room of every bookable option there, and where extra budget could go."""
    opts = _option_index(facts)
    booked_scope, booked_pair = {}, {}
    for a in allocations:
        sid = a["scope"]["scope_id"]
        booked_scope[sid] = booked_scope.get(sid, 0) + a["allocation_usd"]
        booked_pair[(a["ad_variant_id"], sid)] = a["allocation_usd"]
    budget = facts["request"].get("budget_usd") or 0
    unalloc = round(budget - sum(booked_pair.values()), 2)
    scopes, next_dollar = [], []
    objective = facts["request"].get("objective")
    fundable = sorted((o for o in facts["options"] if o["fundable"]), key=lambda o: facts_mod._rank_key(o, objective))
    for sc in facts["scopes"]:
        if sc.get("eligible") != 1:
            continue
        sid, cap = sc["scope_id"], sc.get("max_spend_usd")
        booked = round(booked_scope.get(sid, 0), 2)
        room = None if cap is None else round(max(cap - booked, 0), 2)
        bookable = []
        for o in fundable:
            if o["scope_id"] != sid:
                continue
            lim = (o["active_limit"] or {}).get("max_spend_usd")
            pair_booked = booked_pair.get((o["ad_id"], sid), 0)
            pair_room = room if lim is None else (round(max(lim - pair_booked, 0), 2) if room is None
                                                  else round(max(min(lim - pair_booked, room), 0), 2))
            bookable.append({"ad": o["ad_id"], "booked_usd": pair_booked,
                             "ad_limit_usd": lim, "room_usd": pair_room})
            if pair_room is None or pair_room >= 1:
                next_dollar.append(f"{o['ad_id']} in {sid}")
        scopes.append({"scope": sid, "where": sc.get("region") or sc.get("country"),
                       "scope_cap_usd": cap, "booked_usd": booked,
                       "room_usd": room if cap is not None else "no scope cap",
                       "at_cap": cap is not None and room < 1,
                       "bookable_options": bookable})
    return {"unallocated_budget_usd": unalloc, "scopes": scopes,
            "extra_budget_could_go_to": next_dollar[:5] or ["nowhere: every bookable option is at a cap"]}


_ROOM_YES = re.compile(r"\b(room|headroom|spare|capacity to|could (?:absorb|take)|can (?:absorb|take)|more budget|"
                       r"additional budget|extra (?:dollar|budget|spend)|next dollar|another dollar|"
                       r"not (?:yet )?(?:at|hit|reached) (?:its|the) cap)\b", re.I)
_ROOM_NO = re.compile(r"\b(at (?:its|the) (?:\$[\d,.]+ )?(?:scope )?cap|(?:hit|hits|reached|reaches|fills|filled|maxed out) "
                      r"(?:its|the) (?:\$[\d,.]+ )?(?:scope )?cap|fully (?:booked|used|allocated)|is full|maxed)\b", re.I)
_NEGATION = re.compile(r"\b(no|not|cannot|can't|nothing|none)\b", re.I)
_ROOM_AMOUNT = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s+(?:of\s+)?(?:room|headroom|left|remaining|unused)", re.I)


_FITS_YES = re.compile(r"\b(supports?|supported|fits?|covers?|covered|affordable|enough|sufficient|can (?:fund|afford|cover))\b", re.I)
_FITS_NO = re.compile(r"\b(not|n't|insufficient|short(?:fall)?|cannot|can't|unable|too little|falls? short|lacks?)\b", re.I)


def _norm_text(t) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(t or "").lower()).strip()


def noop_creative_problems(creative: list[dict], facts: dict) -> list[str]:
    """A creative edit whose proposed text is the ad's current copy (or the quoted reference) changes nothing."""
    out = []
    for r in creative or []:
        new = _norm_text(r.get("proposed_change"))
        ad = (facts.get("ads") or {}).get(r.get("ad_variant_id")) or {}
        olds = [_norm_text(ad.get("copy")), _norm_text(r.get("reference"))]
        # exact repeats only: moving an existing line to the front is a real edit
        if new and len(new) > 15 and any(new == o for o in olds if o):
            out.append(f"The creative recommendation for {r.get('ad_variant_id')} ({r.get('element')}) proposes text "
                       "that is already in the current ad. Propose a real change and quote the current line in `reference`.")
    return out


def test_budget_contradictions(text: str, comparisons: list[dict]) -> list[tuple[str, dict]]:
    """Sentences about the proposed test's budget that disagree with fits_budget computed in code
    (estimated_cost_usd <= available_for_test_usd). Returns (sentence, proposed comparison) pairs."""
    priced = [c for c in comparisons if c.get("status") == "proposed" and isinstance(c.get("fits_budget"), bool)]
    if not priced:
        return []
    c0 = priced[0]
    out = []
    for clause in re.split(r"(?<=[.;!?])\s+", text or ""):
        if not re.search(r"\b(test|comparison|slot|experiment|arms?)\b", clause, re.I) or not _FITS_YES.search(clause):
            continue
        if re.search(r"\bexceed|\bmore than\b|\bless than\b", clause, re.I):  # direction is ambiguous: skip
            continue
        says_fits = not _FITS_NO.search(clause)
        if says_fits != c0["fits_budget"]:
            out.append((clause.strip(), c0))
    return out


def test_budget_sentence(c: dict) -> str:
    """The budget sentence for a proposed test, written from the code-computed fields only."""
    cost, avail = _usd(c.get("estimated_cost_usd")), _usd(c.get("available_for_test_usd"))
    if c.get("fits_budget"):
        return f"The proposed test costs {cost} and {avail} is left after the booking, so it fits the remaining budget."
    return (f"The proposed test costs {cost} but only {avail} is left after the booking, "
            "so it does not fit the remaining budget.")


def test_budget_claim_problems(text: str, comparisons: list[dict]) -> list[str]:
    """Clauses about the proposed test's budget must agree with fits_budget computed in code."""
    return [f"The rationale says \"{clause[:160]}\", but the test costs {_usd(c.get('estimated_cost_usd'))} and "
            f"{_usd(c.get('available_for_test_usd'))} is available, so fits_budget is {str(c['fits_budget']).lower()}."
            for clause, c in test_budget_contradictions(text, comparisons)]


def rewrite_test_budget_sentences(o: dict) -> list[dict]:
    """Last resort after the repair retry: replace every contradicting sentence in the rationale and in
    the comparisons' findings with the sentence written from the computed values."""
    done = []

    def fix(text: str) -> str:
        for clause, c in test_budget_contradictions(text, o["comparisons"]):
            new = test_budget_sentence(c)
            text = text.replace(clause, new, 1)
            done.append({"old": clause[:300], "new": new})
        return text

    o["rationale"] = fix(o["rationale"])
    for c in o["comparisons"]:
        if isinstance(c.get("finding"), str):
            c["finding"] = fix(c["finding"])
    return done


def room_claim_problems(text: str, facts: dict, room: dict) -> list[str]:
    """Clauses of the rationale that claim room / no room / an amount of room in one scope,
    checked against room_after_booking. Clauses naming several scopes or an ad limit are skipped."""
    names = {}
    counts = {}
    for sc in facts["scopes"]:
        n = sc.get("region") or sc.get("country")
        if n:
            counts[n] = counts.get(n, 0) + 1
    by_id = {r["scope"]: r for r in room["scopes"]}
    for r in room["scopes"]:
        if r["where"] and counts.get(r["where"]) == 1:
            names[r["where"]] = r["scope"]
    out = []
    for clause in re.split(r"(?<=[.;!?])\s+|,\s+|\s+(?:while|whereas|but|and then)\s+", text or ""):
        refs = {sid for sid in by_id if re.search(rf"\b{re.escape(sid)}\b", clause)}
        refs |= {sid for n, sid in names.items() if re.search(rf"\b{re.escape(n)}\b", clause)}
        # skip clauses about an ad limit or about the secondary metric ("4 points of room at 5.9%")
        if len(refs) != 1 or re.search(r"\blimit\b|ad-limit|%|\bpoints?\b|percent", clause, re.I):
            continue
        r = by_id[refs.pop()]
        # two readings of "room": the scope cap's own room, and what bookable options there could still
        # take (ad limits included). A claim contradicts the facts only if it is wrong under both.
        scope_room = r["room_usd"]
        if r["bookable_options"]:
            rooms = [b["room_usd"] for b in r["bookable_options"]]
            usable = "none" if any(x is None for x in rooms) else max(rooms)
        else:
            usable = scope_room
        readings = [x for x in (scope_room, usable)]
        any_room = any(x in ("no scope cap", "none") or x >= 1 for x in readings)
        all_room = all(x in ("no scope cap", "none") or x >= 1 for x in readings)
        what = (f"{r['where']} ({r['scope']}) has " +
                ("no scope cap" if scope_room == "no scope cap" else
                 f"{_usd(scope_room)} left under its {_usd(r['scope_cap_usd'])} scope cap (booked {_usd(r['booked_usd'])})")
                + (f", and its bookable options can take {_usd(usable)} more" if isinstance(usable, (int, float))
                   and usable != scope_room else ""))
        quote = clause.strip()[:140]
        says_no_room = bool(_ROOM_NO.search(clause)) or (bool(_ROOM_YES.search(clause)) and bool(_NEGATION.search(clause))
                                                          and not re.search(r"not (?:yet )?(?:at|hit|reached)", clause, re.I))
        says_room = bool(_ROOM_YES.search(clause)) and not says_no_room
        if (says_no_room and all_room) or (says_room and not any_room):
            out.append(f"The rationale says \"{quote}\", but after this booking {what}.")
        for m in _ROOM_AMOUNT.finditer(clause):
            amt = float(m.group(1).replace(",", ""))
            nums = [x for x in readings if isinstance(x, (int, float))]
            if nums and len(nums) == len(readings) and all(abs(amt - x) >= 0.5 for x in nums):
                out.append(f"The rationale says \"{quote}\", but after this booking {what}.")
    return list(dict.fromkeys(out))


def _baseline_view(facts: dict) -> dict:
    """The baseline as a numbered booking order (the order code filled it in), with each
    booking's metrics and what limited the amount."""
    opts = _option_index(facts)
    base = facts["baseline_allocation"]
    budget = facts["request"].get("budget_usd") or 0
    order, spent, scope_used = [], 0.0, {}
    for i, a in enumerate(base["allocations"], 1):
        o = opts[(a["ad_variant_id"], a["scope"]["scope_id"])]
        p, s = o["primary"], o["secondary"]
        amt = a["allocation_usd"]
        scope_cap = o["scope_cap_usd"]
        left_in_scope = None if scope_cap is None else scope_cap - scope_used.get(o["scope_id"], 0)
        if o.get("block"):
            limited_by = f"one complete block at its signed price {_usd(o['block']['price'])} ({o['block']['limit_id']})"
        elif o["active_limit"] and o["active_limit"].get("max_spend_usd") is not None \
                and amt >= math.floor(o["active_limit"]["max_spend_usd"]):
            limited_by = f"ad limit {o['active_limit']['limit_id']} ({_usd(o['active_limit']['max_spend_usd'])})"
        elif left_in_scope is not None and amt >= math.floor(left_in_scope):
            limited_by = f"scope cap {_usd(scope_cap)}" + (" (shared, partly used)" if left_in_scope < scope_cap else "")
        else:
            limited_by = f"remaining budget {_usd(budget - spent)}"
        entry = {"order": i, "ad": o["ad_id"], "scope": o["scope_id"],
                 "where": o["scope"].get("region") or o["scope"].get("country"),
                 "allocation_usd": amt, "limited_by": limited_by,
                 "primary": {"name": p["name"], "value": p["value"]},
                 "secondary_pct": s["value"]}
        if p.get("net_value_per_dollar") is not None:
            entry["primary"]["net_value_per_dollar"] = round(p["net_value_per_dollar"], 2)
        order.append(entry)
        spent += amt
        scope_used[o["scope_id"]] = scope_used.get(o["scope_id"], 0) + amt
    booked = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in base["allocations"]}
    room = room_after_booking(facts, base["allocations"])
    room_by_scope = {r["scope"]: r for r in room["scopes"]}
    not_booked = []
    for o in facts["options"]:
        if not o["fundable"] or (o["ad_id"], o["scope_id"]) in booked:
            continue
        r = room_by_scope.get(o["scope_id"]) or {}
        if facts.get("booking_mode") == "fixed_blocks":
            why = "only one complete block can be booked and a higher-ranked block was chosen"
        elif r.get("at_cap"):
            why = "its scope cap is already used by higher-ranked bookings"
        elif base["unallocated_budget_usd"] < 1:
            why = "the budget was used by higher-ranked bookings"
        else:
            why = "an ad limit leaves no room"
        not_booked.append({"ad": o["ad_id"], "scope": o["scope_id"], "primary": o["primary"]["value"], "why": why})
    return {"booking_order": order, "unallocated_budget_usd": base["unallocated_budget_usd"],
            "fundable_but_not_booked": not_booked,
            "room_after_booking": room_after_booking(facts, base["allocations"]),
            "ranking_rule": {"cost_per_outcome": "lowest cost per outcome first",
                             "net_value": "highest net value per dollar first",
                             "max_confirmed_outcomes": "most confirmed outcomes first"}.get(
                                 facts["request"].get("objective"), "")}


def _delivery_rows(delivery_ids: list[str]) -> dict[str, dict]:
    marks, ids = tools._in(delivery_ids)
    if not ids:
        return {}
    rows = tools._query("delivery_report.sqlite",
                        f"SELECT * FROM delivery_report WHERE delivery_id IN ({marks})", ids)
    return {r["delivery_id"]: r for r in rows}


def pool_ab_arms(facts: dict) -> list[dict]:
    """Per completed comparison and arm: pooled spend, success-event outcomes and secondary counts."""
    req = facts["request"]
    as_of, event, metric = req["as_of"], req.get("success_event"), req.get("secondary_metric")
    out = []
    for t in facts["ab_tests"]:
        all_ids = [d for ids in t["arms"].values() for d in ids]
        drows = _delivery_rows(all_ids)
        outs = tools.get_outcomes.__wrapped__(all_ids, as_of)
        secs = tools.get_secondary.__wrapped__(all_ids, as_of)
        arms = []
        for arm_id, ids in t["arms"].items():
            o_rows = [o for o in outs if o["delivery_id"] in ids and o["event"] == event]
            s_rows = [s for s in secs if s["delivery_id"] in ids and s["metric"] == metric]
            spend = round(sum(drows[d]["spend_usd"] for d in ids if d in drows), 2)
            o_status = "pending" if any(o["status"] == "pending" for o in o_rows) else \
                ("unavailable" if len(o_rows) < len(ids) or any(o["status"] != "confirmed" for o in o_rows) else "confirmed")
            n = sum(o["count"] for o in o_rows if o["count"] is not None)
            s_status = "pending" if any(s["status"] == "pending" for s in s_rows) else \
                ("unavailable" if len(s_rows) < len(ids) or any(s["status"] != "confirmed" for s in s_rows) else "confirmed")
            num = sum(s["numerator"] for s in s_rows if s["numerator"] is not None)
            den = sum(s["denominator"] or 0 for s in s_rows if s["numerator"] is not None)
            rate = round(num / den * 100, 2) if s_status == "confirmed" and den else None
            op, lim = req.get("secondary_operator"), req.get("secondary_limit_pct")
            meets = None if rate is None or lim is None else (rate <= lim if op == "<=" else rate >= lim if op == ">=" else None)
            arms.append({
                "arm_id": arm_id, "delivery_ids": ids,
                "ad_ids": sorted({drows[d]["ad_id"] for d in ids if d in drows}),
                "scope_ids": sorted({drows[d]["scope_id"] for d in ids if d in drows}),
                "spend_usd": spend, "outcomes": n, "outcome_status": o_status,
                "cost_per_outcome": round(spend / n, 2) if o_status == "confirmed" and n else None,
                "secondary_rate_pct": rate, "secondary_num": num, "secondary_den": den,
                "secondary_status": s_status, "meets_limit": meets,
                "report_ids": [o["report_id"] for o in o_rows if o["report_id"]] +
                              [s["report_id"] for s in s_rows if s["report_id"]],
                "changed_element": t["changed_element"].get(arm_id),
                "held_fixed": t["held_fixed"].get(arm_id),
            })
        out.append({"comparison_id": t["comparison_id"], "reported_on": t["reported_on"], "arms": arms})
    return out


def _examples(case_id: str) -> str:
    with (tools.DATA_DIR / "sample_output.csv").open(encoding="utf-8", newline="") as f:
        rows = {r["case_id"]: r for r in csv.DictReader(f)}
    picks = [c for c in EXAMPLE_CASES if c != case_id and c in rows][:2]
    blocks = []
    for c in picks:
        r = rows[c]
        ex = {
            "creative_recommendations": json.loads(r["creative_recommendations_json"]),
            "comparisons": json.loads(r["comparisons_json"]),
            "evidence_refs": json.loads(r["evidence_refs_json"])[:6],
            "rationale": r["rationale"],
        }
        blocks.append(f"### Example ({c})\n{json.dumps(ex, ensure_ascii=False)}")
    return "\n\n".join(blocks)


# --------------------------------------------------------------------------- extra tools

def _as_creative_object(data) -> dict:
    """The media model sometimes answers with a JSON list (one object per image) instead of one
    object. Merge such a list into one description; reject anything that is not JSON objects."""
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and data and all(isinstance(x, dict) for x in data):
        if len(data) == 1:
            return data[0]
        merged = dict(data[0])
        for k in ("timeline", "people", "objects", "on_screen_text"):
            vals = []
            for x in data:
                v = x.get(k)
                vals += v if isinstance(v, list) else ([v] if v else [])
            merged[k] = list(dict.fromkeys(json.dumps(v, ensure_ascii=False) for v in vals))
            merged[k] = [json.loads(v) for v in merged[k]]
        merged["summary"] = " ".join(str(x.get("summary") or "") for x in data).strip()
        return merged
    err = llm.LLMError(f"media description is {type(data).__name__}, not a JSON object")
    err.kind = "invalid_json"
    raise err


def inspect_creative(ad_id: str, case_id: str | None = None) -> dict:
    """Describe an ad's media once with the media model; cached in code/cache/creative/<ad_id>.json."""
    cache = CREATIVE_CACHE / f"{ad_id}.json"
    if cache.exists():
        result = json.loads(cache.read_text(encoding="utf-8"))
        tools.TRACE.append({"tool": "inspect_creative", "args": {"ad_id": ad_id}, "n_results": 1, "cached": True})
        return result
    ad = tools.get_ad(ad_id)
    files = [tools.DATA_DIR / m["path"] for m in (ad or {}).get("media_paths", []) if m["exists"]]
    if not ad or not files:
        tools.TRACE.append({"tool": "inspect_creative", "args": {"ad_id": ad_id}, "n_results": 0})
        return {"ad_id": ad_id, "error": "no media files"}
    is_video = any(f.suffix.lower() in (".mp4", ".mov", ".webm") for f in files)
    prompt = (
        f"Describe this {'video ad' if is_video else 'image ad'} for a marketing analyst.\n"
        f"Ad copy: {ad['copy']!r}\nCTA button: {ad['cta']!r}\n"
        "Return JSON: {\"format\": \"video\"|\"image\"|\"carousel\", \"duration_s\": number|null, "
        "\"summary\": str, \"timeline\": [{\"start\": \"mm:ss\", \"end\": \"mm:ss\", \"visual\": str, "
        "\"on_screen_text\": str|null, \"audio\": str|null}], \"people\": [str], \"objects\": [str], "
        "\"on_screen_text\": [str], \"cta_timing\": str|null, \"product_first_shown\": \"mm:ss\"|null, "
        "\"language\": str|null}. For images use one timeline entry per image with start/end null. "
        "Quote on-screen text exactly. Timestamps are from the start of the video."
    )
    try:
        res = llm.call_llm(prompt, "media", media=files, phase="media", case_id=case_id)
        result = {"ad_id": ad_id, "media": [f.name for f in files], "model": res["model"],
                  **_as_creative_object(res["data"])}
        tools.TRACE.append({"tool": "llm_call", "args": {"phase": "media", "ad_id": ad_id},
                            "model": res["model"], "cached": res["cached"], "skipped_models": res.get("skipped", []),
                            **res["usage"]})
    except llm.LLMError as exc:
        tools.TRACE.append({"tool": "inspect_creative", "args": {"ad_id": ad_id}, "n_results": 0, "error": str(exc)[:200]})
        return {"ad_id": ad_id, "error": str(exc)[:300]}
    CREATIVE_CACHE.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    tools.TRACE.append({"tool": "inspect_creative", "args": {"ad_id": ad_id}, "n_results": 1})
    return result


def _segments_for_ad(facts: dict, ad_id: str) -> list[dict]:
    ids = {d for o in facts["options"] if o["ad_id"] == ad_id for d in o["delivery_ids"]}
    rows = [s for s in facts["video_segments"] if s["delivery_id"] in ids]
    tools.TRACE.append({"tool": "get_video_segments", "args": {"ad_id": ad_id}, "n_results": len(rows)})
    return [{k: s[k] for k in ("segment_report_id", "delivery_id", "start", "end", "playbacks_at_start",
                               "playbacks_at_end", "retention_pct", "cta_clicks", "cta_clicks_per_100_playbacks")}
            for s in rows]


def _peers_view(facts: dict) -> list[dict]:
    tools.TRACE.append({"tool": "get_peer_benchmarks", "args": {"campaign_id": facts["request"]["campaign_id"]},
                        "n_results": len(facts["peer_benchmarks"])})
    out = []
    for p in facts["peer_benchmarks"]:
        out.append({
            "ad_id": p["ad_id"], "brand": p["brand"], "copy": (p["ad_copy"] or "")[:250], "cta": p["cta"],
            "deliveries": [{"delivery_id": d["delivery_id"], "region": (d.get("scope") or {}).get("region"),
                            "channel": (d.get("scope") or {}).get("channel"),
                            "audience": (d.get("scope") or {}).get("audience"),
                            "spend": d["spend_usd"], "clicks": d["clicks"]} for d in p["deliveries"]],
            "outcomes": [{k: o[k] for k in ("delivery_id", "event", "count", "status", "report_id")} for o in p["outcomes"]],
            "secondary": [{k: s[k] for k in ("delivery_id", "metric", "rate_pct", "status", "window_days", "report_id")}
                          for s in p["secondary"]],
        })
    return out


def run_tools(plan: dict, facts: dict, case_id: str) -> dict:
    ad_ids = set(facts["ads"])
    results, seen = {}, set()
    for t in (plan.get("tools") or [])[:3]:
        name, ad_id = t.get("name"), t.get("ad_id")
        key = (name, ad_id)
        if key in seen:
            continue
        seen.add(key)
        if name == "inspect_creative" and ad_id in ad_ids:
            results[f"inspect_creative:{ad_id}"] = inspect_creative(ad_id, case_id)
        elif name == "get_video_segments" and ad_id in ad_ids:
            results[f"video_segments:{ad_id}"] = _segments_for_ad(facts, ad_id)
        elif name == "get_peer_benchmarks" and "peer_benchmark" in (plan.get("question_asks") or []):
            results["peer_benchmarks"] = _peers_view(facts)  # only when the question is about peers
    return results


# --------------------------------------------------------------------------- code-side output

def _option_index(facts: dict) -> dict[tuple[str, str], dict]:
    return {(o["ad_id"], o["scope_id"]): o for o in facts["options"]}


def apply_allocation_changes(changes: list, facts: dict, allocations: list[dict]) -> tuple[list[dict], list[dict]]:
    """Apply LLM allocation changes only when every limit still holds. Returns (allocations, decisions)."""
    opts = _option_index(facts)
    scopes = {s["scope_id"]: s for s in facts["scopes"]}
    budget = facts["request"].get("budget_usd") or 0
    current = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in allocations}
    decisions = []
    if facts.get("booking_mode") == "fixed_blocks":
        return allocations, [{"change": ch, "accepted": False,
                              "reason": "fixed-block booking: code books one complete block at its signed price"}
                             for ch in changes or []]
    for ch in changes or []:
        if not isinstance(ch, dict):
            continue
        action = ch.get("action", "set")
        key = (ch.get("ad_variant_id"), ch.get("scope_id") or (ch.get("scope") or {}).get("scope_id"))
        amount = ch.get("allocation_usd", 0)
        reject = None
        opt = opts.get(key)
        if action == "remove":
            if key not in current:
                reject = "not in current allocation"
            else:
                current.pop(key)
        else:
            if opt is None:
                reject = "no such option"
            elif opt["eligible"] != 1:
                reject = "scope is not eligible"
            elif not opt["fundable"]:
                reject = "option is not fundable: " + "; ".join(opt["exclusion_reasons"])
            elif not isinstance(amount, (int, float)) or amount < 0 or float(amount) != math.floor(amount):
                reject = "amount is not a whole, non-negative dollar value"
            else:
                others = {k: v for k, v in current.items() if k != key}
                scope_used = sum(v for (a, s), v in others.items() if s == key[1])
                scope_cap = scopes.get(key[1], {}).get("max_spend_usd")
                if opt["pair_cap_usd"] is not None and amount > opt["pair_cap_usd"]:
                    reject = f"over pair cap {_usd(opt['pair_cap_usd'])}"
                elif scope_cap is not None and scope_used + amount > scope_cap:
                    reject = f"over remaining scope cap {_usd(scope_cap - scope_used)}"
                elif sum(others.values()) + amount > budget:
                    reject = f"over remaining budget {_usd(budget - sum(others.values()))}"
                else:
                    if amount == 0:
                        current.pop(key, None)
                    else:
                        current[key] = int(amount)
        decisions.append({"change": ch, "accepted": reject is None, "reason": reject or "within all limits"})
    new_allocs = [{"ad_variant_id": a, "scope": {"scope_id": s}, "allocation_usd": _num(float(v))}
                  for (a, s), v in current.items() if v > 0]
    return new_allocs, decisions


def _cited_pairs(comparisons: list[dict], ab_pooled: list[dict]) -> set[tuple[str, str]]:
    pooled = {t["comparison_id"]: t for t in ab_pooled}
    pairs = set()
    for c in comparisons:
        t = pooled.get(c.get("comparison_id"))
        if not t:
            continue
        for arm in t["arms"]:
            for a in arm["ad_ids"]:
                for s in arm["scope_ids"]:
                    pairs.add((a, s))
    return pairs


def decision_metrics(facts: dict, cited: set[tuple[str, str]]) -> list[dict]:
    req = facts["request"]
    out = []
    for o in facts["options"]:
        if o["eligible"] != 1 and (o["ad_id"], o["scope_id"]) not in cited:
            continue
        p, s = o["primary"], o["secondary"]
        out.append({
            "ad_variant_id": o["ad_id"],
            "scope": {"scope_id": o["scope_id"]},
            "spend_usd": o["spend_usd"],
            "qualifying_outcomes": p["outcomes"],
            "primary": {"name": p["name"], "value": p["value"],
                        "unit": PRIMARY_UNITS.get(p["name"], "USD"), "status": p["status"]},
            "secondary": {"name": s["name"], "value": s["value"], "unit": "percent", "status": s["status"],
                          "operator": s["operator"], "limit": _num(req.get("secondary_limit_pct")),
                          "meets_limit": s["meets_limit"]},
        })
    return out


def price_tests(comparisons: list[dict], plan: dict, unallocated: float, as_of: str) -> list[dict]:
    """Overwrite cost/feasibility fields on proposed tests with code-computed values."""
    prices = plan.get("test_prices") or None
    fees = plan.get("one_time_fees_usd") or 0
    need_by = plan.get("result_needed_by")
    for c in comparisons:
        if c.get("status") != "proposed":
            continue
        for k in ("estimated_cost_usd", "available_for_test_usd", "fits_budget", "fits_deadline"):
            c.pop(k, None)
        if not prices:
            continue
        total = prices.get("total_usd")
        if total is None and prices.get("per_arm_usd") is not None:
            total = prices["per_arm_usd"] * (prices.get("n_arms") or 2)
        if total is None:
            continue
        est = round(total + fees, 2)
        c["estimated_cost_usd"] = _num(float(est))
        c["available_for_test_usd"] = _num(float(round(unallocated, 2)))
        c["fits_budget"] = est <= unallocated
        if need_by:
            days = (prices.get("delivery_days") or 0) + (prices.get("reporting_days") or 0)
            if prices.get("delivery_days") is None and prices.get("reporting_days") is None:
                c["fits_deadline"] = None
            else:
                try:
                    c["fits_deadline"] = date.fromisoformat(as_of) + timedelta(days=days) <= date.fromisoformat(need_by)
                except ValueError:
                    c["fits_deadline"] = None
    return comparisons


def _valid_ids(facts: dict, ab_pooled: list[dict], tool_results: dict) -> set[str]:
    ids = {facts["case_id"], facts["request"].get("campaign_id")}
    ids |= {s["scope_id"] for s in facts["scopes"]}
    ids |= set(facts["ads"])
    for o in facts["options"]:
        ids |= set(o["delivery_ids"]) | set(o["primary"]["report_ids"]) | set(o["secondary"]["report_ids"])
    ids |= {l["limit_id"] for l in facts["ad_limits"]}
    ids |= {t["comparison_id"] for t in facts["ab_tests"]}
    for t in ab_pooled:
        for arm in t["arms"]:
            ids |= set(arm["delivery_ids"]) | set(arm["report_ids"]) | set(arm["ad_ids"])
    ids |= {s["segment_report_id"] for s in facts["video_segments"]}
    for p in facts["peer_benchmarks"]:
        ids.add(p["ad_id"])
        ids |= {d["delivery_id"] for d in p["deliveries"]}
        ids |= {o["report_id"] for o in p["outcomes"] if o["report_id"]}
        ids |= {s["report_id"] for s in p["secondary"] if s["report_id"]}
    if facts.get("brief"):
        ids.add(facts["brief"]["file"])
    return {i for i in ids if i}


def _code_evidence(facts: dict, allocations: list[dict], comparisons: list[dict] | None = None,
                   ab_pooled: list[dict] | None = None, creative: list[dict] | None = None,
                   peers: list[dict] | None = None) -> list[dict]:
    """Records behind each funded placement, each analyzed comparison and each pending
    result in an eligible scope, written by code."""
    req, opts = facts["request"], _option_index(facts)
    refs = []
    pooled = {t["comparison_id"]: t for t in ab_pooled or []}
    for c in comparisons or []:
        t = pooled.get(c.get("comparison_id")) if c.get("status") == "analyzed" else None
        if not t:
            continue
        refs.append({"source_id": t["comparison_id"],
                     "detail": f"Completed comparison reported {t['reported_on']}: "
                               + "; ".join(f"{a['arm_id']} = {', '.join(a['ad_ids'])} in {', '.join(a['scope_ids'])}"
                                           for a in t["arms"]) + "."})
        for a in t["arms"]:
            for rid in a["report_ids"]:
                kind = "outcomes" if rid.startswith("outcome") else "secondary metric"
                refs.append({"source_id": rid, "detail": f"{t['comparison_id']} {a['arm_id']} ({', '.join(a['ad_ids'])}) {kind}: "
                             + (f"{a['outcomes']} outcomes on {_usd(a['spend_usd'])} spend." if kind == "outcomes"
                                else f"{a['secondary_num']} of {a['secondary_den']} ({a['secondary_rate_pct']}%), {a['secondary_status']}.")})
    # funded placements: the scope and any ad limit that set the amount
    for a in allocations:
        o = opts.get((a["ad_variant_id"], a["scope"]["scope_id"]))
        if not o:
            continue
        where = o["scope"].get("region") or o["scope"].get("country")
        cap = o["scope_cap_usd"]
        refs.append({"source_id": o["scope_id"],
                     "detail": f"Eligible {where} placement" + (f", spend cap {_usd(cap)}." if cap is not None else ", no scope cap.")})
        if o["active_limit"]:
            refs.append({"source_id": o["active_limit"]["limit_id"],
                         "detail": f"{o['ad_id']} in {where} capped at {_usd(o['active_limit']['max_spend_usd'])}."})

    # every eligible scope, funded or not, with its cap
    for sc in facts["scopes"]:
        if sc.get("eligible") == 1:
            cap = sc.get("max_spend_usd")
            where = sc.get("region") or sc.get("country")
            refs.append({"source_id": sc["scope_id"], "detail": f"Eligible placement in {where}. " + (
                "No scope spend cap." if cap is None else
                f"Spend cap {_usd(cap)}, so nothing can be booked there." if cap == 0 else f"Spend cap {_usd(cap)}.")})

    # every ad limit in force in an eligible scope (it caps or blocks that option)
    eligible_scopes = {sc["scope_id"]: sc for sc in facts["scopes"] if sc.get("eligible") == 1}
    for l in facts["ad_limits"]:
        if l["status"] == "active" and l["scope_id"] in eligible_scopes:
            sc = eligible_scopes[l["scope_id"]]
            cap = "blocked ($0)" if l.get("max_spend_usd") == 0 else (
                f"capped at {_usd(l['max_spend_usd'])}" if l.get("max_spend_usd") is not None
                else f"capacity {l.get('remaining_capacity')} outcomes")
            refs.append({"source_id": l["limit_id"], "detail": f"{l['ad_id']} in {sc.get('region') or sc.get('country')} "
                                                               f"{cap} from {l['effective_on']}: {l['reason'][:100]}"})

    # every funded ad and every ad a creative recommendation edits
    ad_ids = list(dict.fromkeys([a["ad_variant_id"] for a in allocations]
                                + [r.get("ad_variant_id") for r in creative or [] if r.get("ad_variant_id")]))
    for ad_id in ad_ids:
        ad = (facts.get("ads") or {}).get(ad_id)
        if ad:
            copy = (ad.get("copy") or "").strip()
            refs.append({"source_id": ad_id, "detail": f"{ad['brand']} ad copy" + (f" “{copy[:90]}{'…' if len(copy) > 90 else ''}”" if copy else "")
                                                      + (f", CTA “{ad['cta']}”" if ad.get("cta") else "")
                                                      + (", with linked creative." if ad.get("media_paths") else ".")})

    # deliveries in ineligible scopes: the records that show why an option cannot be booked
    inelig = [o for o in facts["options"] if o["eligible"] != 1]
    irows = _delivery_rows([d for o in inelig for d in o["delivery_ids"]])
    for o in inelig:
        where = o["scope"].get("region") or o["scope"].get("country")
        for d_id in o["delivery_ids"]:
            d = irows.get(d_id)
            if d:
                refs.append({"source_id": d_id, "detail": f"{o['ad_id']} ran in {where} on {d['delivery_date']}: "
                                                          f"{_usd(d['spend_usd'])} spent, {d['impressions']:,} impressions, "
                                                          f"{d['clicks']:,} clicks; this scope is not eligible for booking."})

    # peer benchmarks, when the answer used them
    for p in peers or []:
        refs.append({"source_id": p["ad_id"], "detail": f"Peer ad from {p['brand']}, used as a benchmark only."})
        for d in p["deliveries"]:
            sc = d.get("scope") or {}
            refs.append({"source_id": d["delivery_id"], "detail": f"Peer {p['brand']} delivery in {sc.get('region') or sc.get('country')} "
                                                                  f"({sc.get('channel')}) on {d['delivery_date']}: {_usd(d['spend_usd'])} spent; "
                                                                  "benchmark only, not a bookable option."})

    # every option listed in decision_metrics: its deliveries and the reports behind its numbers
    cited = _cited_pairs(comparisons or [], ab_pooled or [])
    listed = [o for o in facts["options"] if o["eligible"] == 1 or (o["ad_id"], o["scope_id"]) in cited]
    drows = _delivery_rows([d for o in listed for d in o["delivery_ids"]])
    for o in listed:
        where = o["scope"].get("region") or o["scope"].get("country")
        for d_id in o["delivery_ids"]:
            d = drows.get(d_id)
            if d:
                refs.append({"source_id": d_id, "detail": f"{o['ad_id']} ran in {where} on {d['delivery_date']}: "
                                                          f"{_usd(d['spend_usd'])} spent, {d['impressions']:,} impressions, "
                                                          f"{d['clicks']:,} clicks."})
        p, s = o["primary"], o["secondary"]
        for rid in p["report_ids"]:
            refs.append({"source_id": rid, "detail": (
                f"{o['ad_id']} in {where}: {req.get('success_event')} pending at the cutoff, settles {p.get('settles_on') or 'later'}."
                if p["status"] == "pending" else
                f"{o['ad_id']} in {where}: {p['outcomes']} {req.get('success_event')} on {_usd(o['spend_usd'])} spend.")})
        for rid in s["report_ids"]:
            refs.append({"source_id": rid, "detail": (
                f"{o['ad_id']} in {where}: {s['name']} pending at the cutoff, settles {s.get('settles_on') or 'later'}."
                if s["status"] == "pending" else
                f"{o['ad_id']} in {where}: {s['name']} {s['numerator']} of {s['denominator']} ({s['value']}%) "
                f"over {s['window_days']} days, {'meets' if s['meets_limit'] else 'misses'} the "
                f"{s['operator']} {_num(s['limit'])}% limit.")})
    return refs


def merge_evidence(llm_refs: list, facts: dict, ab_pooled: list, tool_results: dict,
                   allocations: list[dict], comparisons: list[dict] | None = None,
                   creative: list[dict] | None = None) -> tuple[list[dict], list[str]]:
    valid = _valid_ids(facts, ab_pooled, tool_results)
    req = facts["request"]
    case_ref = {"source_id": facts["case_id"],
                "detail": f"Budget {_usd(req.get('budget_usd'))}, {req.get('objective')} on "
                          f"{req.get('success_event')}, {req.get('secondary_metric')} "
                          f"{req.get('secondary_operator')} {_num(req.get('secondary_limit_pct'))}%, cutoff {req.get('as_of')}."}
    out, seen, dropped = [], set(), []
    for r in [case_ref] + [r for r in (llm_refs or []) if isinstance(r, dict)]:
        sid = r.get("source_id")
        if sid == facts["case_id"] and sid in seen:
            continue
        if sid not in valid:
            dropped.append(str(sid))
            continue
        if sid in seen and sid != facts["case_id"]:
            continue
        seen.add(sid)
        out.append({"source_id": sid, "detail": r.get("detail") or ""})
    # an LLM-written case ref replaces the template one
    llm_case = next((r for r in llm_refs or [] if isinstance(r, dict) and r.get("source_id") == facts["case_id"]
                     and r.get("detail")), None)
    if llm_case:
        out[0] = {"source_id": facts["case_id"], "detail": llm_case["detail"]}
    peers = facts["peer_benchmarks"] if "peer_benchmarks" in (tool_results or {}) else []
    for r in _code_evidence(facts, allocations, comparisons, ab_pooled, creative, peers):
        if r["source_id"] not in seen:
            seen.add(r["source_id"])
            out.append(r)
    return out, dropped


def _clean_creative(recs: list, valid: set[str]) -> list[dict]:
    out = []
    for r in recs or []:
        if not isinstance(r, dict):
            continue
        if r.get("source_id") and r["source_id"] not in valid:
            r = {**r, "source_id": None}
        if not r.get("ad_variant_id") and str(r.get("source_id") or "").startswith("ad_"):
            r = {**r, "ad_variant_id": r["source_id"]}  # an edit of an existing ad is not a brand-new creative
        out.append(r)
    return out


def _clean_comparisons(comps: list) -> list[dict]:
    out = []
    for c in comps or []:
        if not isinstance(c, dict) or c.get("status") not in ("analyzed", "proposed"):
            continue
        for k in ("arms", "varied", "held_fixed"):
            v = c.get(k)
            c[k] = [str(x) for x in v] if isinstance(v, list) else ([str(v)] if v else [])
        if c["status"] == "proposed":
            c["comparison_id"] = None
        out.append(c)
    return out


def _known_amounts(facts: dict, allocations: list[dict], unallocated: float, comparisons: list[dict],
                   ab_pooled: list[dict], plan: dict | None = None) -> set[float]:
    """Every dollar figure the facts (and the prices stated in the question) can justify, rounded to cents."""
    req = facts["request"]
    vals = [req.get("budget_usd"), req.get("outcome_value_usd"), req.get("incentive_cost_usd"), unallocated]
    vals += [a["allocation_usd"] for a in allocations]
    for o in facts["options"]:
        p = o["primary"]
        vals += [o["spend_usd"], o["pair_cap_usd"], o["scope_cap_usd"], p.get("net_value_per_dollar")]
        if p["name"] in ("cost_per_outcome", "net_value"):
            vals.append(p["value"])
        uv, inc = p.get("unit_value_usd"), p.get("incentive_cost_usd") or 0
        if uv is not None:
            vals += [uv, uv - inc]
            if p["outcomes"] is not None:
                vals.append(p["outcomes"] * (uv - inc))
        if o.get("block") and o["block"].get("projected_outcomes") is not None:
            proj = o["block"]["projected_outcomes"]
            vals += [o["block"]["price"], p.get("historical", {}).get("value")]
            if uv is not None:
                vals.append(proj * (uv - inc))
    vals += [l.get("max_spend_usd") for l in facts["ad_limits"]]
    vals += [s.get("max_spend_usd") for s in facts["scopes"]]
    for t in ab_pooled:
        for a in t["arms"]:
            vals += [a["spend_usd"], a["cost_per_outcome"]]
    for c in comparisons:
        vals += [c.get("estimated_cost_usd"), c.get("available_for_test_usd")]
    if len(allocations) > 1:
        vals.append(sum(a["allocation_usd"] for a in allocations))
    tp = (plan or {}).get("test_prices") or {}
    if tp:
        n_arms = tp.get("n_arms") or 2
        per_arm, total = tp.get("per_arm_usd"), tp.get("total_usd")
        fees = (plan or {}).get("one_time_fees_usd") or 0
        est = (total if total is not None else (per_arm or 0) * n_arms) + fees
        vals += [per_arm, total, fees or None, est, unallocated / n_arms, est - unallocated, unallocated - est]
        if per_arm is not None:
            vals += [per_arm - unallocated / n_arms]
    return {round(float(v), 2) for v in vals if isinstance(v, (int, float))} | \
        {abs(round(float(v), 2)) for v in vals if isinstance(v, (int, float))}


def unverified_amounts(texts: list[str], known: set[float]) -> list[str]:
    """Dollar figures in free text that match no fact (allowing for rounding to whole dollars)."""
    bad = []
    for text in texts:
        for m in re.finditer(r"\$\s?(\d[\d,]*(?:\.\d+)?)", text or ""):
            v = round(float(m.group(1).replace(",", "")), 2)
            if v in known or any(abs(v - k) < 0.005 or (v.is_integer() and abs(v - round(k)) < 0.005) for k in known):
                continue
            bad.append(m.group(0))
    return bad


CREATIVE_WORDS = re.compile(r"\b(copy|sentence|line|wording|message|headline|caption|cta|button|image|still|"
                            r"photo|video|opening|shot|scene|cut|frame|framing|visual|creative|audio|voice|"
                            r"hook|text|instruction)\b", re.I)


def _varies_creative(comparison: dict) -> bool:
    """True when a proposed test changes an element of the creative (not a market, budget or audience)."""
    return bool(CREATIVE_WORDS.search(" ".join(map(str, comparison.get("varied") or []))))


def _analyzed_from_code(t: dict, req: dict) -> dict:
    """An 'analyzed' comparison entry written from the pooled arm numbers (backstop when the LLM omits it)."""
    def arm_text(a):
        p = (f"{_usd(a['cost_per_outcome'])} per outcome ({a['outcomes']} on {_usd(a['spend_usd'])})"
             if a["cost_per_outcome"] is not None else f"{a['outcomes']} outcomes ({a['outcome_status']})")
        s = (f"{a['secondary_rate_pct']}% {req.get('secondary_metric')} "
             f"({'meets' if a['meets_limit'] else 'misses'} the {req.get('secondary_operator')} "
             f"{_num(req.get('secondary_limit_pct'))}% limit)" if a["secondary_rate_pct"] is not None
             else f"{req.get('secondary_metric')} {a['secondary_status']}")
        return f"{a['arm_id']} ({', '.join(a['ad_ids'])} in {', '.join(a['scope_ids'])}): {p}, {s}"
    changed = next((a["changed_element"] for a in t["arms"] if a.get("changed_element")), "") or ""
    return {"status": "analyzed", "comparison_id": t["comparison_id"], "arms": [a["arm_id"] for a in t["arms"]],
            "varied": [changed.split(". ")[-1].rstrip(".")[:120]] if changed else [],
            "held_fixed": [(t["arms"][0].get("held_fixed") or "").split(". ")[0][:160]] if t["arms"] else [],
            "finding": "; ".join(arm_text(a) for a in t["arms"]) + "."}


def template_rationale(facts: dict, allocations: list[dict], unallocated: float) -> str:
    req = facts["request"]
    if allocations:
        funded = "; ".join(f"{a['ad_variant_id']} in {a['scope']['scope_id']} {_usd(a['allocation_usd'])}" for a in allocations)
        first = f"Fund {funded}, the best {req.get('objective')} options that meet the {req.get('secondary_metric')} limit within their caps."
    else:
        first = "No eligible option has a confirmed result that meets the secondary limit, so nothing is funded."
    excluded = [n for n in facts["notes"] if n.startswith("Excluded") and "not eligible" not in n][:3]
    rest = " ".join(excluded)
    return f"{first} {_usd(unallocated)} stays unallocated. {rest}".strip()


# --------------------------------------------------------------------------- main

class _BaselineOnly(Exception):
    """Internal signal: skip the model calls."""


def _call_json(prompt: str, phase: str, case_id: str, required: dict, trace: dict) -> dict:
    """call_llm with one retry on invalid JSON (prompt nudged so the cache key differs)."""
    for attempt in (1, 2):
        p = prompt if attempt == 1 else prompt + "\n\nYour previous answer was not valid JSON. Return only the JSON object."
        try:
            res = llm.call_llm(p, phase, json_schema=required, phase=phase, case_id=case_id)
            trace["llm_calls"].append({"phase": phase, "model": res["model"], "cached": res["cached"],
                                       "latency_s": res["latency_s"], "skipped_models": res.get("skipped", []),
                                       **res["usage"]})
            return res["data"]
        except llm.LLMError as exc:
            trace["llm_calls"].append({"phase": phase, "error": str(exc)[:300]})
            # cache_miss (cache-only reruns): the original first attempt may have returned invalid JSON,
            # so the answer that was used is cached under the nudged retry prompt
            if getattr(exc, "kind", None) not in ("invalid_json", "cache_miss") or attempt == 2:
                raise
    raise llm.LLMError("unreachable")


def _clean_plan(plan: dict, facts: dict) -> dict:
    ad_ids = set(facts["ads"])
    uv = {}
    for k, v in (plan.get("unit_values") or {}).items():
        try:
            if k in ad_ids and v is not None:
                uv[k] = float(v)
        except (TypeError, ValueError):
            pass
    def _f(x):
        try:
            return float(x) if x is not None else None
        except (TypeError, ValueError):
            return None
    mo = plan.get("min_outcomes")
    try:
        mo = int(mo) if mo is not None else None
    except (TypeError, ValueError):
        mo = None
    tp = plan.get("test_prices") if isinstance(plan.get("test_prices"), dict) else None
    if tp:
        tp = {k: _f(tp.get(k)) for k in ("per_arm_usd", "total_usd", "n_arms", "delivery_days", "reporting_days")}
        for k in ("n_arms", "delivery_days", "reporting_days"):
            tp[k] = int(tp[k]) if tp[k] is not None else None
        if tp["per_arm_usd"] is None and tp["total_usd"] is None:
            tp = None
    need_by = plan.get("result_needed_by")
    try:
        need_by = date.fromisoformat(str(need_by)).isoformat() if need_by else None
    except ValueError:
        need_by = None
    return {
        "unit_values": uv,
        "incentive_cost": _f(plan.get("incentive_cost")),
        "min_outcomes": mo if mo and mo > 0 else None,
        "test_prices": tp,
        "one_time_fees_usd": _f(plan.get("one_time_fees_usd")),
        "result_needed_by": need_by,
        "booking_mode": "fixed_blocks" if plan.get("booking_mode") == "fixed_blocks" else "flexible",
        "question_asks": [a for a in plan.get("question_asks") or [] if a in ASK_VALUES],
        "tools": [t for t in plan.get("tools") or [] if isinstance(t, dict)][:3],
        "reasoning": str(plan.get("reasoning") or "")[:500],
    }


def run_case(case_id: str, requests_file: str = "marketing_requests.csv", use_llm: bool = True) -> dict:
    """Plan -> facts -> tools -> write -> guards. use_llm=False gives the baseline plan with a template
    rationale and no model calls (for testing)."""
    t_start = time.time()
    trace = {"case_id": case_id, "requests_file": requests_file, "tools": [], "plan": None, "overrides": {},
             "guard": [], "llm_calls": [], "evidence_dropped": [], "fallback": False, "errors": [], "timings": {}}

    t0 = time.time()
    facts = build_facts(case_id, requests_file)
    trace["tools"] += facts.get("trace", [])
    trace["timings"]["facts_s"] = round(time.time() - t0, 2)
    if "error" in facts:
        trace["errors"].append(facts["error"])
        trace["fallback"] = True
        row = {c: "[]" for c in OUTPUT_COLUMNS}
        row.update(case_id=case_id, unallocated_budget_usd=0, rationale="Request not found.")
        return {"row": row, "trace": trace}
    req = facts["request"]
    budget = req.get("budget_usd") or 0

    # completed comparisons are pooled in code up front, so even a fallback answer reports them
    plan, written, tool_results, ab_pooled = None, None, {}, pool_ab_arms(facts)
    trace["mode"] = "llm" if use_llm else "baseline"
    try:
        if not use_llm:
            raise _BaselineOnly()
        # ---- PLAN
        t0 = time.time()
        plan_prompt = (PROMPTS / "plan.md").read_text(encoding="utf-8") \
            .replace("<<REQUEST>>", json.dumps(_request_view(req), ensure_ascii=False)) \
            .replace("<<BRIEF>>", _brief_summary(facts["brief"])) \
            .replace("<<FACTS>>", _plan_facts_view(facts))
        trace["plan_prompt_est_tokens"] = llm.estimate_tokens(plan_prompt)
        plan = _clean_plan(_call_json(plan_prompt, "plan", case_id, PLAN_REQUIRED, trace), facts)
        trace["plan"] = plan
        trace["timings"]["plan_s"] = round(time.time() - t0, 2)

        # ---- rerun facts with the plan's overrides
        overrides = {}
        if plan["unit_values"] and req.get("outcome_value_usd") is None:
            overrides["unit_values"] = plan["unit_values"]
        if plan["min_outcomes"]:
            overrides["min_outcomes"] = plan["min_outcomes"]
        if plan["incentive_cost"] is not None and req.get("incentive_cost_usd") is None:
            overrides["incentive_cost"] = plan["incentive_cost"]
        if plan["booking_mode"] == "fixed_blocks":
            overrides["booking_mode"] = "fixed_blocks"
        if overrides:
            facts = build_facts(case_id, requests_file, overrides)
            trace["tools"] += facts.get("trace", [])
        trace["overrides"] = overrides

        # ---- tools
        t0 = time.time()
        tools.TRACE.clear()
        tool_results = run_tools(plan, facts, case_id)
        ab_pooled = pool_ab_arms(facts)
        trace["tools"] += list(tools.TRACE)
        trace["timings"]["tools_s"] = round(time.time() - t0, 2)

        # ---- WRITE
        t0 = time.time()
        write_prompt = (PROMPTS / "write.md").read_text(encoding="utf-8") \
            .replace("<<REQUEST>>", json.dumps(_request_view(req), ensure_ascii=False)) \
            .replace("<<FACTS>>", _facts_view(facts)) \
            .replace("<<BASELINE>>", json.dumps(_baseline_view(facts), ensure_ascii=False)) \
            .replace("<<AB_TESTS>>", json.dumps(ab_pooled, ensure_ascii=False) if ab_pooled else "(none)") \
            .replace("<<TOOLS>>", json.dumps(tool_results, ensure_ascii=False) if tool_results else "(none)") \
            .replace("<<PLAN>>", json.dumps({k: plan[k] for k in ("question_asks", "test_prices", "one_time_fees_usd",
                                                                  "result_needed_by", "reasoning")}, ensure_ascii=False)) \
            .replace("<<EXAMPLES>>", _examples(case_id))
        written = _call_json(write_prompt, "write", case_id, WRITE_REQUIRED, trace)
        trace["timings"]["write_s"] = round(time.time() - t0, 2)
    except _BaselineOnly:
        pass
    except llm.LLMError as exc:
        trace["errors"].append(str(exc)[:500])
        trace["fallback"] = True
    except Exception as exc:  # never crash a run
        trace["errors"].append(f"{type(exc).__name__}: {exc}"[:500])
        trace["fallback"] = True

    def assemble(w: dict | None) -> dict:
        """Turn one write output (or None for the fallback) into checked output parts."""
        allocs, guard = facts["baseline_allocation"]["allocations"], []
        if w:
            allocs, guard = apply_allocation_changes(w.get("allocation_changes"), facts, allocs)
        unalloc = round(budget - sum(a["allocation_usd"] for a in allocs), 2)
        if w:
            valid = _valid_ids(facts, ab_pooled, tool_results)
            comps = price_tests(_clean_comparisons(json.loads(json.dumps(w.get("comparisons") or []))),
                                plan, unalloc, req["as_of"])
            creative = _clean_creative(w.get("creative_recommendations"), valid)
            evidence, dropped = merge_evidence(w.get("evidence_refs"), facts, ab_pooled, tool_results, allocs, comps,
                                               creative)
            have = {e["source_id"] for e in evidence}
            for r in creative:  # every record a creative recommendation leans on is cited too
                sid = r.get("source_id")
                if sid and sid not in have:
                    have.add(sid)
                    evidence.append({"source_id": sid, "detail": f"{r.get('ad_variant_id') or 'new creative'} "
                                     f"{r.get('element') or ''}" + (f" at {r['reference']}" if r.get("reference") else "")
                                     + " supports the creative recommendation."})
            rationale = str(w.get("rationale") or "").strip() or template_rationale(facts, allocs, unalloc)
        else:
            comps, creative, dropped = [], [], []
            evidence, _ = merge_evidence([], facts, ab_pooled, tool_results, allocs)
            rationale = template_rationale(facts, allocs, unalloc)
        known = _known_amounts(facts, allocs, unalloc, comps, ab_pooled, plan)
        bad = unverified_amounts([rationale] + [c.get("finding", "") or "" for c in comps]
                                 + [c.get("decision_rule", "") or "" for c in comps], known)
        room_bad = room_claim_problems(rationale, facts, room_after_booking(facts, allocs)) \
            + sum((test_budget_claim_problems(t, comps) for t in [rationale] + [c.get("finding") or "" for c in comps]), []) \
            + noop_creative_problems(creative, facts)
        return {"allocations": allocs, "guard": guard, "unallocated": unalloc, "comparisons": comps,
                "creative": creative, "evidence": evidence, "dropped": dropped, "rationale": rationale,
                "unverified": bad, "room_claims": room_bad}

    out = assemble(written if written and not trace["fallback"] else None)

    # ---- one corrective rewrite when the answer has checkable problems:
    #      dollar figures that match no fact, or no creative entry although the question asks for one
    def problems(o: dict) -> list[str]:
        found = [f"These dollar figures match no value in the facts: {', '.join(o['unverified'])}. Copy every "
                 "dollar figure exactly from the facts, baseline or A/B arms (do not recompute or re-round)."] \
            if o["unverified"] else []
        found += [p + " Every claim about remaining room, caps or where extra budget could go must match "
                  "`room_after_booking` in the baseline." for p in o["room_claims"]]
        asks = set((plan or {}).get("question_asks") or [])
        reported = {c.get("comparison_id") for c in o["comparisons"] if c.get("status") == "analyzed"}
        missing = [t["comparison_id"] for t in ab_pooled if t["comparison_id"] not in reported]
        if missing:
            found.append(f"The completed comparison(s) {', '.join(missing)} are not reported. Add each as an "
                         "'analyzed' entry with its recorded arm IDs, what varied, what was held fixed, and a finding "
                         "with each arm's primary and secondary result from the pooled A/B arms.")
        creative_test = any(c.get("status") == "proposed" and _varies_creative(c) for c in o["comparisons"])
        if (asks & {"creative_edit", "new_creative"} or creative_test) and not o["creative"]:
            found.append("The question asks for a creative recommendation (an edit, a new line of copy or a new "
                         "creative) but creative_recommendations is empty. Add it for the ad being changed, "
                         "quoting the current line or scene, and make any proposed test vary that element of that ad.")
        return found

    first = problems(out) if written and not trace["fallback"] else []
    if first:
        fix_prompt = write_prompt + "\n\n## Correction\nRewrite the whole answer and fix these problems:\n- " \
            + "\n- ".join(first)
        try:
            t0 = time.time()
            retry = _call_json(fix_prompt, "write", case_id, WRITE_REQUIRED, trace)
            retried = assemble(retry)
            after = problems(retried)
            keep_retry = len(after) < len(first) or (len(after) == len(first) and
                                                     len(retried["unverified"]) < len(out["unverified"]))
            trace["repair_retry"] = {"before": first, "after": after, "kept": "retry" if keep_retry else "original",
                                     "latency_s": round(time.time() - t0, 2)}
            if keep_retry:
                out = retried
        except llm.LLMError as exc:
            trace["repair_retry"] = {"before": first, "error": str(exc)[:300], "kept": "original"}

    # a test-budget contradiction that survived the retry is rewritten from the computed values
    rewritten = rewrite_test_budget_sentences(out)
    if rewritten:
        trace["test_budget_rewritten"] = rewritten
        out["room_claims"] = [p for p in out["room_claims"] if "fits_budget is" not in p]
    if out["room_claims"]:
        trace["room_claims_unresolved"] = out["room_claims"]

    known_tests = {t["comparison_id"]: t for t in ab_pooled}
    cleaned = [c for c in out["comparisons"] if c.get("status") != "analyzed" or c.get("comparison_id") in known_tests]
    if len(cleaned) < len(out["comparisons"]):
        trace["comparisons_dropped"] = [c.get("comparison_id") for c in out["comparisons"]
                                        if c.get("status") == "analyzed" and c.get("comparison_id") not in known_tests]
    reported = {c.get("comparison_id") for c in cleaned if c.get("status") == "analyzed"}
    added = [_analyzed_from_code(t, req) for cid, t in known_tests.items() if cid not in reported]
    if added:
        trace["comparisons_added_by_code"] = [c["comparison_id"] for c in added]
        out["evidence"] += [{"source_id": c["comparison_id"], "detail": "Completed comparison: " + c["finding"][:200]}
                            for c in added if c["comparison_id"] not in {e["source_id"] for e in out["evidence"]}]
    out["comparisons"] = added + cleaned
    allocations, unallocated = out["allocations"], out["unallocated"]
    comparisons, creative, evidence, rationale = out["comparisons"], out["creative"], out["evidence"], out["rationale"]
    trace["guard"], trace["evidence_dropped"], trace["unverified_amounts"] = out["guard"], out["dropped"], out["unverified"]
    metrics = decision_metrics(facts, _cited_pairs(comparisons, ab_pooled))
    row = {
        "case_id": case_id,
        "allocations_json": _dumps(allocations),
        "unallocated_budget_usd": _num(float(unallocated)),
        "decision_metrics_json": _dumps(metrics),
        "creative_recommendations_json": _dumps(creative),
        "comparisons_json": _dumps(comparisons),
        "evidence_refs_json": _dumps(evidence),
        "rationale": rationale,
    }
    trace["timings"]["total_s"] = round(time.time() - t_start, 2)
    calls = [c for c in trace["llm_calls"] if "error" not in c] + \
            [t for t in trace["tools"] if t.get("tool") == "llm_call"]  # media calls made by inspect_creative
    trace["tokens"] = {
        kind: {"calls": sum(1 for c in calls if bool(c.get("cached")) == (kind == "cached")),
               **{k: sum(c.get(k, 0) or 0 for c in calls if bool(c.get("cached")) == (kind == "cached"))
                  for k in ("prompt_tokens", "output_tokens", "thinking_tokens")}}
        for kind in ("api", "cached")}
    trace["models_used"] = sorted({c["model"] for c in calls if c.get("model")})
    return {"row": row, "trace": trace}

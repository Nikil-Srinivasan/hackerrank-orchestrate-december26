"""Deterministic fact builder: turns tool output for one case into scored options
and a rule-based baseline allocation. Pure Python, no LLM.

    from facts import build_facts
    facts = build_facts("case_01", "sample_marketing_requests.csv")
"""

from __future__ import annotations

import math
import re

import tools

# Number words that can appear at the start of a secondary metric name ("seven_day_...").
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "fourteen": 14, "fifteen": 15, "twenty": 20, "thirty": 30,
    "sixty": 60, "ninety": 90,
}

HIGHER_IS_BETTER = {"net_value": True, "max_confirmed_outcomes": True, "cost_per_outcome": False}


def implied_window_days(metric: str | None) -> int | None:
    """Window implied by the metric name: 'seven_day_x' -> 7, '30_day_x' -> 30, else None."""
    if not metric:
        return None
    m = re.match(r"^([a-z]+|\d+)[_-]day", metric)
    if not m:
        return None
    word = m.group(1)
    return int(word) if word.isdigit() else _NUMBER_WORDS.get(word)


def _compare(value: float | None, operator: str | None, limit: float | None) -> bool | None:
    if value is None or limit is None:
        return None
    if operator == "<=":
        return value <= limit
    if operator == ">=":
        return value >= limit
    return None


def _fmt_usd(x: float | None) -> str:
    if x is None:
        return "none"
    return f"${x:,.0f}" if float(x).is_integer() else f"${x:,.2f}"


# --------------------------------------------------------------------------- primary / secondary

def _pool_primary(delivery_ids: list[str], outcomes: list[dict], event: str | None) -> dict:
    """Sum confirmed counts of the success event over the pair's deliveries."""
    rows = {o["delivery_id"]: o for o in outcomes if o["event"] == event}
    total, report_ids, pending, missing, settles = 0, [], False, False, []
    for d in delivery_ids:
        o = rows.get(d)
        if o is None or o["status"] == "not_reported_by_cutoff":
            missing = True
            continue
        report_ids.append(o["report_id"])
        if o["status"] == "pending":
            pending = True
            if o.get("settles_on"):
                settles.append(o["settles_on"])
        else:
            total += o["count"]
    if pending:
        status = "pending"
    elif missing:
        status = "unavailable"
    else:
        status = "confirmed"
    return {
        "outcomes": total if report_ids else None,  # confirmed counts only; None if nothing reported
        "status": status,
        "report_ids": report_ids,
        "settles_on": max(settles) if settles else None,
        "missing_report": missing,
    }


def _primary_metric(objective: str, spend: float, pooled: dict, unit_value: float | None,
                    incentive: float) -> dict:
    status = pooled["status"]
    n = pooled["outcomes"]
    value, extra = None, {}
    if objective == "cost_per_outcome":
        if status == "confirmed":
            if n and n > 0:
                value = round(spend / n, 2)
            else:
                status = "unavailable"  # a measured 0 never gives a cost; no divide by zero
    elif objective == "net_value":
        if unit_value is None:
            status = "unavailable"
        elif status == "confirmed":
            value = round(n * (unit_value - incentive) - spend, 2)
            extra["net_value_per_dollar"] = round(value / spend, 4) if spend else None
        extra["unit_value_usd"] = unit_value
        extra["incentive_cost_usd"] = incentive
    elif objective == "max_confirmed_outcomes":
        if status == "confirmed":
            value = n
    else:
        status = "unavailable"
    return {"name": objective, "value": value, "status": status, "outcomes": n,
            "higher_is_better": HIGHER_IS_BETTER.get(objective), **extra}


def _secondary_metric(delivery_ids: list[str], secondary: list[dict], request: dict) -> dict:
    metric = request.get("secondary_metric")
    rows = {s["delivery_id"]: s for s in secondary if s["metric"] == metric}
    num = den = 0
    report_ids, pending, missing, settles, windows = [], False, False, [], []
    for d in delivery_ids:
        s = rows.get(d)
        if s is None or s["status"] == "not_reported_by_cutoff":
            missing = True
            continue
        report_ids.append(s["report_id"])
        windows.append(s["window_days"])
        if s["status"] == "pending":
            pending = True
            if s.get("settles_on"):
                settles.append(s["settles_on"])
            continue
        num += s["numerator"]
        den += s["denominator"] or 0
    implied = implied_window_days(metric)
    window = min(windows) if windows else None
    if not metric:
        status = "unavailable"
    elif pending:
        status = "pending"
    elif missing or not report_ids:
        status = "unavailable"
    elif implied is not None and window is not None and window < implied:
        status = "partial_window"
    else:
        status = "confirmed"
    rate = round(num / den * 100, 2) if status in ("confirmed", "partial_window") and den > 0 else None
    meets = _compare(rate, request.get("secondary_operator"), request.get("secondary_limit_pct")) \
        if status in ("confirmed", "partial_window") else None
    return {
        "name": metric, "value": rate, "status": status,
        "numerator": num if report_ids else None, "denominator": den if report_ids else None,
        "operator": request.get("secondary_operator"), "limit": request.get("secondary_limit_pct"),
        "meets_limit": meets, "window_days": window, "implied_window_days": implied,
        "report_ids": report_ids, "settles_on": max(settles) if settles else None,
    }


# --------------------------------------------------------------------------- main entry

def build_facts(case_id: str, requests_file: str = "marketing_requests.csv", overrides: dict | None = None) -> dict:
    overrides = overrides or {}
    tools.TRACE.clear()
    notes: list[str] = []

    request = tools.get_request(case_id, requests_file)
    if not request:
        return {"case_id": case_id, "error": "request not found", "trace": list(tools.TRACE)}
    as_of = request["as_of"]
    budget = request.get("budget_usd") or 0.0
    objective = request.get("objective")
    # request field wins; overrides["incentive_cost"] only fills a missing value (e.g. stated in the question)
    incentive = request.get("incentive_cost_usd")
    if incentive is None:
        incentive = overrides.get("incentive_cost") or 0.0
    min_outcomes = overrides.get("min_outcomes", 1)
    # "fixed_blocks": the question allows at most one complete booking at its signed price and asks
    # to project outcomes from history (the plan step reads this from the question text)
    fixed_blocks = overrides.get("booking_mode") == "fixed_blocks"

    brief = tools.get_brief(request["campaign_id"])
    scopes = {s["scope_id"]: s for s in tools.get_scopes(case_id)}
    deliveries = tools.get_deliveries(list(scopes), as_of)
    d_ids = [d["delivery_id"] for d in deliveries]
    outcomes = tools.get_outcomes(d_ids, as_of)
    secondary = tools.get_secondary(d_ids, as_of)
    limits = tools.get_ad_limits(list(scopes), as_of)
    ab_tests = tools.get_ab_tests(d_ids, as_of)
    segments = tools.get_video_segments(d_ids, as_of)
    peers = tools.get_peer_benchmarks(request["campaign_id"], as_of)

    active_limits = {(l["scope_id"], l["ad_id"]): l for l in limits if l["status"] == "active"}
    upcoming_limits = [l for l in limits if l["status"] == "upcoming"]

    # ---- group deliveries into (ad, scope) options
    pairs: dict[tuple[str, str], list[dict]] = {}
    for d in deliveries:
        pairs.setdefault((d["ad_id"], d["scope_id"]), []).append(d)

    ads = {ad_id: tools.get_ad(ad_id) for ad_id in sorted({a for a, _ in pairs}, key=lambda a: (len(a), a))}

    options = []
    for (ad_id, scope_id), ds in sorted(pairs.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        scope = scopes.get(scope_id, {})
        ids = [d["delivery_id"] for d in ds]
        spend = round(sum(d["spend_usd"] for d in ds), 2)
        pooled = _pool_primary(ids, outcomes, request.get("success_event"))
        unit_value = overrides.get("unit_values", {}).get(ad_id, request.get("outcome_value_usd"))
        primary = _primary_metric(objective, spend, pooled, unit_value, incentive)
        primary["report_ids"] = pooled["report_ids"]
        primary["settles_on"] = pooled["settles_on"]
        sec = _secondary_metric(ids, secondary, request)

        limit = active_limits.get((scope_id, ad_id))
        limit_cap = limit["max_spend_usd"] if limit else None
        scope_cap = scope.get("max_spend_usd")
        caps = [c for c in (limit_cap, scope_cap) if c is not None]
        pair_cap = min(caps) if caps else None

        reasons = []
        label = f"{ad_id} in {scope_id} ({scope.get('region') or scope.get('country')})"
        if scope.get("eligible") != 1:
            reasons.append("scope is not eligible")
        if primary["status"] != "confirmed":
            why = {"pending": f"primary result is pending (settles {primary['settles_on'] or 'unknown'})",
                   "unavailable": "primary result is unavailable by the cutoff"}.get(primary["status"], primary["status"])
            if objective == "net_value" and unit_value is None:
                why = "no unit value for net_value"
            elif objective == "cost_per_outcome" and pooled["status"] == "confirmed" and not pooled["outcomes"]:
                why = "0 confirmed outcomes, so no cost per outcome"
            reasons.append(why)
        if sec["meets_limit"] is not True:
            if sec["status"] == "pending":
                reasons.append(f"secondary {sec['name']} is pending (settles {sec['settles_on'] or 'unknown'})")
            elif sec["meets_limit"] is False:
                reasons.append(f"fails secondary limit: {sec['value']}% vs {sec['operator']} {sec['limit']}%")
            else:
                reasons.append(f"secondary {sec['name']} is {sec['status']}")
        block = None
        if fixed_blocks:
            block = _project_block(objective, spend, primary, limit, unit_value, incentive)
            primary = {**primary, **block["primary"]}
            reasons = [r for r in reasons if not r.startswith(("primary result", "0 confirmed", "no unit value"))] \
                if block["primary"].get("status") == "projected" else reasons
            reasons += block["reasons"]
            if block["price"] is not None and block["price"] > budget:
                reasons.append(f"block price {_fmt_usd(block['price'])} exceeds the budget {_fmt_usd(budget)}")
            if block["price"] is not None and scope.get("max_spend_usd") is not None \
                    and block["price"] > scope["max_spend_usd"]:
                reasons.append(f"block price {_fmt_usd(block['price'])} exceeds the scope cap")
        n = primary["outcomes"] or 0
        if n < min_outcomes:
            reasons.append(f"too few outcomes ({n} < {min_outcomes})")
        if limit is not None and limit_cap == 0:
            reasons.append(f"active ad limit {limit['limit_id']} is $0 ({limit['reason']})")
        fundable = not reasons

        if reasons:
            notes.append(f"Excluded {label}: " + "; ".join(reasons) + ".")
        if limit is not None and limit_cap:
            notes.append(f"{label} is capped at {_fmt_usd(limit_cap)} by ad limit {limit['limit_id']}"
                         f" (effective {limit['effective_on']}): {limit['reason']}")
        if limit is not None and limit.get("remaining_capacity") is not None:
            notes.append(f"{label} has remaining capacity of {limit['remaining_capacity']} outcomes "
                         f"per ad limit {limit['limit_id']}.")
        if sec["status"] == "partial_window":
            notes.append(f"{label}: secondary window is {sec['window_days']} days, shorter than the "
                         f"{sec['implied_window_days']} days implied by {sec['name']}.")

        options.append({
            "ad_id": ad_id,
            "scope_id": scope_id,
            "scope": scope,
            "eligible": scope.get("eligible"),
            "delivery_ids": ids,
            "spend_usd": spend,
            "impressions": sum(d["impressions"] for d in ds),
            "clicks": sum(d["clicks"] for d in ds),
            "primary": primary,
            "secondary": sec,
            "active_limit": limit,
            "pair_cap_usd": pair_cap,
            "scope_cap_usd": scope_cap,
            "fundable": fundable,
            "exclusion_reasons": reasons,
            "block": None if block is None else {k: v for k, v in block.items() if k != "primary"},
        })

    for l in upcoming_limits:
        notes.append(f"Ad limit {l['limit_id']} for {l['ad_id']} in {l['scope_id']} is reported but not "
                     f"effective until {l['effective_on']} (max {_fmt_usd(l['max_spend_usd'])}); ignored today.")
    for sid, s in scopes.items():
        if not any(o["scope_id"] == sid for o in options):
            state = "eligible" if s.get("eligible") == 1 else "ineligible"
            notes.append(f"Scope {sid} ({s.get('region') or s.get('country')}, {state}) has no deliveries by the cutoff.")

    if fixed_blocks:
        baseline = _block_allocation(options, budget, objective, notes)
    else:
        baseline = _baseline_allocation(options, scopes, budget, objective, notes)

    return {
        "case_id": case_id,
        "request": request,
        "brief": brief,
        "scopes": list(scopes.values()),
        "ads": ads,
        "options": options,
        "ab_tests": ab_tests,
        "video_segments": segments,
        "peer_benchmarks": peers,
        "ad_limits": limits,
        "baseline_allocation": baseline,
        "booking_mode": "fixed_blocks" if fixed_blocks else "flexible",
        "notes": notes,
        "trace": list(tools.TRACE),
    }


def _project_block(objective: str, spend: float, primary: dict, limit: dict | None,
                   unit_value: float | None, incentive: float) -> dict:
    """Projection for one complete block at its signed price (the active ad limit's max spend):
    projected outcomes = floor(price x historical outcomes / historical spend), then the objective
    on the projection. Historical numbers stay in primary["historical"]."""
    price = (limit or {}).get("max_spend_usd")
    hist = {"spend_usd": spend, "outcomes": primary["outcomes"], "status": primary["status"], "value": primary["value"]}
    out = {"price": price, "limit_id": (limit or {}).get("limit_id"), "projected_outcomes": None, "reasons": [],
           "primary": {"historical": hist}}
    if not price:
        out["reasons"].append("no signed block price (no active ad limit with a spend amount)")
        return out
    if primary["status"] != "confirmed" or not spend or primary["outcomes"] is None:
        return out  # the historical reason (pending / unavailable) already explains it
    projected = math.floor(price * primary["outcomes"] / spend + 1e-9)
    out["projected_outcomes"] = projected
    value, extra = None, {}
    if objective == "net_value":
        if unit_value is None:
            out["reasons"].append("no unit value for net_value")
            return out
        value = round(projected * (unit_value - incentive) - price, 2)
        extra["net_value_per_dollar"] = round(value / price, 4)
        if value <= 0:
            out["reasons"].append(f"projected net value {_fmt_usd(value)} is not positive")
    elif objective == "max_confirmed_outcomes":
        value = projected
    elif objective == "cost_per_outcome":
        value = round(price / projected, 2) if projected > 0 else None
    if value is None:
        out["reasons"].append("no projected outcomes")
        return out
    out["primary"].update({"value": value, "status": "projected", **extra})
    return out


def _block_allocation(options: list[dict], budget: float, objective: str, notes: list[str]) -> dict:
    """Book at most one complete block: the best fundable option at its full signed price."""
    cands = [o for o in options if o["fundable"] and o["block"] and o["block"]["price"]]
    best = None
    if cands:
        if objective == "cost_per_outcome":
            best = min(cands, key=lambda o: (o["primary"]["value"], o["scope_id"], o["ad_id"]))
        else:
            best = max(cands, key=lambda o: (o["primary"]["value"], -o["block"]["price"]))
    if best is None:
        notes.append("No complete block qualifies, so the budget stays unallocated.")
        return {"allocations": [], "unallocated_budget_usd": round(budget or 0, 2)}
    price = best["block"]["price"]
    notes.append(f"Book one complete block: {best['ad_id']} in {best['scope_id']} at its signed price "
                 f"{_fmt_usd(price)} ({best['block']['limit_id']}); projected {best['block']['projected_outcomes']} outcomes.")
    return {"allocations": [{"ad_variant_id": best["ad_id"], "scope": {"scope_id": best["scope_id"]},
                             "allocation_usd": price}],
            "unallocated_budget_usd": round((budget or 0) - price, 2)}


def _rank_key(o: dict, objective: str) -> tuple:
    p = o["primary"]
    cost = p["value"] if objective == "cost_per_outcome" and p["value"] is not None else math.inf
    npd = p.get("net_value_per_dollar")
    npd = npd if npd is not None else -math.inf
    return (cost, -npd, -(p["outcomes"] or 0), o["scope_id"], o["ad_id"])


def _baseline_allocation(options: list[dict], scopes: dict, budget: float, objective: str,
                         notes: list[str]) -> dict:
    allocations = []
    remaining = float(budget or 0)
    scope_left = {sid: s.get("max_spend_usd") for sid, s in scopes.items()}
    for o in sorted((o for o in options if o["fundable"]), key=lambda o: _rank_key(o, objective)):
        if remaining <= 0:
            break
        limits = [remaining]
        if o["pair_cap_usd"] is not None:
            limits.append(o["pair_cap_usd"])
        if scope_left.get(o["scope_id"]) is not None:
            limits.append(scope_left[o["scope_id"]])
        amount = math.floor(min(limits))
        if amount <= 0:
            notes.append(f"{o['ad_id']} in {o['scope_id']} is fundable but its scope cap is already used.")
            continue
        allocations.append({"ad_variant_id": o["ad_id"], "scope": {"scope_id": o["scope_id"]},
                            "allocation_usd": amount})
        remaining -= amount
        if scope_left.get(o["scope_id"]) is not None:
            scope_left[o["scope_id"]] -= amount
    total = sum(a["allocation_usd"] for a in allocations)
    return {"allocations": allocations, "unallocated_budget_usd": round((budget or 0) - total, 2)}

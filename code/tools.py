"""Data tools for the campaign-allocation agent.

Every function reads from DATA_DIR, returns JSON-serializable dicts/lists, never
raises on missing data, and appends {"tool", "args", "n_results"} to TRACE.

Cutoff rule used throughout: a record is visible only if its date
(delivery_date / reported_on / effective_on) is <= as_of. ISO dates compare
correctly as strings.
"""

from __future__ import annotations

import csv
import re
import sqlite3
import threading
from functools import wraps
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "dataset"
BRIEFS_DIR = DATA_DIR / "campaign_briefs"

class _ThreadTrace:
    """Tool-call log kept per thread, so parallel cases never mix their traces.
    Behaves like a list for append / extend / clear / iteration / len."""

    def __init__(self) -> None:
        self._local = threading.local()

    @property
    def _items(self) -> list[dict]:
        if not hasattr(self._local, "items"):
            self._local.items = []
        return self._local.items

    def append(self, item: dict) -> None:
        self._items.append(item)

    def extend(self, items) -> None:
        self._items.extend(items)

    def clear(self) -> None:
        self._items.clear()

    def __iter__(self):
        return iter(list(self._items))

    def __len__(self) -> int:
        return len(self._items)

    def __getitem__(self, i):
        return self._items[i]


TRACE = _ThreadTrace()


# --------------------------------------------------------------------------- helpers

def _traced(fn):
    """Record each call in TRACE; on any error return an empty result instead of raising."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        names = fn.__code__.co_varnames[: fn.__code__.co_argcount]
        call_args = {**dict(zip(names, args)), **kwargs}
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:  # never crash the agent on bad/missing data
            result = {"error": f"{type(exc).__name__}: {exc}"} if fn.__name__ in _DICT_TOOLS else []
        if result is None:
            n = 0
        elif isinstance(result, list):
            n = len(result)
        elif isinstance(result, dict) and "error" in result:
            n = 0
        else:
            n = 1
        TRACE.append({"tool": fn.__name__, "args": call_args, "n_results": n})
        return result

    return wrapper


_DICT_TOOLS = {"get_request", "get_brief", "get_ad"}


def _query(db: str, sql: str, params: Iterable = ()) -> list[dict]:
    path = DATA_DIR / db
    if not path.exists():
        return []
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, tuple(params))]
    finally:
        con.close()


def _in(ids: Iterable[str]) -> tuple[str, list[str]]:
    ids = [i for i in dict.fromkeys(ids or []) if i]
    return ",".join("?" * len(ids)), ids


def _latest_by_cutoff(rows: list[dict], key_fields: tuple[str, ...], as_of: str) -> list[tuple[dict | None, dict]]:
    """Group rows by key; return (latest row with reported_on <= as_of or None, any row for the key)."""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault(tuple(r[k] for k in key_fields), []).append(r)
    out = []
    for key in sorted(groups):
        visible = [r for r in groups[key] if r["reported_on"] <= as_of]
        latest = max(visible, key=lambda r: r["reported_on"]) if visible else None
        out.append((latest, groups[key][0]))
    return out


def _ms_to_mmss(ms: int | None) -> str | None:
    if ms is None:
        return None
    total, rest = divmod(ms, 1000)
    base = f"{total // 60:02d}:{total % 60:02d}"
    return base if rest == 0 else f"{base}.{rest // 100}" if rest % 100 == 0 else f"{base}.{rest:03d}".rstrip("0")


def _to_number(value: str) -> Any:
    if value is None or value.strip() == "":
        return None
    try:
        return float(value)
    except ValueError:
        return value


# --------------------------------------------------------------------------- tools

@_traced
def get_request(case_id: str, requests_file: str = "marketing_requests.csv") -> dict | None:
    """The request row for case_id: numeric fields as floats, empty strings as None."""
    path = DATA_DIR / requests_file
    if not path.exists():
        return None
    with path.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if row.get("case_id") == case_id:
                return {k: _to_number(v) for k, v in row.items()}
    return None


@_traced
def get_brief(campaign_id: str) -> dict | None:
    """The campaign brief whose text names campaign_id (exact ID match, so campaign_1 != campaign_18)."""
    pattern = re.compile(rf"\b{re.escape(campaign_id)}\b")
    for path in sorted(BRIEFS_DIR.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        if pattern.search(text):
            return {"file": f"campaign_briefs/{path.name}", "text": text}
    return None


@_traced
def get_scopes(case_id: str) -> list[dict]:
    """All client scopes for the case. max_spend_usd None means no scope-level cap."""
    return _query("case_scopes.sqlite", "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id", [case_id])


@_traced
def get_deliveries(scope_ids: list[str], as_of: str) -> list[dict]:
    """Deliveries in those scopes with delivery_date <= as_of."""
    marks, ids = _in(scope_ids)
    if not ids:
        return []
    return _query(
        "delivery_report.sqlite",
        f"SELECT * FROM delivery_report WHERE scope_id IN ({marks}) AND delivery_date <= ? "
        "ORDER BY delivery_date, delivery_id",
        [*ids, as_of],
    )


@_traced
def get_outcomes(delivery_ids: list[str], as_of: str) -> list[dict]:
    """Per (delivery_id, event): the latest snapshot reported by as_of (later snapshots replace earlier)."""
    marks, ids = _in(delivery_ids)
    if not ids:
        return []
    rows = _query("outcome_reports.sqlite", f"SELECT * FROM outcome_reports WHERE delivery_id IN ({marks})", ids)
    out = []
    for latest, any_row in _latest_by_cutoff(rows, ("delivery_id", "event"), as_of):
        if latest is None:
            out.append({
                "delivery_id": any_row["delivery_id"], "event": any_row["event"], "stage": any_row["stage"],
                "report_id": None, "count": None, "reported_on": None, "settles_on": None,
                "measurement_definition": None, "status": "not_reported_by_cutoff",
            })
            continue
        out.append({
            "delivery_id": latest["delivery_id"],
            "event": latest["event"],
            "stage": latest["stage"],
            "report_id": latest["report_id"],
            "count": latest["count"],
            "reported_on": latest["reported_on"],
            "settles_on": latest["settles_on"],
            "measurement_definition": latest["measurement_definition"],
            "status": "confirmed" if latest["count"] is not None else "pending",
        })
    return out


@_traced
def get_secondary(delivery_ids: list[str], as_of: str) -> list[dict]:
    """Per (delivery_id, metric): latest snapshot by as_of, with rate_pct when the numerator is known."""
    marks, ids = _in(delivery_ids)
    if not ids:
        return []
    rows = _query("secondary_reports.sqlite", f"SELECT * FROM secondary_reports WHERE delivery_id IN ({marks})", ids)
    out = []
    for latest, any_row in _latest_by_cutoff(rows, ("delivery_id", "metric"), as_of):
        if latest is None:
            out.append({
                "delivery_id": any_row["delivery_id"], "metric": any_row["metric"], "report_id": None,
                "numerator": None, "denominator": None, "rate_pct": None, "window_days": any_row["window_days"],
                "reported_on": None, "settles_on": None, "status": "not_reported_by_cutoff",
            })
            continue
        num, den = latest["numerator"], latest["denominator"]
        rate = round(num / den * 100, 2) if num is not None and den else None
        out.append({
            "delivery_id": latest["delivery_id"],
            "metric": latest["metric"],
            "report_id": latest["report_id"],
            "numerator": num,
            "denominator": den,
            "rate_pct": rate,
            "window_days": latest["window_days"],
            "reported_on": latest["reported_on"],
            "settles_on": latest["settles_on"],
            "status": "confirmed" if num is not None else "pending",
        })
    return out


@_traced
def get_ad_limits(scope_ids: list[str], as_of: str) -> list[dict]:
    """Per (scope_id, ad_id): the latest limit reported AND effective by as_of ("active"),
    plus limits reported by as_of that take effect later ("upcoming")."""
    marks, ids = _in(scope_ids)
    if not ids:
        return []
    rows = _query(
        "ad_limits.sqlite",
        f"SELECT * FROM ad_limits WHERE scope_id IN ({marks}) AND reported_on <= ?",
        [*ids, as_of],
    )
    active: dict[tuple, dict] = {}
    upcoming = []
    for r in rows:
        if r["effective_on"] <= as_of:
            key = (r["scope_id"], r["ad_id"])
            cur = active.get(key)
            if cur is None or (r["reported_on"], r["effective_on"]) > (cur["reported_on"], cur["effective_on"]):
                active[key] = r
        else:
            upcoming.append({**r, "status": "upcoming"})
    out = [{**r, "status": "active"} for _, r in sorted(active.items())]
    out += sorted(upcoming, key=lambda r: (r["scope_id"], r["ad_id"], r["effective_on"]))
    return out


@_traced
def get_ab_tests(delivery_ids: list[str], as_of: str) -> list[dict]:
    """Completed comparisons (reported_on <= as_of) that include any of these deliveries.

    Arm-level texts differ between arms in many comparisons, so changed_element,
    held_fixed and assignment_method are returned per arm: {arm_id: text}.
    """
    marks, ids = _in(delivery_ids)
    if not ids:
        return []
    comp_ids = [r["comparison_id"] for r in _query(
        "ab_tests.sqlite",
        f"SELECT DISTINCT comparison_id FROM ab_tests WHERE delivery_id IN ({marks}) AND reported_on <= ?",
        [*ids, as_of],
    )]
    if not comp_ids:
        return []
    cmarks, cids = _in(comp_ids)
    rows = _query(
        "ab_tests.sqlite",
        f"SELECT * FROM ab_tests WHERE comparison_id IN ({cmarks}) ORDER BY comparison_id, arm_id, delivery_id",
        cids,
    )
    grouped: dict[str, dict] = {}
    for r in rows:
        g = grouped.setdefault(r["comparison_id"], {
            "comparison_id": r["comparison_id"], "arms": {}, "changed_element": {},
            "held_fixed": {}, "assignment_method": {}, "reported_on": r["reported_on"],
        })
        g["arms"].setdefault(r["arm_id"], []).append(r["delivery_id"])
        g["changed_element"][r["arm_id"]] = r["changed_element"]
        g["held_fixed"][r["arm_id"]] = r["held_fixed"]
        g["assignment_method"][r["arm_id"]] = r["assignment_method"]
        g["reported_on"] = max(g["reported_on"], r["reported_on"])
    return list(grouped.values())


@_traced
def get_video_segments(delivery_ids: list[str], as_of: str) -> list[dict]:
    """Video segment metrics reported by as_of, with mm:ss bounds and retention_pct."""
    marks, ids = _in(delivery_ids)
    if not ids:
        return []
    rows = _query(
        "video_segment_metrics.sqlite",
        f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({marks}) AND reported_on <= ? "
        "ORDER BY delivery_id, segment_start_ms",
        [*ids, as_of],
    )
    for r in rows:
        r["start"] = _ms_to_mmss(r["segment_start_ms"])
        r["end"] = _ms_to_mmss(r["segment_end_ms"])
        start = r["playbacks_at_start"]
        r["retention_pct"] = round(r["playbacks_at_end"] / start * 100, 2) if start else None
        clicks = r.get("cta_clicks")
        r["cta_clicks_per_100_playbacks"] = round(clicks / start * 100, 2) if start and clicks is not None else None
    return rows


@_traced
def get_ad(ad_id: str) -> dict | None:
    """Ad creative details; media_paths lists each linked file and whether it exists on disk."""
    rows = _query("ads.sqlite", "SELECT * FROM ads WHERE ad_id = ?", [ad_id])
    if not rows:
        return None
    ad = rows[0]
    paths = [p.strip() for p in (ad.get("media_path") or "").splitlines() if p.strip()]
    return {
        "ad_id": ad["ad_id"],
        "campaign_id": ad["campaign_id"],
        "brand": ad["brand"],
        "ad_source": ad["ad_source"],
        "copy": ad["ad_copy"],
        "cta": ad["cta"],
        "media_paths": [{"path": p, "exists": (DATA_DIR / p).exists()} for p in paths],
    }


@_traced
def get_peer_benchmarks(campaign_id: str, as_of: str) -> list[dict]:
    """Peer ads for the campaign, each with its scoped deliveries, outcomes and secondary metrics by as_of."""
    ads = _query(
        "ads.sqlite",
        "SELECT ad_id, brand, ad_copy, cta FROM ads WHERE campaign_id = ? AND ad_source = 'peer' ORDER BY ad_id",
        [campaign_id],
    )
    out = []
    for ad in ads:
        deliveries = _query(
            "delivery_report.sqlite",
            "SELECT * FROM delivery_report WHERE ad_id = ? AND delivery_date <= ? ORDER BY delivery_date, delivery_id",
            [ad["ad_id"], as_of],
        )
        scope_marks, scope_ids = _in(d["scope_id"] for d in deliveries)
        scopes = {s["scope_id"]: s for s in _query(
            "case_scopes.sqlite", f"SELECT * FROM case_scopes WHERE scope_id IN ({scope_marks})", scope_ids
        )} if scope_ids else {}
        for d in deliveries:
            d["scope"] = scopes.get(d["scope_id"])
        d_ids = [d["delivery_id"] for d in deliveries]
        # call the untraced implementations so the trace shows one peer-benchmark call
        out.append({
            **ad,
            "deliveries": deliveries,
            "outcomes": get_outcomes.__wrapped__(d_ids, as_of) if d_ids else [],
            "secondary": get_secondary.__wrapped__(d_ids, as_of) if d_ids else [],
        })
    return out


ALL_TOOLS = [
    get_request, get_brief, get_scopes, get_deliveries, get_outcomes, get_secondary,
    get_ad_limits, get_ab_tests, get_video_segments, get_ad, get_peer_benchmarks,
]

"""Optional LLM judge: is the rationale and creative advice faithful to the cited evidence?

For a fixed random sample of cases (seed 7), gemma-4-31b-it reads the request, the answer's
rationale, creative recommendations and evidence refs, plus the raw dataset record behind
every cited source_id (looked up by the evaluator, not taken from the agent). It returns a
1-5 score and one sentence. Results are cached by llm.py (same prompt -> no new request) and
saved to code/cache/judge/<case_id>.json so evaluation/main.py can report them without calls.

    python code/evaluation/judge.py --output output.csv --n 40
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE_DIR))
sys.path.insert(0, str(CODE_DIR / "evaluation"))

from checks import Dataset, _source_record  # noqa: E402

JUDGE_MODEL = "gemma-4-31b-it"
JUDGE_DIR = CODE_DIR / "cache" / "judge"
SEED = 7

PROMPT = """You are auditing an ad-budget recommendation for faithfulness. Judge ONLY whether the
rationale and the creative recommendations are supported by the cited evidence records below.
Do not judge writing style, and do not reward advice the evidence does not support.

Score 1-5:
5 = every factual claim (numbers, rankings, timestamps, quoted copy, statuses) matches the records
4 = faithful, with a minor imprecision (rounding, a loose paraphrase)
3 = mostly faithful, but one claim is unsupported or overstated
2 = a material claim contradicts the records, or the advice rests on evidence that is not cited
1 = largely unsupported or contradicted

## Request
<<REQUEST>>

## Answer: rationale
<<RATIONALE>>

## Answer: creative recommendations
<<CREATIVE>>

## Answer: allocations
<<ALLOCATIONS>>

## Cited evidence (source_id, the answer's own detail, and the raw dataset record)
<<EVIDENCE>>

Reply with JSON only: {"score": <1-5 integer>, "reason": "<one sentence naming the main issue or confirming support>"}
"""


def _compact(rec: dict | None, limit: int = 360) -> str:
    if rec is None:
        return "(not found)"
    if "rows" in rec:  # comparison: one line per arm/delivery
        rec = {"rows": [{k: r[k] for k in ("arm_id", "delivery_id", "changed_element", "reported_on")} for r in rec["rows"]]}
    text = json.dumps({k: v for k, v in rec.items() if v not in (None, "")}, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"


def build_prompt(ds: Dataset, row: dict) -> str:
    req = ds.requests[row["case_id"]]
    request = {k: req.get(k) for k in ("case_id", "question", "as_of", "budget_usd", "objective", "success_event",
                                       "outcome_value_usd", "secondary_metric", "secondary_operator",
                                       "secondary_limit_pct")}
    refs = json.loads(row.get("evidence_refs_json") or "[]")
    creative = json.loads(row.get("creative_recommendations_json") or "[]")
    cited = list(dict.fromkeys([e.get("source_id") for e in refs] + [c.get("source_id") for c in creative
                                                                       if c.get("source_id")]))
    details = {e.get("source_id"): e.get("detail") for e in refs}
    lines = []
    for sid in cited[:45]:
        kind, rec = _source_record(ds, sid)
        if kind == "case":
            continue
        lines.append(f"- {sid} [{kind}] answer says: {details.get(sid) or '(cited by a creative recommendation)'}\n"
                     f"  record: {_compact(rec)}")
    if len(cited) > 45:
        lines.append(f"- ... {len(cited) - 45} more citations omitted")
    return (PROMPT.replace("<<REQUEST>>", json.dumps(request, ensure_ascii=False))
            .replace("<<RATIONALE>>", row.get("rationale") or "")
            .replace("<<CREATIVE>>", json.dumps(creative, ensure_ascii=False) if creative else "(none)")
            .replace("<<ALLOCATIONS>>", row.get("allocations_json") or "[]")
            .replace("<<EVIDENCE>>", "\n".join(lines) or "(none)"))


def pick_cases(case_ids: list[str], n: int) -> list[str]:
    ids = sorted(case_ids)
    return sorted(random.Random(SEED).sample(ids, min(n, len(ids))))


def judge_case(ds: Dataset, row: dict) -> dict:
    import llm  # imported lazily so the evaluator runs without an API key when the judge is off

    prompt = build_prompt(ds, row)
    res = llm.call_llm(prompt, model=[JUDGE_MODEL], json_schema={"required": ["score", "reason"]},
                       phase="judge", case_id=row["case_id"])
    data = res["data"] or {}
    try:
        score = int(data.get("score"))
    except (TypeError, ValueError):
        score = None
    out = {"case_id": row["case_id"], "score": score if score in range(1, 6) else None,
           "reason": str(data.get("reason") or "")[:300], "model": res["model"], "cached": res["cached"],
           "prompt_tokens": (res.get("usage") or {}).get("prompt_tokens")}
    JUDGE_DIR.mkdir(parents=True, exist_ok=True)
    (JUDGE_DIR / f"{row['case_id']}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def load_saved(case_ids: list[str]) -> dict[str, dict]:
    out = {}
    for cid in case_ids:
        p = JUDGE_DIR / f"{cid}.json"
        if p.exists():
            out[cid] = json.loads(p.read_text(encoding="utf-8"))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--requests", default="dataset/marketing_requests.csv")
    ap.add_argument("--output", default="output.csv")
    ap.add_argument("--n", type=int, default=40)
    args = ap.parse_args()
    root = CODE_DIR.parent
    req_path = (root / args.requests) if not Path(args.requests).is_absolute() else Path(args.requests)
    ds = Dataset(req_path.parent, req_path.name)
    out_path = (root / args.output) if not Path(args.output).is_absolute() else Path(args.output)
    rows = {r["case_id"]: r for r in csv.DictReader(out_path.open(encoding="utf-8", newline=""))}
    picked = pick_cases([c for c in rows if c in ds.requests], args.n)
    scores = []
    for i, cid in enumerate(picked, 1):
        try:
            r = judge_case(ds, rows[cid])
        except Exception as exc:  # one failed judgement should not stop the rest
            print(f"[{i}/{len(picked)}] {cid}: judge error {str(exc)[:160]}")
            continue
        scores.append(r["score"])
        flag = "  <-- FLAG" if r["score"] is not None and r["score"] <= 2 else ""
        print(f"[{i}/{len(picked)}] {cid}: {r['score']} ({'cached' if r['cached'] else r['model']}) {r['reason'][:120]}{flag}")
    valid = [s for s in scores if s is not None]
    if valid:
        print(f"average {sum(valid) / len(valid):.2f} over {len(valid)} cases; "
              f"flagged (<=2): {sum(1 for s in valid if s <= 2)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

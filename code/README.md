# Campaign budget allocation agent

## Overview

For each marketing request in `dataset/marketing_requests.csv`, the agent reads the request and the
campaign data as it stood on the request's `as_of` date. It then decides how to split the budget
across eligible ad placements, reports the metrics behind that decision, analyses finished A/B tests,
proposes a follow-up test and creative changes, and cites the records it used. It writes one row per
request to `output.csv` in the published format, plus a JSON trace per case in `traces/`.

Money and metrics are computed in Python. The language models only:

- read numbers stated in the question text,
- choose extra tools,
- describe images and videos, and
- write the explanations.

Code then checks what the models wrote before it goes into the output.

## Layout

This archive holds the contents of the repository's `code/` folder. To run it, unzip it into a
folder named `code` at the root of the challenge checkout, next to `dataset/`:

```
<checkout>/
  dataset/            supplied data (not included in the archive)
  code/               this archive
    main.py           batch runner -> output.csv
    agent.py          one case end to end
    facts.py          metrics, eligibility, caps, baseline allocation (no LLM)
    tools.py          data tools over the SQLite files and briefs
    llm.py            model calls: fallbacks, pacing, quotas, local disk cache
    prompts/          plan.md, write.md
    model_config.json model lists per phase and free-tier limits
    evaluation/       independent checks, LLM judge, reports
    traces/           one trace per scored case (the record of how each row was produced)
```

## Architecture

```
request ──> tools ──> facts (code) ──> plan LLM ──> facts again with the plan's numbers
                                           │
                                           └─> extra tools: inspect_creative, video segments, peers
                                                    │
                                                    v
                         write LLM (explanations, tests, creative, optional allocation changes)
                                                    │
                                                    v
          guard (code): allocation limits, metrics, test prices, evidence IDs, checks on claims
                                                    │
                                    one repair retry if a check fails
                                                    │
                                                    v
                                     output row + trace (traces/<case>.json)
```

1. **Tools** read every record that is visible by the request's `as_of` date.
2. **Facts** (`facts.py`) groups deliveries into (ad, scope) options. For each option it computes:
   - the primary metric (`cost_per_outcome`, `net_value` or `max_confirmed_outcomes`);
   - the secondary rate and whether it meets the request's limit;
   - the status: `confirmed`, `pending`, `unavailable`, `partial_window` or `projected`;
   - eligibility, pair caps, shared scope caps, and the ad limits active at `as_of`.

   It then builds a baseline allocation: options ranked by the objective and booked greedily in
   whole dollars within every cap.
3. **Plan** (LLM) reads the question and returns structured fields:
   - unit values per ad, the incentive, and a minimum outcome count;
   - test prices, one-time fees and a result deadline;
   - the booking mode;
   - what the question asks for, and up to 3 extra tools.

   Facts is rebuilt with these values.
4. **Write** (LLM) receives:
   - the facts and the baseline as a numbered booking order;
   - the room left in each scope after booking, and the fundable options not booked with the reason;
   - the pooled A/B arms and the tool results;
   - two worked examples from `dataset/sample_output.csv`.

   It returns the rationale, comparisons, creative recommendations, evidence references and any
   allocation changes.
5. **Guard** (code) produces the final row (see "Guard and repair retry").

## Tools

`tools.py`. Every call is recorded in the case's trace with its arguments and result count.

| Tool | Returns |
|---|---|
| `get_request` | the request row |
| `get_brief` | the campaign brief that names the campaign ID |
| `get_scopes` | the case's scopes: market, audience, platform, eligibility, scope cap |
| `get_deliveries` | deliveries in those scopes dated on or before `as_of` |
| `get_outcomes` | per delivery and event, the latest outcome snapshot reported by `as_of` (confirmed, pending or not reported) |
| `get_secondary` | the same for secondary metrics, with the rate |
| `get_ad_limits` | ad limits reported by `as_of`: active (effective by `as_of`) and upcoming |
| `get_ab_tests` | completed comparisons reported by `as_of` that include the case's deliveries |
| `get_video_segments` | segment playbacks, retention and CTA clicks, with mm:ss bounds |
| `get_ad` | ad copy, CTA and media files |
| `get_peer_benchmarks` | peer ads and their deliveries (benchmark only, never bookable) |
| `inspect_creative` (agent) | a model's description of the ad's image or video, cached per ad |

## How comparisons and A/B tests are used

- **Pooling.** Each completed comparison is pooled per arm in code. The pool covers spend,
  success-event outcomes, cost per outcome, secondary counts and rate, whether the limit is met,
  pending results, and the arm's recorded changed element and held-fixed description.
- **Reporting.** The writer reports each completed comparison with its recorded comparison and arm IDs.
  If the writer leaves one out, code adds it from the pooled numbers. An "analyzed" comparison with an
  ID that does not exist is dropped.
- **Crediting an element.** The write prompt tells the model to credit an element only when the test
  isolates it; this is a prompt rule, not a code check. The comparison records say per arm what
  changed and what was held fixed.
- **Proposed tests.** Each proposed test must vary the element the question names and give a decision
  rule on the primary metric with the secondary limit. When the question prices a test, code computes:
  - the estimated cost: per-arm price × number of arms (or the total price), plus one-time fees;
  - the budget left after the rollout;
  - `fits_budget`;
  - `fits_deadline`, only when a result date is stated.
- **Fixed blocks.** Some requests allow at most one complete booking at its signed price. For these,
  code:
  1. takes the price from the active ad limit;
  2. projects outcomes as rounded-down (price × historical outcomes ÷ historical spend);
  3. values the objective on that projection (status `projected`);
  4. books the single best block, or nothing if no projected net value is positive.

## Creatives and videos

- `inspect_creative` sends the ad's image or video to a multimodal model. The model describes the
  format, a timeline of scenes with on-screen text, people, objects, CTA timing and when the product
  first appears.
- The description is cached locally in `cache/creative/<ad_id>.json`, so each ad is inspected once
  across all cases. The cache is not part of this archive and is rebuilt on the first run.
- Timestamps in recommendations come from video segment records (`get_video_segments`), measured from
  the start of the video, with the segment ID cited. CTA clicks per 100 playbacks are computed in code.
- Every creative recommendation names an existing ad (or `null` for a brand-new idea) and quotes the
  current line or scene.

## Guard and repair retry

The guard (in `agent.py`) does the following:

- **Allocation changes** from the writer are accepted only if every limit still holds:
  - the scope is eligible and the option is fundable;
  - pair caps, remaining scope caps and the budget are respected;
  - amounts are whole dollars.

  In fixed-block mode the writer cannot change the booking.
- **`decision_metrics`** is built entirely in code from the facts.
- **Test cost fields** are written by code.
- **Evidence references** are filtered to IDs that exist for the case. Code adds the records behind
  every option listed, every eligible scope, funded ads, active ad limits, the analyzed comparisons and
  the creative sources.

One automatic rewrite (the **repair retry**) runs when the answer has a checkable problem:

- a dollar figure that matches no known value;
- no creative entry although the question asks for one;
- a completed comparison not reported;
- a claim about remaining room or caps that contradicts code's room figures;
- a claim that a test fits the budget when `fits_budget` says otherwise, or the reverse;
- a creative "change" identical to the current copy.

The rewrite is kept only if it has fewer problems. Problems that remain are recorded in the trace.

If the model calls fail, the case falls back to the code-only baseline with a template rationale.
The trace marks it `"fallback": true`.

## Models

All calls use the free tier of the Gemini API (Google AI Studio). Lists and per-model limits are in
`model_config.json` and can be overridden in `.env` (`PLAN_MODELS`, `WRITE_MODELS`, `MEDIA_MODELS`).

| Phase | Models, in order | Why |
|---|---|---|
| plan | gemma-4-31b-it, then gemini-3.1-flash-lite | gemma's daily limit (14,400 requests) covers one plan call per case, and it extracts numbers reliably |
| write | gemini-3.5-flash-lite, then gemini-3.1-flash-lite, then gemma-4-31b-it | the longest prompts (about 5–8K tokens) and strict JSON; 500 requests/day each |
| media | gemini-3.8-flash, gemini-3.6-flash, gemini-3.7-flash, then gemini-3.5-flash-lite | multimodal; 20 requests/day each, so descriptions are cached per ad |

`llm.py` handles the free-tier limits:

- **Pacing.** Requests per minute and tokens per minute are paced per model, shared across worker
  threads.
- **Daily quotas.** Requests are counted per Pacific day from `cache/usage.jsonl`. A daily 429 marks
  the model as used up until the reset and moves to the next model. A per-minute 429 waits and retries.
- **Overload.** Two consecutive 503/504 errors or timeouts move the call to the next model.
- **Settings.** Temperature is 0 and JSON output mode is used where the model supports it.

## Setup

Requires Python 3.10 or newer.

```
python -m venv .venv
.venv\Scripts\activate          (Windows)   or   source .venv/bin/activate   (macOS/Linux)
pip install -r code/requirements.txt
copy code\.env.example .env     (Windows)   or   cp code/.env.example .env   (macOS/Linux)
```

Then put your key in `.env` at the checkout root: `GEMINI_API_KEY=...`. `llm_check.py` sends one test
prompt to confirm the key works.

## Reproduce output.csv

Reproducing the file makes real model calls, so it needs a Gemini API key. A free-tier key from
Google AI Studio is enough. Put it in `.env` as described in Setup, then run this from the checkout
root:

```
python code/main.py
```

This reads `dataset/marketing_requests.csv` and writes `output.csv` at the checkout root. It also
saves a result and a trace per case, and checks the output's format. Useful options:

- `--workers N` (default 4)
- `--cases case_1 case_2`
- `--force` to rerun saved cases
- `--cache-only` to never send a request
- `--no-llm` to produce the code-only baseline

A stopped run resumes where it left off: cases with a saved result are skipped.

### The cache is local only; the traces document every case

- **Local cache.** As it runs, the agent saves every successful model answer in `code/cache/llm/`,
  keyed by model, prompt and media, and image/video descriptions in `code/cache/creative/`. Before
  sending a request, a call looks for a cached answer from every model in its list, so rerunning a
  case on the same machine returns the same answers without new calls. `--cache-only` makes no
  requests at all, and a case whose prompt is not cached falls back to the code-only baseline.
- **Not shipped.** Following the submission rules, `code/cache/` is not in this archive. A fresh
  checkout starts with an empty cache, so a rerun makes new calls. Because free-tier models can
  answer differently, or fall back to another model (see Nondeterminism), the wording of a rerun's
  rationales and tests may differ from the submitted file. Allocations and metrics are computed in
  code and change only if a model reads a different number from the question.
- **Traces.** `traces/<case_id>.json` documents each of the 500 scored cases:
  - every tool call with its arguments and result count;
  - the plan step's output and the values code took from it;
  - each model call: model, tokens, cache hit or real request, and models skipped with the reason;
  - guard decisions, repair-retry problems and any fallback.

  The evaluator reads these traces, so the submitted rows can be checked without rerunning anything.
- **The submitted run.** `evaluation/usage_report.md` shows which runs produced the submitted file.

## Evaluator

Run these from the checkout root. `evaluation/main.py` and `usage_report.py` read the local
`code/cache/` (judge results, request log), which is not shipped; the submitted `evaluation.md` and
`usage_report.md` were written from the original run's cache.

| Command | What it does |
|---|---|
| `python code/evaluation/main.py` | runs every check on `output.csv` and `traces/` and writes `evaluation/evaluation.md` (summary plus one verdict per case) |
| `python code/evaluation/judge.py --n 40` | LLM judge (gemma-4-31b-it) on 40 random cases (seed 7): are the rationale and creative advice faithful to the cited records? 1–5 plus one sentence; results cached locally |
| `python code/evaluation/test_evaluator.py` | mutation test: breaks five official sample rows (overspend, ineligible scope, future-dated evidence, wrong cost per outcome, fake comparison ID) and requires a FAIL for each |
| `python code/evaluation/usage_report.py --since <UTC time>` | real API calls and cache hits shown separately, tokens per model and phase, average per request, cost; writes `evaluation/usage_report.md` |

The checks in `evaluation/checks.py` reload the SQLite data themselves and do not import `facts.py`,
so they are a second opinion rather than a replay of the agent. From the trace they read only:

- which tools were called;
- the values the plan step took from the question (unit values, minimum outcomes, test prices,
  booking mode).

They check three groups:

- **Evidence:**
  - the brief, scopes, deliveries and reports were retrieved at `as_of`;
  - every cited ID exists and belongs to the case (or is a peer benchmark);
  - nothing cited is dated after `as_of` unless it is marked pending;
  - the brief names the campaign.
- **Reasoning:**
  - every decision metric is recomputed from raw reports: values, statuses, `meets_limit` with the
    request's operator, and projections for fixed blocks;
  - analyzed comparisons use real comparison and arm IDs, and completed ones that were left out are
    flagged;
  - proposed tests have arms, `varied`, `held_fixed` and a decision rule;
  - test cost fields add up;
  - dollar figures in the prose match a recomputed fact (this check warns only).
- **Decision:**
  - allocations are in eligible scopes of the case with campaign ads;
  - caps, shared scope caps and active ad limits are respected, and complete blocks are booked when
    the question requires them;
  - amounts are whole dollars, and allocations plus unallocated equal the budget;
  - funded options have a confirmed (or projected) primary and meet the secondary limit;
  - funded options have the minimum number of outcomes;
  - the JSON fields match the published contract.

A case is FAIL if any check fails and WARN if any check warns. Run on the official worked samples,
the checks raise no hard failures.

## Nondeterminism

- **503 errors and fallbacks.** Free-tier models often return 503 or 504 under load, and daily quotas
  run out. A call then moves to the next model, which can phrase things differently or extract a
  different number. If every model fails, the case falls back to the code-only baseline. The trace
  records which model answered each call and which were skipped.
- **Temperature 0** reduces variation, but the free-tier models do not guarantee identical output
  for an identical prompt.
- **The local cache** removes this variation for reruns of the same code on the same machine,
  because cached answers are reused first. It is not shipped, so a fresh checkout does not get this.
- **Code is deterministic.** Allocations, metrics and test maths depend only on the data and on the
  plan's extracted numbers.

## Known limitations

- **Plan extraction.** Numbers stated only in the question or in signed ad-limit terms (unit values,
  fees, booking mode) come from the plan model. Code cannot detect an extraction it got wrong, apart
  from a dollar figure in the prose that matches nothing known.
- **Projected status.** For fixed-block requests, `decision_metrics` reports projected values with
  status `projected`. That is our reading of the output contract; there is no worked sample of this
  kind of request.
- **Claim checks** use phrase patterns. They catch common contradictions about room, caps and test
  budgets, not every wrong sentence.
- **Image and video descriptions** come from a model and are cached once per ad. A wrong description
  carries into every case that uses that ad.
- **Free-tier limits.** A full 500-case run needs more than one day of free-tier quota. Runs resume,
  but cases answered near a quota boundary are more likely to use fallback models.

## Cost

$0. Every request used the free tier. `evaluation/usage_report.md` lists real API calls, cache hits
and tokens per model.

Per-model prices in `model_config.json` (`prices_usd_per_1m_tokens`) are left empty because they are
not verified, so no paid-tier equivalent is claimed. Fill them in from the provider's pricing page to
compute one.

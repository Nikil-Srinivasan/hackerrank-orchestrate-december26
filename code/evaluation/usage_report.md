# Usage report

Run covered: the 500 requests in `dataset/marketing_requests.csv`; usage entries from `code/cache/usage.jsonl` with phase in ['media', 'plan', 'write'], timestamps 2026-12-12T17:39:13Z to 2026-12-13T08:32:37Z (UTC).
Run IDs: 20261212T180857Z-marketing_requests, 20261213T080500Z-marketing_requests, 20261213T083212Z-marketing_requests; 363 entries predate run tagging.

> **Note.** This window covers every agent request made for the submitted rows, so it overstates what the final 500 rows needed. It also counts failed attempts: 487 requests that got a 503/504 or timed out, plus 11 rate-limit (429) rejections, before the call moved to another model. It includes the first, superseded attempts of the 46 cases rerun on 2026-12-13 (run 20261213T080500Z) after fixes and quota fallbacks, and about 30 gemma plan calls from a plan-step test made on 2026-12-13 before that rerun. Cache hits cost nothing and are listed separately. The judge phase is excluded.

## Totals

- Real API requests sent: **1782**. Answered: 1282. Rejected or failed: 500 (429: 11, 5xx/timeout: 487, invalid JSON: 2, other: 0).
- Tokens on real requests: input **4,011,848**, output **503,933**, thinking **414,033**; total 4,929,814.
- Average per request in the run (500 requests): **9,860 tokens** (input 8,024, output 1,008, thinking 828) and 2.56 answered API calls. 500 of 500 requests made at least one real API call; the rest were answered from the cache.
- Cache hits (no request sent, listed separately below): **37**.
- Cost actually paid: **$0.00**, because every request used the free tier.
- Paid-tier equivalent: **not computed**. The per-model prices in `code/model_config.json` (`prices_usd_per_1m_tokens`) are unverified placeholders (null). Fill them in from the provider's pricing page to get this figure.

## Real API calls by provider and model

| provider | model | phases | answered | 429 | 5xx/timeout | invalid JSON | other errors | input tokens | output tokens | thinking tokens | paid-tier equivalent |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Google Gemini API (free tier) | gemini-3.1-flash-lite | plan, write | 483 | 1 | 2 | 0 | 0 | 1,785,815 | 212,753 | 0 | price not set |
| Google Gemini API (free tier) | gemma-4-31b-it | plan, write | 424 | 8 | 475 | 0 | 0 | 700,019 | 74,699 | 400,267 | price not set |
| Google Gemini API (free tier) | gemini-3.5-flash-lite | media, write | 354 | 1 | 7 | 2 | 0 | 1,492,116 | 206,909 | 0 | price not set |
| Google Gemini API (free tier) | gemini-3.6-flash | media | 17 | 0 | 1 | 0 | 0 | 25,337 | 6,772 | 12,953 | price not set |
| Google Gemini API (free tier) | gemini-3.8-flash | media | 4 | 0 | 0 | 0 | 0 | 8,561 | 2,800 | 813 | price not set |
| Google Gemini API (free tier) | gemini-3.7-flash | media | 0 | 1 | 2 | 0 | 0 | 0 | 0 | 0 | price not set |
| **total** | | | 1282 | 11 | 487 | 2 | 0 | 4,011,848 | 503,933 | 414,033 | n/a |

## Real API calls by phase

| phase | answered | input tokens | output tokens | thinking tokens | cache hits |
|---|---|---|---|---|---|
| media | 89 | 147,848 | 44,652 | 13,766 | 9 |
| plan | 547 | 836,775 | 92,229 | 374,888 | 24 |
| write | 646 | 3,027,225 | 367,052 | 25,379 | 4 |

## Cached calls (not sent to the provider, $0)

These are earlier answers to identical prompts, read back from `code/cache/llm/`. The token columns show what the original request used.

| model | cache hits | input tokens | output tokens | thinking tokens |
|---|---|---|---|---|
| gemma-4-31b-it | 19 | 34,185 | 3,064 | 18,897 |
| gemini-3.5-flash-lite | 11 | 30,071 | 5,821 | 0 |
| gemini-3.1-flash-lite | 5 | 7,677 | 1,146 | 0 |
| gemini-3.6-flash | 2 | 6,399 | 1,415 | 1,805 |

## Notes

- Token counts are the provider's own usage metadata for each answered request. Failed requests (429, 5xx) are logged with 0 tokens.
- 429 rejections do not count toward the daily request quota. 5xx failures are counted locally, as a cautious choice.
- The evaluator's optional LLM judge (phase `judge`) is not part of the agent run and is excluded here.
- Prices: free tier, so $0 was paid. No paid-tier price is assumed unless it is filled in `code/model_config.json`.

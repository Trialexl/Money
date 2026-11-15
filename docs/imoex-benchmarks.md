# Native IMOEX benchmarks

The backend stores ordinary IMOEX daily closes in index points, independently of
investable instruments, portfolios, operations and FX. Hermes can apply its
rebalancing policy to the aggregate outside the backend. This change contains no
portfolio policy, target-allocation updates or trade execution.

`get_market_range_summary` and existing instrument pricing routes retain their
USD behavior. Do not use those USD fields for IMOEX.

## Storage and migrations

- `0013_benchmark_daily_history` creates `MarketBenchmark`, `BenchmarkSnapshot`,
  `BenchmarkTradingSession` and `BenchmarkCoverage`.
- `0014_seed_imoex_benchmark` seeds active `IMOEX`, provider `moex`, engine `stock`,
  market `index`, board `SNDX`, native unit `points`. Its `get_or_create` operation
  can be repeated and preserves existing metadata; reversal does not delete data.
- A unique `(benchmark, trade_date)` constraint provides the daily-close index.
  `(benchmark, captured_at)` has a separate index. Idempotency keys are globally
  unique: `moex:IMOEX:YYYY-MM-DD`. Values use `DecimalField(32, 12)`.
- `trade_date` is the date returned by MOEX. For daily closes, `captured_at` is
  normalized to that date's UTC end (`23:59:59.999999Z`), **not an exchange-reported
  tick timestamp**. `created_at`/`updated_at` record actual ingestion times.

## Official ISS source and coverage

The implementation extends `MoexPriceProvider`, reusing its HTTPX transport,
proxy, User-Agent, timeouts, retry count and exponential backoff. Benchmark JSON
numbers are decoded directly as Decimal. Failed-request logs contain symbol,
attempt count and exception type, without transport exception text or proxy URLs.

The official endpoint was probed on 2026-11-15:

[IMOEX daily history](https://iss.moex.com/iss/history/engines/stock/markets/index/boards/SNDX/securities/IMOEX.json?from=2026-01-01&till=2026-01-12&iss.meta=off&history.columns=TRADEDATE%2CCLOSE)
returned columns `TRADEDATE,CLOSE`, with dates January 5, 6, 8, 9 and 12.
There were no rows for the January 7 holiday or weekend January 10–11.
The response also includes `history.cursor` with `INDEX,TOTAL,PAGESIZE`.
The real year-long backfill required pages starting at 0, 100 and 200.

[ISS dates](https://iss.moex.com/iss/history/engines/stock/markets/index/boards/SNDX/securities/IMOEX/dates.json?iss.meta=off)
returned only availability bounds (`1997-09-22` to `2026-11-13`), not a session
calendar. Therefore expected sessions are persisted independently from every
fully paginated official history response. A row with null/non-positive CLOSE
still establishes an expected session, but creates no snapshot. Holidays and
weekends without ISS rows are not missing sessions; special weekend sessions,
if returned by ISS, are counted.

Each successful ingestion records an inclusive verified calendar interval.
The read aggregate requires those intervals to cover the entire requested
period before reporting expected/missing counts. Otherwise both counts are
`null`, `coverage_complete=false`, and `detail` explains the uncertainty.
It never substitutes a Monday–Friday calendar, zero missing days, or another
data provider. Overlapping/adjacent calendar intervals are combined at read time.

Current and future UTC dates are excluded from ingestion, even if ISS publishes
a value during the session. This deliberately delays eligibility until the next
UTC day. A request ending today can consequently return valid prices and
`found=true` with unverified coverage, even on a weekend. A request ending on
the last verified date can report complete coverage. This conservative contract
avoids labelling an incomplete session as a completed close or inventing a
holiday calendar. Hermes should inspect coverage before treating data as complete.

MOEX may revise historic closes. A repeated backfill updates corrections, leaves
unchanged rows untouched and never deletes valid closes because a later response
contains null CLOSE. All pages are validated before writing; writes are atomic
and concurrent PostgreSQL ingestions lock the benchmark row. Coverage is as
complete as official ISS history: the system cannot detect an entire session
omitted by MOEX itself. SQLite verification is not a substitute for a PostgreSQL
concurrency test; production NUMERIC storage preserves Decimal exactly.

## REST and MCP contracts

| Method | REST route | MCP tool | MCP scope |
| --- | --- | --- | --- |
| GET | `/api/v1/investment/benchmarks/range-summary/` | `get_benchmark_range_summary` | `frontmoney.read` |
| POST | `/api/v1/investment/benchmarks/refresh/` | `refresh_benchmark_data` | `frontmoney.write` |
| POST | `/api/v1/investment/benchmarks/backfill/` | `backfill_benchmark_data` | `frontmoney.write` |

REST requires authentication and also enforces delegated MCP JWT scopes.
The MCP summary is read-only, non-destructive and idempotent. The ingestion tools
use the same destructive/write annotations as existing market-data tools.
The summary only reads stored tables; it never triggers a provider or a write.

Example MCP input schema (the discovered full schemas are saved beside this doc):

```json
{
  "type": "object",
  "properties": {
    "benchmark_code": {"type": "string"},
    "date_from": {"type": "string"},
    "date_to": {"type": "string"}
  },
  "required": ["benchmark_code", "date_from", "date_to"]
}
```

`date_from` and `date_to` accept inclusive ISO dates or timezone-aware ISO
datetimes. Datetimes become **UTC calendar dates**, including the whole day.
Naive datetimes, invalid dates and reversed UTC date ranges return HTTP 400.
Benchmark codes are case-normalized. Unknown benchmarks and empty periods return
HTTP 200 with `found=false`, null values and an explanatory `detail`.

Min/max/latest values are Decimal strings in native points. Tied extrema use the
earliest `captured_at`; latest uses descending `captured_at`, then trade date/PK.
All percentages use Decimal, round-half-even and two fractional digits:

- Drawdown: `(latest - max) / max * 100`.
- Rise: `(latest - min) / min * 100`.
- Position: `(latest - min) / (max - min) * 100`.

For a constant series drawdown/rise are `"0.00"` and position is null.
No per-snapshot queries or rows are returned; a complete aggregate needs six
database queries, independent of the number of snapshots.

## Refresh scheduling

The separate `investment.benchmark_refresh` job runs at 06:00 in Django's
configured timezone (currently UTC; 09:00 Moscow), after the preceding MOEX
session. Its failures cannot prevent the separate crypto/security/FX jobs.
Provider retries log the benchmark symbol and each attempt; job retries use
the existing scheduler infrastructure.

The first refresh bootstraps 366 completed calendar dates. Later refreshes
recheck at least 15 recent calendar dates for corrections, and catch up from
the last stored close after outages. Explicit backfill can fill older history.
Each provider response is fully read before a transaction starts.

## Verification on 2026-11-15

All execution used local test databases; no production deployment or database
connection was performed. The reproducible live verifier forces `lk.test_settings`
and creates a new SQLite database under `/private/tmp` before Django starts:

```sh
cd moneybackend
.venv/bin/python scripts/verify_imoex_benchmark.py --today 2026-11-15
```

It calls the actual registered MCP tool through a local REST executor and
validates the structured output. It does not claim an HTTP OAuth MCP transport
test against a deployed server. During all summary calls both provider HTTP
entry points are blocked and SQL is checked to contain only SELECTs.

| Check | Real result |
| --- | --- |
| Initial TDD run | RED: missing benchmark model/tool contracts |
| Additional TDD runs | RED: first-refresh year bootstrap, malformed ISS columns |
| Focused `investments.test_benchmarks mcp_gateway.tests.test_benchmarks` | 23 tests passed, 0.144 s |
| Complete `investments mcp_gateway ops` suites after refactoring | 169 tests passed, 3.257 s |
| `makemigrations --check --dry-run --settings=lk.test_settings` | No changes detected |
| `check --settings=lk.test_settings` | No issues |
| Real backfill, 2025-11-14 through 2026-11-14 (366 inclusive dates) | 253 closes, 3 ISS pages, 709.38 ms |
| Repeated real backfill | 0 created/updated; 253 unchanged, 587.70 ms |
| Local MCP read latency, 21 samples | Median 2.42 ms; min 2.16 ms; cold max 137.49 ms |
| Structured/REST payload for requested year | 770 bytes |
| Maximum SQL query count | 6 |
| Summary external provider requests / writes | 0 / 0 |

Tests cover migration seed idempotence; unique benchmark/day/key constraints;
native points; ISS schema/pagination/null CLOSE; 429/5xx/timeout retries;
transport settings; no source fallback; repeated backfill/corrections/failures;
weekends/holidays/missing sessions/inclusive bounds; extrema/ties/latest;
percentages/constant series/empty/invalid periods; calendar interval gaps;
read-only bounded queries; REST authentication and delegated scopes; MCP schema,
structured output, read/write scopes; scheduler isolation. Existing crypto,
MOEX stock/bond/fund, USD market-range and portfolio tests passed unchanged.
The suite still emits pre-existing Starlette deprecation and OpenAPI currency
enum naming warnings.

The actual call was:

```text
get_benchmark_range_summary(benchmark_code="IMOEX", date_from="2025-11-15", date_to="2026-11-15")
```

Its complete response and timing report are in `imoex-benchmark-verification.json`.
The response contains min `1958.430000000000`, max `2888.680000000000`, latest
`2511.100000000000` points, latest trade date `2026-11-13`, drawdown `-13.07`,
rise `28.22`, range position `59.41`, and 252 observations. Current-day calendar
coverage is explicitly unknown. The same start with end `2026-11-14` reports
252 expected sessions, zero missing sessions and `coverage_complete=true`,
including both bounding weekends without counting them as missing.

## Changed files

- `moneybackend/investments/models.py`: independent benchmark storage.
- `moneybackend/investments/migrations/0013_benchmark_daily_history.py` and
  `0014_seed_imoex_benchmark.py`: schema and non-destructive seed.
- `moneybackend/investments/benchmark_provider.py`: paginated ISS history.
- `moneybackend/investments/price_providers.py`: configurable Decimal JSON decoder
  and sanitized retry logs; existing price behavior is retained.
- `moneybackend/investments/benchmarks.py`: backfill/refresh/calendar/aggregate.
- `moneybackend/investments/benchmark_views.py` and `api_urls.py`: REST contracts.
- `moneybackend/mcp_gateway/domain_tools.py` and `schemas.py`: MCP proxy tools.
- `moneybackend/ops/scheduler.py`: independent benchmark job.
- `moneybackend/investments/test_benchmarks.py` and
  `moneybackend/mcp_gateway/tests/test_benchmarks.py`: new TDD coverage.
- `moneybackend/scripts/verify_imoex_benchmark.py`: isolated real-data verification.
- This document, `imoex-benchmark-verification.json` and
  `mcp-benchmark-{input,output}.schema.json`: review artifacts.

Production deployment remains a separate, explicitly authorized action and must
use `/opt/money/update-server.sh`, followed by container health, public
`/api/v1/health/`, MCP discovery and a real deployed summary call.

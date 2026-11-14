# Saved market range summary

`get_market_range_summary` is a read-only MCP tool requiring **only
`frontmoney.read`**. It aggregates existing `InstrumentPriceSnapshot` records.
It never contacts price providers, performs backfill, rebuilds portfolios, or
changes financial data. `list_market_data` and its contract remain unchanged.

The extrema are the minimum and maximum **saved snapshot `price_usd` values**,
not exchange candle intraday highs/lows. Missing dates are reported, never filled.

## Input

All three parameters are required:

```json
{
  "instrument_id": "11111111-1111-1111-1111-111111111111",
  "date_from": "2025-11-14",
  "date_to": "2026-11-14"
}
```

- `instrument_id`: UUID of an existing instrument.
- `date_from` / `date_to`: ISO `YYYY-MM-DD` or ISO datetime **with timezone**.
  Dates mean complete UTC days, from `00:00:00` through `23:59:59.999999`.
  Datetimes mean exact inclusive instants and are normalized to UTC in the reply.
  Naive datetimes, missing inputs, invalid dates/UUIDs, and reversed periods are
  rejected. Both boundaries are inclusive, including mixed date/datetime inputs.

The discovery schema is checked into
[mcp-market-range-input.schema.json](mcp-market-range-input.schema.json).

## Output

The following is an **illustrative fixture**, not a production BTC observation:

```json
{
  "instrument_id": "11111111-1111-1111-1111-111111111111",
  "instrument_ticker": "BTC",
  "period_from": "2026-01-01",
  "period_to": "2026-01-03",
  "min_price_usd": "50.00000000",
  "min_price_at": "2026-01-01T00:00:00Z",
  "max_price_usd": "100.00000000",
  "max_price_at": "2026-01-02T12:00:00Z",
  "latest_price_usd": "75.00000000",
  "latest_price_at": "2026-01-03T23:59:59.999999Z",
  "drawdown_from_max_percent": "-25.00",
  "rise_from_min_percent": "50.00",
  "range_position_percent": "50.00",
  "point_count": 3,
  "unique_dates": 3,
  "first_available_date": "2026-01-01",
  "last_available_date": "2026-01-03",
  "missing_dates_count": 0,
  "coverage_complete": true,
  "found": true,
  "detail": null
}
```

The complete MCP output schema is
[mcp-market-range-output.schema.json](mcp-market-range-output.schema.json).
There is no array of underlying snapshots in the response.

| Field | Meaning |
| --- | --- |
| `min_price_usd`, `max_price_usd` | Database extrema, decimal strings with the model's eight fractional digits |
| `min_price_at`, `max_price_at` | Earliest `captured_at` among tied extrema, in UTC |
| `latest_price_usd`, `latest_price_at` | Snapshot at the greatest `captured_at` **inside this period**; timestamp ties prefer greatest `created_at`, then greatest UUID |
| `drawdown_from_max_percent` | `(latest / max - 1) * 100`, non-positive |
| `rise_from_min_percent` | `(latest / min - 1) * 100` |
| `range_position_percent` | `(latest - min) / (max - min) * 100`; `null` for a constant range |
| `point_count` | Number of saved snapshots, including multiple snapshots per date |
| `unique_dates` | Count of distinct UTC calendar dates of the selected snapshots |
| `first_available_date`, `last_available_date` | First and last UTC dates observed **inside this period**, not the instrument's entire history |
| `missing_dates_count` | Inclusive UTC calendar dates from `date_from` to `date_to`, minus `unique_dates` |
| `coverage_complete` | True only if every UTC calendar date in the period has at least one selected snapshot |
| `found`, `detail` | Explicit empty-result status; successful non-empty replies have `found: true`, `detail: null` |

Percentages use `Decimal`, rounded to two places with `ROUND_HALF_EVEN`.
If a denominator is zero the corresponding percentage is `null`. A single
positive point has zero drawdown/rise and `range_position_percent: null`.

For datetime periods, coverage counts all UTC dates touched by the inclusive
interval; only snapshots inside the exact requested instants count. No trading
calendar is assumed, including for non-crypto instruments.

For `2025-11-14` through `2026-11-14`, inclusive, there are **366** calendar dates.
If only `2026-01-01` through `2026-11-14` have daily observations, there are
318 unique dates and 48 missing dates. Multiple snapshots on one date do not
increase coverage. Partial data still returns the aggregate.

An existing instrument with no snapshots in the period returns HTTP 200 through
the internal API, `found: false`, an explanatory `detail`, null prices/timestamps/
percentages/available dates, `point_count: 0`, `unique_dates: 0`, the full number
of missing dates, and `coverage_complete: false`. No prices are invented.
An unknown instrument returns 404; invalid inputs return 400. MCP propagates
these errors using the existing tool-error convention.

## Implementation and index

Internal route: `GET /api/v1/investment/prices/range-summary/`. The normal
authentication and delegated MCP OAuth proxy apply. Other HTTP methods are not
supported by this action.

Four fixed SQL queries for a non-empty period:

1. Resolve the instrument's UUID and ticker.
2. Aggregate price min/max, point count, distinct UTC-date count, and first/last
   timestamps in the database.
3. Aggregate earliest timestamps for the two tied extrema in the database.
4. Select only the latest price value, using the already obtained last timestamp.

The empty-result path uses two queries. Query count does not grow with snapshot
count. Bounds filter `captured_at` directly so the composite index can be used.

No migration or index was added. The existing
`investments_instrum_b14bbd_idx` on `(instrument_id, captured_at DESC)` is declared
in `investments/models.py` and migration
`0002_instrumentpricesnapshot_and_more.py`. The test-database query plan confirms
its use for both range scans and the last-timestamp lookup. PostgreSQL production
plans must be verified during rollout; no production DB was queried for this work.

## Verification and strategy integration

```bash
cd moneybackend
python manage.py test investments.test_market_range mcp_gateway.tests.test_market_range --settings=lk.test_settings
MARKET_RANGE_BENCHMARK=1 python manage.py test investments.test_market_range.MarketRangeBenchmarkTests.test_annual_payload_queries_and_plan --settings=lk.test_settings
```

The benchmark creates its fixture only in the isolated Django test database.
Never run a fixture loader against production. See
[market-range-validation.md](market-range-validation.md) for measured results.

The external rebalance strategy should discover `get_market_range_summary` and
use it for the range analysis. Retain `list_market_data(kind="price", ...)` only
when discovery shows that the new tool is unavailable on an older server.
Do not fall back for validation/authentication errors or `found: false`: these
are meaningful results, not a missing tool. No strategy script is stored in this
repository, so its call site has not been changed.

Deployment is separate and must use the normal `/opt/money/update-server.sh`
after passing checks and publishing the tested backend image. Verify public
health, OAuth MCP discovery (including output schema and read-only annotations),
and a real authorized BTC call after rollout. This change has not been deployed.

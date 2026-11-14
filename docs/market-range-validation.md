# Market range validation — 2026-11-14

## Scope and result

Implemented `get_market_range_summary`, a separate read-only MCP tool backed by
an authenticated GET action. Existing `list_market_data` behavior is unchanged.
No migration or new index: migration `0002_instrumentpricesnapshot_and_more`
already adds `(instrument_id, captured_at DESC)`, and the local query plan uses it.

**No production deploy was performed.** The user declined further SSH work.
Production PostgreSQL plans, public health, live MCP discovery, and a real BTC
response have therefore not been verified. No production financial records,
positions, targets, or snapshots were read or modified by this implementation.
The external strategy script is absent from this repository and was not changed.

## Tests

TDD: first added tests and ran them against the unchanged implementation.
The first run failed on the missing route/tool (15 tests; failures and errors).
After implementation and refactoring, the full backend suite passed:
**312 tests**, including **17 new tests**. No frontend files changed.

New coverage includes complete and partial periods, distinct UTC dates with
multiple snapshots/day, tied extrema timestamps, most recent price, Decimal
percentages/eight-place prices, constant/single-point/empty ranges, date/UUID/
required-field validation, aware datetimes, inclusive boundaries, active-timezone
independence, authentication, SELECT-only SQL, forbidden writes, fixed query
budget, read-scope-only proxy access, actual MCP discovery/output conversion,
response size, and both API/MCP `list_market_data` compatibility.

Other checks: Django system check passed; `makemigrations --check --dry-run`
reported no changes; OpenAPI generation/validation reported zero errors and
two existing enum-naming warnings (`PriceCurrencyEnum`, `BaseCurrencyEnum`).
Docker was unavailable; tests used the existing local Python 3.13 environment,
Django 5.2.16, MCP 1.28.1 and `lk.test_settings` with isolated in-memory SQLite.
PostgreSQL and Docker validation remain rollout work.

## Backend benchmark

Same inclusive period on both paths: `2025-11-14`–`2026-11-14`.
Synthetic fixture: 320 snapshots on 318 UTC dates; 48 missing calendar dates.
Timings include backend routing, queries and JSON rendering, exclude HTTP/TLS
and MCP transport. One warmup, 15 measured iterations, alternating path order.
Do not compare these absolute local times directly to the production 1.05 s.

| Path | Median backend time | Serialized response | SQL queries |
| --- | ---: | ---: | ---: |
| Existing `list_market_data` API path | 16.826 ms | 121,601 bytes | 1 |
| New `get_market_range_summary` API path | 2.831 ms | 641 bytes | 4 |

The aggregate payload is approximately **190 times smaller** (99.47% less) and
the local backend path approximately **5.9 times faster**. It is well below
5 KB. The MCP response with text and structured content is also asserted below
5 KB in the end-to-end test. SQL count is fixed at four, including instrument
resolution, at one point and at 320 points; no N+1 queries.

Raw measurements and query plans:
[market-range-benchmark.json](market-range-benchmark.json).
Actual serialized backend response from this **synthetic** benchmark:
[market-range-fixture-response.json](market-range-fixture-response.json).
This is not a real production BTC response.

The range aggregate and extrema timestamp queries use the existing index with
both `instrument_id` and `captured_at` bounds. The latest-price lookup uses
`instrument_id` and the exact last `captured_at`. SQLite uses a temporary B-tree
for distinct-date counting and timestamp-tie ordering; no new index is justified
by this small bounded workload. PostgreSQL plans must be checked separately.

Reproduce:

```bash
cd moneybackend
MARKET_RANGE_BENCHMARK=1 python manage.py test --settings=lk.test_settings --noinput
```

## Changed files

- `moneybackend/investments/market_range.py`: database aggregation and Decimal calculations.
- `moneybackend/investments/serializers.py`: input validation and response serialization.
- `moneybackend/investments/views.py`: authenticated read-only API action and OpenAPI contract.
- `moneybackend/investments/test_market_range.py`: API, MCP integration and benchmark tests.
- `moneybackend/mcp_gateway/domain_tools.py`: new read-only MCP tool.
- `moneybackend/mcp_gateway/schemas.py`: typed MCP output schema.
- `moneybackend/mcp_gateway/tests/test_market_range.py`: MCP routing, scopes, schema and compatibility tests.
- `docs/agent-skills.md`, `docs/investment-module.md`: tool documentation links.
- `docs/mcp-market-range.md`: contract, formulas, snapshots/coverage semantics and integration guidance.
- `docs/mcp-market-range-input.schema.json`, `docs/mcp-market-range-output.schema.json`: exported discovery schemas.
- `docs/market-range-validation.md`: this report.
- `docs/market-range-benchmark.json`: benchmark and SQL plans.
- `docs/market-range-fixture-response.json`: explicitly synthetic response example.

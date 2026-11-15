"""Structured MCP output contracts. Monetary values remain decimal strings."""
from typing_extensions import TypedDict
from typing import Literal


class BenchmarkRangeSummary(TypedDict):
    benchmark_code: str
    benchmark_name: str | None
    native_unit: Literal['points']
    period_from: str
    period_to: str
    min_value: str | None
    min_value_at: str | None
    max_value: str | None
    max_value_at: str | None
    latest_value: str | None
    latest_value_at: str | None
    drawdown_from_max_percent: str | None
    rise_from_min_percent: str | None
    range_position_percent: str | None
    point_count: int
    expected_trading_days_count: int | None
    missing_trading_days_count: int | None
    first_available_date: str | None
    last_available_date: str | None
    coverage_complete: bool
    found: bool
    detail: str | None


class MarketRangeSummary(TypedDict):
    instrument_id: str
    instrument_ticker: str
    period_from: str
    period_to: str
    min_price_usd: str | None
    min_price_at: str | None
    max_price_usd: str | None
    max_price_at: str | None
    latest_price_usd: str | None
    latest_price_at: str | None
    drawdown_from_max_percent: str | None
    rise_from_min_percent: str | None
    range_position_percent: str | None
    point_count: int
    unique_dates: int
    first_available_date: str | None
    last_available_date: str | None
    missing_dates_count: int
    coverage_complete: bool
    found: bool
    detail: str | None

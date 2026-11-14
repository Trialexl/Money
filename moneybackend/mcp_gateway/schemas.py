"""Structured MCP output contracts. Monetary values remain decimal strings."""
from typing_extensions import TypedDict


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

"""Native MOEX daily benchmark history using the existing ISS transport."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlencode

from .price_providers import MoexPriceProvider, PriceProviderError


@dataclass(frozen=True)
class BenchmarkHistory:
    sessions: set[date]
    closes: dict[date, Decimal]


class MoexBenchmarkProvider(MoexPriceProvider):
    json_loads_kwargs = {'parse_float': Decimal}

    def get_daily_history(self, benchmark, date_from, date_to):
        if date_from > date_to:
            raise PriceProviderError('Invalid benchmark history range.')
        path = '/'.join(quote(part, safe='') for part in [
            benchmark.engine, 'markets', benchmark.market, 'boards', benchmark.board,
            'securities', benchmark.code,
        ])
        sessions, closes = set(), {}
        start, expected_total = 0, None
        while True:
            query = urlencode({'from': date_from.isoformat(), 'till': date_to.isoformat(),
                               'iss.meta': 'off', 'iss.only': 'history,history.cursor',
                               'history.columns': 'TRADEDATE,CLOSE', 'start': start})
            payload = self._read_json(f'{self.base_url}/history/engines/{path}.json?{query}', benchmark.code)
            if not isinstance(payload, dict):
                raise PriceProviderError('MOEX benchmark history is not an ISS object.')
            table = payload.get('history')
            if (not isinstance(table, dict)
                    or not isinstance(table.get('columns'), list)
                    or not {'TRADEDATE', 'CLOSE'}.issubset(table['columns'])
                    or not isinstance(table.get('data'), list)):
                raise PriceProviderError('MOEX benchmark history columns/data are missing.')
            rows = self._table_rows(table)
            cursors = self._table_rows(payload.get('history.cursor'))
            try:
                cursor = cursors[0]
                index, total, size = (int(cursor[k]) for k in ['INDEX', 'TOTAL', 'PAGESIZE'])
            except (IndexError, KeyError, TypeError, ValueError, OverflowError) as exc:
                raise PriceProviderError('MOEX benchmark history cursor is missing or invalid.') from exc
            if (index != start or size <= 0 or total < 0
                    or (expected_total is not None and total != expected_total)
                    or len(rows) != min(size, total - start)):
                raise PriceProviderError('MOEX benchmark history pagination is incomplete or changed; retry the range.')
            expected_total = total
            for row in rows:
                try:
                    trade_date = date.fromisoformat(row['TRADEDATE'])
                except (TypeError, ValueError) as exc:
                    raise PriceProviderError('MOEX returned an invalid benchmark trade date.') from exc
                if not date_from <= trade_date <= date_to or trade_date in sessions:
                    raise PriceProviderError('MOEX returned an out-of-range or duplicate benchmark session.')
                sessions.add(trade_date)
                if row['CLOSE'] is None:
                    continue
                try:
                    value = Decimal(str(row['CLOSE']))
                except (InvalidOperation, TypeError, ValueError) as exc:
                    raise PriceProviderError('MOEX returned an invalid benchmark close.') from exc
                if not value.is_finite() or value <= 0:
                    continue
                closes[trade_date] = value
            start += size
            if start >= total:
                break
        return BenchmarkHistory(sessions=sessions, closes=closes)

import io
import json
from datetime import date, datetime, timezone as utc
from decimal import Decimal
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import httpx
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from investments.models import MarketBenchmark, BenchmarkSnapshot, BenchmarkTradingSession, BenchmarkCoverage
from investments.benchmarks import backfill_benchmark_data, refresh_benchmark_data, get_benchmark_range_summary
from investments.benchmark_provider import MoexBenchmarkProvider
from investments.price_providers import PriceProviderError
from users.models import CustomUser


def history(rows, index=0, total=None, size=100):
    return {'history': {'columns': ['TRADEDATE', 'CLOSE'], 'data': rows},
            'history.cursor': {'columns': ['INDEX', 'TOTAL', 'PAGESIZE'],
                               'data': [[index, len(rows) if total is None else total, size]]}}


class BenchmarkProviderTests(SimpleTestCase):
    benchmark = Mock(code='IMOEX', engine='stock', market='index', board='SNDX')

    def provider(self, payloads, **kwargs):
        opener = Mock(side_effect=[io.BytesIO(json.dumps(p).encode()) for p in payloads])
        return MoexBenchmarkProvider(opener=opener, sleep=Mock(), random_value=lambda: 0, **kwargs)

    def test_real_iss_columns_pagination_nulls_and_decimal(self):
        provider = self.provider([
            history([['2026-01-05', '2757.09'], ['2026-01-06', None]], total=4, size=2),
            history([['2026-01-08', 0], ['2026-01-09', '2724.85']], index=2, total=4, size=2),
        ])
        result = provider.get_daily_history(self.benchmark, date(2026, 1, 1), date(2026, 1, 12))
        self.assertEqual(result.sessions, {date(2026, 1, d) for d in [5, 6, 8, 9]})
        self.assertEqual(result.closes, {date(2026, 1, 5): Decimal('2757.09'), date(2026, 1, 9): Decimal('2724.85')})
        url = provider.opener.call_args.args[0].full_url
        self.assertIn('/history/engines/stock/markets/index/boards/SNDX/securities/IMOEX.json?', url)
        self.assertIn('start=2', url)
        self.assertIn('history.columns=TRADEDATE%2CCLOSE', url)

    def test_json_numbers_never_pass_through_float(self):
        opener = Mock(return_value=io.BytesIO(b'{"history":{"columns":["TRADEDATE","CLOSE"],"data":[["2026-01-05",2757.123456789012]]},"history.cursor":{"columns":["INDEX","TOTAL","PAGESIZE"],"data":[[0,1,100]]}}'))
        result = MoexBenchmarkProvider(opener=opener).get_daily_history(self.benchmark, date(2026, 1, 5), date(2026, 1, 5))
        self.assertEqual(result.closes[date(2026, 1, 5)], Decimal('2757.123456789012'))

    def test_retries_429_5xx_timeout_and_no_fallback(self):
        for error in [HTTPError('https://iss.moex.com', 429, 'rate', {}, None),
                      HTTPError('https://iss.moex.com', 503, 'down', {}, None), TimeoutError()]:
            with self.subTest(error=type(error).__name__):
                provider = MoexBenchmarkProvider(opener=Mock(side_effect=[error, io.BytesIO(json.dumps(history([])).encode())]), sleep=Mock(), max_attempts=2, random_value=lambda: 0)
                provider.get_daily_history(self.benchmark, date(2026, 1, 1), date(2026, 1, 2))
                self.assertEqual(provider.opener.call_count, 2)
                provider.sleep.assert_called_once_with(provider.backoff_seconds)
        provider = MoexBenchmarkProvider(opener=Mock(side_effect=TimeoutError()), sleep=Mock(), max_attempts=3)
        with self.assertRaises(PriceProviderError), self.assertLogs('investments.price_providers', 'WARNING') as logs:
            provider.get_daily_history(self.benchmark, date(2026, 1, 1), date(2026, 1, 2))
        self.assertIn('symbol=IMOEX attempt=3/3', logs.output[-1])
        self.assertEqual(provider.opener.call_count, 3)

    @override_settings(INVESTMENT_MOEX_CONNECT_TIMEOUT=7, INVESTMENT_MOEX_READ_TIMEOUT=19, INVESTMENT_MOEX_HTTP_PROXY='http://localhost:9000')
    @patch('investments.price_providers.httpx.Client')
    def test_reuses_http_stack_proxy_timeout_user_agent(self, client):
        client.return_value.__enter__.return_value.get.return_value = httpx.Response(200, json=history([]), request=httpx.Request('GET', 'https://iss.moex.com'))
        MoexBenchmarkProvider().get_daily_history(self.benchmark, date(2026, 1, 1), date(2026, 1, 2))
        self.assertEqual(client.call_args.kwargs['proxy'], 'http://localhost:9000')
        self.assertEqual(client.call_args.kwargs['timeout'].connect, 7)
        self.assertEqual(client.call_args.kwargs['timeout'].read, 19)
        self.assertEqual(client.return_value.__enter__.return_value.get.call_args.kwargs['headers']['User-Agent'], 'MoneyInvestmentMoexPriceProvider/1.0')

    def test_malformed_or_truncated_history_fails_explicitly(self):
        for payload in [{}, {'history': {'columns': ['NOPE'], 'data': []}},
                        {'history': {'columns': None, 'data': []}}, history([], total=100)]:
            with self.subTest(payload=payload), self.assertRaises(PriceProviderError):
                self.provider([payload]).get_daily_history(self.benchmark, date(2026, 1, 1), date(2026, 1, 2))


class BenchmarkTests(TestCase):
    url = '/api/v1/investment/benchmarks/range-summary/'

    def setUp(self):
        self.benchmark = MarketBenchmark.objects.get(code='IMOEX')
        self.client = APIClient()
        self.client.force_authenticate(CustomUser.objects.create_user(username='benchmark-reader'))
        self.params = {'benchmark_code': 'IMOEX', 'date_from': '2026-01-01', 'date_to': '2026-01-11'}

    def point(self, day, value, captured_at=None):
        return BenchmarkSnapshot.objects.create(benchmark=self.benchmark, trade_date=date(2026, 1, day),
            value=Decimal(value), captured_at=captured_at or datetime(2026, 1, day, 23, tzinfo=utc.utc),
            idempotency_key=f'moex:IMOEX:2026-01-{day:02}', source='moex')

    def calendar(self, days=(5, 6, 8, 9), start=1, end=11):
        BenchmarkCoverage.objects.create(benchmark=self.benchmark, date_from=date(2026, 1, start), date_to=date(2026, 1, end))
        BenchmarkTradingSession.objects.bulk_create([BenchmarkTradingSession(benchmark=self.benchmark, trade_date=date(2026, 1, d)) for d in days])

    def summary(self, **kwargs):
        return self.client.get(self.url, {**self.params, **kwargs})

    def test_seed_native_points_and_constraints(self):
        self.assertEqual((self.benchmark.provider, self.benchmark.engine, self.benchmark.market, self.benchmark.board, self.benchmark.native_unit, self.benchmark.is_active), ('moex', 'stock', 'index', 'SNDX', 'points', True))
        with self.assertRaises(IntegrityError), transaction.atomic():
            MarketBenchmark.objects.create(code='IMOEX', name='Duplicate')
        self.point(5, '2757.09')
        with self.assertRaises(IntegrityError), transaction.atomic():
            BenchmarkSnapshot.objects.create(benchmark=self.benchmark, trade_date=date(2026, 1, 5), value=1, idempotency_key='other')
        self.assertEqual(BenchmarkSnapshot.objects.get().value, Decimal('2757.09'))
        self.assertFalse(any(f.name in {'instrument', 'price_usd', 'fx_rate_to_usd'} for f in BenchmarkSnapshot._meta.fields))

    def test_summary_decimal_ties_coverage_and_read_only_bounded_queries(self):
        self.calendar()
        for day, value in [(5, '2000'), (6, '3000'), (8, '3000'), (9, '2500')]:
            self.point(day, value)
        with patch('investments.price_providers.MoexPriceProvider._read_json', side_effect=AssertionError('network')), CaptureQueriesContext(connection) as queries:
            response = self.summary()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual([data[k] for k in ['min_value', 'max_value', 'latest_value']], ['2000.000000000000', '3000.000000000000', '2500.000000000000'])
        self.assertEqual(data['max_value_at'], '2026-01-06T23:00:00Z')
        self.assertEqual([data[k] for k in ['drawdown_from_max_percent', 'rise_from_min_percent', 'range_position_percent']], ['-16.67', '25.00', '50.00'])
        self.assertEqual([data[k] for k in ['expected_trading_days_count', 'point_count', 'missing_trading_days_count', 'coverage_complete']], [4, 4, 0, True])
        self.assertLessEqual(len(queries), 7)
        self.assertTrue(all(q['sql'].lstrip().upper().startswith('SELECT') for q in queries))
        self.assertLess(len(response.content), 2000)
        self.assertEqual(data['native_unit'], 'points')

    def test_one_missing_session_holidays_weekends_and_inclusive_boundaries(self):
        self.calendar()
        for day in [5, 6, 9]:
            self.point(day, '2500')
        data = self.summary().json()
        self.assertEqual(data['missing_trading_days_count'], 1)
        self.assertFalse(data['coverage_complete'])
        data = self.summary(date_from='2026-01-05', date_to='2026-01-06').json()
        self.assertEqual(data['expected_trading_days_count'], 2)
        self.assertEqual(data['point_count'], 2)
        self.assertTrue(data['coverage_complete'])

    def test_constant_and_empty_missing_benchmark_unknown_calendar(self):
        self.point(5, '2500')
        data = self.summary().json()
        self.assertEqual(data['drawdown_from_max_percent'], '0.00')
        self.assertEqual(data['rise_from_min_percent'], '0.00')
        self.assertIsNone(data['range_position_percent'])
        self.assertFalse(data['coverage_complete'])
        self.assertIsNone(data['expected_trading_days_count'])
        for params in [{'benchmark_code': 'UNKNOWN'}, {'date_from': '2024-01-01', 'date_to': '2024-01-02'}]:
            data = self.summary(**params).json()
            self.assertFalse(data['found'])
            self.assertIsNone(data['latest_value'])
            self.assertEqual(data['point_count'], 0)

    def test_validation_utc_dates_and_authentication(self):
        self.point(5, '2500')
        data = self.summary(date_from='2026-01-06T01:00:00+03:00', date_to='2026-01-06T02:00:00+03:00').json()
        self.assertEqual(data['period_from'], '2026-01-05')
        self.assertEqual(data['point_count'], 1)
        for params in [{'date_from': '2026-02-01'}, {'date_to': 'bad'}, {'date_to': '2026-01-05T12:00:00'}]:
            self.assertEqual(self.summary(**params).status_code, 400)
        self.client.force_authenticate(None)
        self.assertEqual(self.summary().status_code, 401)

    def test_backfill_idempotency_calendar_and_failure_preserves_data(self):
        provider = BenchmarkProviderTests().provider([history([['2026-01-05', '2757.09'], ['2026-01-06', None]])] * 2)
        for _ in range(2):
            backfill_benchmark_data(benchmark_code='IMOEX', date_from=date(2026, 1, 1), date_to=date(2026, 1, 11), provider=provider)
        self.assertEqual(BenchmarkSnapshot.objects.count(), 1)
        self.assertEqual(BenchmarkTradingSession.objects.count(), 2)
        self.assertEqual(BenchmarkCoverage.objects.count(), 1)
        self.assertEqual(BenchmarkSnapshot.objects.get().idempotency_key, 'moex:IMOEX:2026-01-05')
        before = list(BenchmarkSnapshot.objects.values())
        provider.get_daily_history = Mock(side_effect=PriceProviderError('MOEX unavailable'))
        with self.assertRaises(PriceProviderError):
            backfill_benchmark_data(benchmark_code='IMOEX', date_from=date(2026, 1, 1), date_to=date(2026, 1, 11), provider=provider)
        self.assertEqual(list(BenchmarkSnapshot.objects.values()), before)

    @patch('investments.benchmarks.timezone.now', return_value=datetime(2026, 1, 9, 12, tzinfo=utc.utc))
    def test_never_stores_current_intraday_close(self, now):
        provider = BenchmarkProviderTests().provider([history([['2026-01-08', '2718.62']])])
        backfill_benchmark_data(benchmark_code='IMOEX', date_from=date(2026, 1, 1), date_to=date(2026, 1, 9), provider=provider)
        self.assertIn('till=2026-01-08', provider.opener.call_args.args[0].full_url)
        self.assertEqual(BenchmarkCoverage.objects.get().date_to, date(2026, 1, 8))

    @patch('investments.benchmark_views.backfill_benchmark_data', return_value={'created': 1})
    def test_rest_backfill_and_refresh(self, backfill):
        response = self.client.post('/api/v1/investment/benchmarks/backfill/', self.params, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(backfill.call_args.kwargs['date_from'], date(2026, 1, 1))
        with patch('investments.benchmark_views.refresh_benchmark_data', return_value={'created': 0}) as refresh:
            self.assertEqual(self.client.post('/api/v1/investment/benchmarks/refresh/', {'benchmark_code': 'IMOEX'}, format='json').status_code, 200)
            refresh.assert_called_once_with(benchmark_code='IMOEX')

    def test_scheduler_isolates_benchmark_failure(self):
        from ops import scheduler
        jobs = {job.key: job for job in scheduler.get_job_definitions()}
        self.assertIn('investment.benchmark_refresh', jobs)
        self.assertIsNot(jobs['investment.price_refresh'].task, jobs['investment.benchmark_refresh'].task)
        with patch('investments.benchmarks.refresh_benchmark_data', side_effect=PriceProviderError('unavailable')):
            result = scheduler.job_refresh_benchmarks()
        self.assertEqual(result.payload['failed'], 1)

    def test_seed_migration_is_idempotent_and_does_not_overwrite(self):
        from importlib import import_module
        from django.apps import apps
        seed = import_module('investments.migrations.0014_seed_imoex_benchmark').seed_imoex
        self.benchmark.name = 'Preserve existing metadata'
        self.benchmark.save()
        editor = Mock(connection=connection)
        seed(apps, editor)
        seed(apps, editor)
        self.assertEqual(MarketBenchmark.objects.filter(code='IMOEX').count(), 1)
        self.benchmark.refresh_from_db()
        self.assertEqual(self.benchmark.name, 'Preserve existing metadata')

    @patch('investments.benchmarks.timezone.now', return_value=datetime(2026, 11, 15, 12, tzinfo=utc.utc))
    @patch('investments.benchmarks.backfill_benchmark_data', return_value={})
    def test_first_refresh_bootstraps_a_full_rolling_year(self, backfill, now):
        refresh_benchmark_data(benchmark_code='IMOEX')
        self.assertEqual(backfill.call_args.kwargs['date_to'], date(2026, 11, 14))
        self.assertEqual(backfill.call_args.kwargs['date_from'], date(2025, 11, 14))

    def test_corrections_nulls_and_late_page_failure_do_not_erase_valid_closes(self):
        self.point(5, '2500')
        provider = BenchmarkProviderTests().provider([history([['2026-01-05', '2600']]), history([['2026-01-05', None]])])
        for _ in range(2):
            backfill_benchmark_data(benchmark_code='IMOEX', date_from=date(2026, 1, 1), date_to=date(2026, 1, 11), provider=provider)
        self.assertEqual(BenchmarkSnapshot.objects.get().value, Decimal('2600'))
        provider = BenchmarkProviderTests().provider([history([['2026-01-05', '2700']], total=2, size=1), {}])
        with self.assertRaises(PriceProviderError):
            backfill_benchmark_data(benchmark_code='IMOEX', date_from=date(2026, 1, 1), date_to=date(2026, 1, 11), provider=provider)
        self.assertEqual(BenchmarkSnapshot.objects.get().value, Decimal('2600'))

    def test_minimum_ties_use_capture_time_and_latest_stays_inside_range(self):
        self.point(5, '2000', datetime(2026, 1, 5, 22, tzinfo=utc.utc))
        self.point(6, '2000', datetime(2026, 1, 6, 21, tzinfo=utc.utc))
        self.point(8, '3000')
        self.point(9, '9999')
        data = self.summary(date_to='2026-01-08').json()
        self.assertEqual(data['min_value_at'], '2026-01-05T22:00:00Z')
        self.assertEqual(data['latest_value'], '3000.000000000000')
        self.assertEqual(data['latest_value_at'], '2026-01-08T23:00:00Z')

    def test_calendar_intervals_union_and_gaps(self):
        self.calendar(days=(5,), start=1, end=5)
        BenchmarkCoverage.objects.create(benchmark=self.benchmark, date_from=date(2026, 1, 6), date_to=date(2026, 1, 11))
        self.point(5, '2500')
        self.assertTrue(self.summary().json()['coverage_complete'])
        BenchmarkCoverage.objects.filter(date_from=date(2026, 1, 6)).update(date_from=date(2026, 1, 7))
        self.assertFalse(self.summary().json()['coverage_complete'])

    def test_rest_delegated_scope_enforcement(self):
        from rest_framework_simplejwt.tokens import AccessToken
        self.client.force_authenticate(None)
        user = CustomUser.objects.get(username='benchmark-reader')
        for scopes, read_status, write_status in [([], 403, 403), (['frontmoney.read'], 200, 403), (['frontmoney.read', 'frontmoney.write'], 200, 200)]:
            token = AccessToken.for_user(user)
            token['mcp_scopes'] = scopes
            self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
            self.assertEqual(self.summary().status_code, read_status)
            with patch('investments.benchmark_views.refresh_benchmark_data', return_value={'created': 0}):
                self.assertEqual(self.client.post('/api/v1/investment/benchmarks/refresh/', {'benchmark_code': 'IMOEX'}, format='json').status_code, write_status)

    def test_mcp_real_structured_output_is_read_only_and_bounded_for_full_year(self):
        from datetime import timedelta
        from asgiref.sync import async_to_sync, sync_to_async
        from mcp_gateway.domain_tools import reset_agent_api_executor, set_agent_api_executor
        from mcp_gateway.server import mcp
        start, end = date(2025, 1, 1), date(2025, 12, 31)
        days = [start + timedelta(days=i) for i in range(365)]
        BenchmarkCoverage.objects.create(benchmark=self.benchmark, date_from=start, date_to=end)
        BenchmarkTradingSession.objects.bulk_create([BenchmarkTradingSession(benchmark=self.benchmark, trade_date=d) for d in days if d.weekday() < 5])
        BenchmarkSnapshot.objects.bulk_create([BenchmarkSnapshot(benchmark=self.benchmark, trade_date=d, captured_at=datetime.combine(d, datetime.min.time(), tzinfo=utc.utc), value=Decimal('2757.09'), idempotency_key=f'moex:IMOEX:{d}') for d in days if d.weekday() < 5])
        measurements = []
        def get(path, params):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(path, params)
            measurements.append((len(queries), len(response.content), [q['sql'] for q in queries]))
            return {'status': response.status_code, 'data': response.json()}
        async def executor(method, path, *, query=None, payload=None):
            self.assertEqual(method, 'GET')
            return await sync_to_async(get, thread_sensitive=True)(path, query)
        async def call():
            token = set_agent_api_executor(executor)
            try:
                return await mcp._tool_manager.get_tool('get_benchmark_range_summary').run({'benchmark_code': 'IMOEX', 'date_from': str(start), 'date_to': str(end)}, convert_result=True)
            finally:
                reset_agent_api_executor(token)
        with patch('httpx.Client', side_effect=AssertionError('external network')), patch('urllib.request.urlopen', side_effect=AssertionError('external network')):
            _, structured = async_to_sync(call)()
        self.assertEqual(structured['point_count'], 261)
        self.assertTrue(structured['coverage_complete'])
        self.assertLessEqual(measurements[0][0], 6)
        self.assertLess(measurements[0][1], 2000)
        self.assertTrue(all(sql.startswith('SELECT') for sql in measurements[0][2]))

import json
import os
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from decimal import Decimal
from statistics import median
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from asgiref.sync import async_to_sync, sync_to_async
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from investments.models import Instrument, InstrumentPriceSnapshot
from users.models import CustomUser


class MarketRangeTestCase(TestCase):
    url = '/api/v1/investment/prices/range-summary/'

    def setUp(self):
        self.user = CustomUser.objects.create_user(username='range-reader')
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.instrument = Instrument.objects.create(
            id='11111111-1111-1111-1111-111111111111', type='crypto', ticker='BTC', name='Bitcoin',
        )

    def point(self, at, price, instrument=None):
        return InstrumentPriceSnapshot.objects.create(
            instrument=instrument or self.instrument,
            captured_at=datetime.fromisoformat(at.replace('Z', '+00:00')),
            price=Decimal(price), price_usd=Decimal(price),
        )

    def summary(self, **params):
        return self.client.get(self.url, {
            'instrument_id': str(self.instrument.pk),
            'date_from': '2026-01-01', 'date_to': '2026-01-03', **params,
        })


class MarketRangeSummaryTests(MarketRangeTestCase):
    def test_complete_period_extrema_latest_percentages_and_no_points(self):
        self.point('2025-12-31T23:59:59.999999Z', '1')
        self.point('2026-01-01T00:00:00Z', '50')
        self.point('2026-01-02T12:00:00Z', '100')
        self.point('2026-01-03T23:59:59.999999Z', '75')
        self.point('2026-01-04T00:00:00Z', '999')
        other = Instrument.objects.create(type='crypto', ticker='ETH', name='Ethereum')
        self.point('2026-01-02T12:00:00Z', '9999', other)
        response = self.summary()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'found': True, 'detail': None,
            'instrument_id': str(self.instrument.pk), 'instrument_ticker': 'BTC',
            'period_from': '2026-01-01', 'period_to': '2026-01-03',
            'min_price_usd': '50.00000000', 'min_price_at': '2026-01-01T00:00:00Z',
            'max_price_usd': '100.00000000', 'max_price_at': '2026-01-02T12:00:00Z',
            'latest_price_usd': '75.00000000', 'latest_price_at': '2026-01-03T23:59:59.999999Z',
            'drawdown_from_max_percent': '-25.00', 'rise_from_min_percent': '50.00',
            'range_position_percent': '50.00', 'point_count': 3, 'unique_dates': 3,
            'first_available_date': '2026-01-01', 'last_available_date': '2026-01-03',
            'missing_dates_count': 0, 'coverage_complete': True,
        })
        self.assertLess(len(response.content), 5000)
        self.assertFalse(any(isinstance(v, list) for v in response.json().values()))

    def test_partial_coverage_multiple_points_and_earliest_ties(self):
        for at, price in [
            ('2026-01-02T01:00:00Z', '50'), ('2026-01-02T02:00:00Z', '50'),
            ('2026-01-02T03:00:00Z', '100'), ('2026-01-02T04:00:00Z', '100'),
            ('2026-01-02T05:00:00Z', '75'),
        ]:
            self.point(at, price)
        data = self.summary().json()
        self.assertEqual(data['point_count'], 5)
        self.assertEqual(data['unique_dates'], 1)
        self.assertEqual(data['missing_dates_count'], 2)
        self.assertFalse(data['coverage_complete'])
        self.assertEqual(data['first_available_date'], '2026-01-02')
        self.assertEqual(data['last_available_date'], '2026-01-02')
        self.assertEqual(data['min_price_at'], '2026-01-02T01:00:00Z')
        self.assertEqual(data['max_price_at'], '2026-01-02T03:00:00Z')
        self.assertEqual(data['latest_price_usd'], '75.00000000')

    def test_single_point_and_constant_range(self):
        self.point('2026-01-01T12:00:00Z', '12.12345678')
        for count in (1, 2):
            if count == 2:
                self.point('2026-01-02T12:00:00Z', '12.12345678')
            data = self.summary().json()
            self.assertEqual(data['point_count'], count)
            self.assertEqual(data['min_price_usd'], '12.12345678')
            self.assertEqual(data['max_price_usd'], '12.12345678')
            self.assertIsNone(data['range_position_percent'])
            self.assertEqual(data['drawdown_from_max_percent'], '0.00')
            self.assertEqual(data['rise_from_min_percent'], '0.00')

    def test_decimal_rounding(self):
        for day, price in [(1, '58971.24'), (2, '97007.78'), (3, '66844')]:
            self.point(f'2026-01-0{day}T12:00:00Z', price)
        data = self.summary().json()
        self.assertEqual(data['drawdown_from_max_percent'], '-31.09')
        self.assertEqual(data['rise_from_min_percent'], '13.35')
        self.assertEqual(data['range_position_percent'], '20.70')

    def test_empty_period_is_explicit_without_fake_prices(self):
        response = self.summary()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data['found'])
        self.assertEqual(data['point_count'], 0)
        self.assertEqual(data['missing_dates_count'], 3)
        self.assertFalse(data['coverage_complete'])
        self.assertIsNone(data['min_price_usd'])
        self.assertIsNone(data['latest_price_usd'])
        self.assertIn('detail', data)

    def test_dates_uuid_and_required_input_validation(self):
        for params in [
            {'date_from': '2026-01-04'}, {'date_from': 'bad'}, {'date_to': '2026-02-30'},
            {'date_from': ''}, {'instrument_id': 'bad'},
            {'date_from': '2026-01-01T00:00:00'},
            {'date_from': '2026-01-03T20:00:00Z', 'date_to': '2026-01-03T19:00:00Z'},
        ]:
            with self.subTest(params=params):
                self.assertEqual(self.summary(**params).status_code, 400)
        self.assertEqual(self.client.get(self.url).status_code, 400)
        self.assertEqual(self.summary(instrument_id=str(uuid4())).status_code, 404)

    def test_aware_datetimes_are_inclusive_and_coverage_is_in_utc(self):
        self.point('2026-01-01T00:29:59.999999Z', '1')
        self.point('2026-01-01T03:30:00+03:00', '50')
        self.point('2026-01-02T02:30:00+03:00', '75')
        self.point('2026-01-01T23:30:00.000001Z', '999')
        with timezone.override('America/Los_Angeles'):
            response = self.summary(date_from='2026-01-01T03:30:00+03:00',
                                    date_to='2026-01-02T02:30:00+03:00')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['point_count'], 2)
        self.assertEqual(data['unique_dates'], 1)
        self.assertEqual(data['missing_dates_count'], 0)
        self.assertTrue(data['coverage_complete'])
        self.assertEqual(data['latest_price_at'], '2026-01-01T23:30:00Z')
        self.assertEqual(data['period_from'], '2026-01-01T00:30:00Z')
        self.assertEqual(data['period_to'], '2026-01-01T23:30:00Z')

    def test_date_boundaries_ignore_active_timezone(self):
        self.point('2026-01-01T00:00:00Z', '50')
        self.point('2026-01-01T23:59:59.999999Z', '75')
        with timezone.override('Asia/Tokyo'):
            data = self.summary(date_to='2026-01-01').json()
        self.assertEqual(data['point_count'], 2)
        self.assertEqual(data['unique_dates'], 1)

    def test_read_only_fixed_query_budget_and_existing_index(self):
        self.point('2026-01-01T12:00:00Z', '50')
        with patch('investments.views.refresh_price_snapshots') as refresh, \
             patch('investments.views.backfill_price_snapshots') as backfill, \
             patch('investments.views._rebuild_snapshots_after_investment_change') as rebuild:
            with CaptureQueriesContext(connection) as queries:
                response = self.summary()
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(len(queries), 4)
            self.assertTrue(all(q['sql'].lstrip().upper().startswith('SELECT') for q in queries))
            refresh.assert_not_called()
            backfill.assert_not_called()
            rebuild.assert_not_called()
        self.assertEqual(self.client.post(self.url, {}).status_code, 405)
        self.assertIn(['instrument', '-captured_at'], [i.fields for i in InstrumentPriceSnapshot._meta.indexes])

    def test_authentication_required_and_price_list_unchanged(self):
        point = self.point('2026-01-01T12:00:00Z', '50')
        response = self.client.get('/api/v1/investment/prices/', {
            'instrument': str(self.instrument.pk), 'date_from': '2026-01-01', 'date_to': '2026-01-03',
        })
        self.assertEqual(response.status_code, 200)
        rows = response.json()
        if isinstance(rows, dict):
            rows = rows['results']
        self.assertEqual(rows[0]['id'], str(point.pk))
        self.assertEqual(rows[0]['price_usd'], '50.00000000')
        self.client.force_authenticate(None)
        self.assertEqual(self.summary().status_code, 401)

    def test_mcp_discovery_and_structured_response_end_to_end(self):
        from mcp_gateway.domain_tools import reset_agent_api_executor, set_agent_api_executor
        from mcp_gateway.server import mcp

        self.point('2026-01-01T12:00:00Z', '50.12345678')

        async def executor(method, path, *, query=None, payload=None):
            response = await sync_to_async(self.client.get, thread_sensitive=True)(path, query)
            return {'status': response.status_code, 'data': response.json()}

        async def call():
            token = set_agent_api_executor(executor)
            try:
                tools = {t.name: t for t in await mcp.list_tools()}
                self.assertIn('min_price_usd', tools['get_market_range_summary'].outputSchema['properties'])
                self.assertIn('list_market_data', tools)
                return await mcp._tool_manager.get_tool('get_market_range_summary').run({
                    'instrument_id': str(self.instrument.pk),
                    'date_from': '2026-01-01', 'date_to': '2026-01-03',
                }, convert_result=True)
            finally:
                reset_agent_api_executor(token)

        content, structured = async_to_sync(call)()
        self.assertEqual(structured['min_price_usd'], '50.12345678')
        self.assertEqual(json.loads(content[0].text), structured)
        self.assertLess(len(json.dumps({'content': [c.model_dump(mode='json') for c in content],
                                        'structuredContent': structured}).encode()), 5000)


class MarketRangeBenchmarkTests(MarketRangeTestCase):
    """Reproducible backend benchmark on synthetic data in the TEST database."""

    def test_annual_payload_queries_and_plan(self):
        points = []
        for day in range(318):
            at = datetime.combine(date(2026, 1, 1) + timedelta(days=day), time(12), tzinfo=dt_timezone.utc)
            price = Decimal('60000') + Decimal(day * 97)
            points.append(InstrumentPriceSnapshot(
                instrument=self.instrument, captured_at=at, price=price, price_usd=price,
            ))
        for hour in (13, 14):
            points.append(InstrumentPriceSnapshot(
                instrument=self.instrument,
                captured_at=datetime(2026, 11, 14, hour, tzinfo=dt_timezone.utc),
                price=Decimal('66844'), price_usd=Decimal('66844'),
            ))
        InstrumentPriceSnapshot.objects.bulk_create(points)
        old_params = {'instrument': str(self.instrument.pk),
                      'date_from': '2025-11-14', 'date_to': '2026-11-14'}
        new_params = {**old_params, 'instrument_id': old_params['instrument']}
        del new_params['instrument']
        paths = {'list_market_data': ('/api/v1/investment/prices/', old_params),
                 'get_market_range_summary': (self.url, new_params)}
        report = {'database': connection.vendor, 'fixture': 'synthetic: 320 snapshots / 318 UTC dates',
                  'period_from': '2025-11-14', 'period_to': '2026-11-14', 'paths': {}}
        plans = {}
        # Warm caches and alternate paths to reduce ordering bias. Timings include rendering.
        durations = {name: [] for name in paths}
        for iteration in range(16):
            for name in paths if iteration % 2 else reversed(paths):
                path, params = paths[name]
                start = perf_counter()
                response = self.client.get(path, params)
                body = response.content
                elapsed = (perf_counter() - start) * 1000
                self.assertEqual(response.status_code, 200)
                if iteration:
                    durations[name].append(elapsed)
        for name, (path, params) in paths.items():
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(path, params)
                body = response.content
            report['paths'][name] = {'median_backend_ms': round(median(durations[name]), 3),
                                    'response_bytes': len(body), 'sql_queries': len(queries)}
            with connection.cursor() as cursor:
                plans[name] = []
                for query in queries:
                    cursor.execute(('EXPLAIN QUERY PLAN ' if connection.vendor == 'sqlite' else 'EXPLAIN ')
                                   + query['sql'])
                    plans[name].append([str(row) for row in cursor.fetchall()])
        data = response.json()
        self.assertEqual(data['point_count'], 320)
        self.assertEqual(data['unique_dates'], 318)
        self.assertEqual(data['missing_dates_count'], 48)
        self.assertLess(report['paths']['get_market_range_summary']['response_bytes'], 5000)
        self.assertLessEqual(report['paths']['get_market_range_summary']['sql_queries'], 4)
        self.assertLess(report['paths']['get_market_range_summary']['response_bytes'],
                        report['paths']['list_market_data']['response_bytes'] // 50)
        if os.environ.get('MARKET_RANGE_BENCHMARK') == '1':
            print('MARKET_RANGE_BENCHMARK=' + json.dumps(report, sort_keys=True))
            print('MARKET_RANGE_QUERY_PLANS=' + json.dumps(plans, sort_keys=True))
            print('MARKET_RANGE_SYNTHETIC_RESPONSE=' + json.dumps(data, sort_keys=True))

"""Real ISS verification in a NEW, isolated local SQLite database.

Run from moneybackend: .venv/bin/python scripts/verify_imoex_benchmark.py
Never uses the application's configured database. Requires network to MOEX.
"""
import argparse
import asyncio
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['DJANGO_SETTINGS_MODULE'] = 'lk.test_settings'

from django.conf import settings  # noqa: E402

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--today', type=date.fromisoformat, default=datetime.now(ZoneInfo('Europe/Moscow')).date())
args = parser.parse_args()
output = Path(tempfile.mkdtemp(prefix='frontmoney-imoex-verification-', dir='/private/tmp'))
settings.DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(output / 'benchmark.sqlite3')}}
settings.ALLOWED_HOSTS = ['testserver', 'localhost']
settings.SECURE_SSL_REDIRECT = False

import django  # noqa: E402
django.setup()

from asgiref.sync import sync_to_async  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402
from investments.benchmark_provider import MoexBenchmarkProvider  # noqa: E402
from investments.benchmarks import backfill_benchmark_data  # noqa: E402
from investments.models import Instrument, InvestmentOperation, InvestmentTargetAllocation  # noqa: E402
from investments.price_providers import PriceProviderError  # noqa: E402
from mcp_gateway.domain_tools import reset_agent_api_executor, set_agent_api_executor  # noqa: E402
from mcp_gateway.server import mcp  # noqa: E402
from users.models import CustomUser  # noqa: E402

call_command('migrate', verbosity=0, interactive=False)
client = APIClient()
client.force_authenticate(CustomUser.objects.create_user(username='local-benchmark-verifier'))


class MeasuredMoexProvider(MoexBenchmarkProvider):
    request_count = 0

    def _read_json_once(self, url):
        self.request_count += 1
        return super()._read_json_once(url)


provider = MeasuredMoexProvider()
backfill_start = args.today - timedelta(days=366)
t0 = perf_counter()
try:
    ingestion = backfill_benchmark_data(benchmark_code='IMOEX', date_from=backfill_start, date_to=args.today, provider=provider)
    backfill_ms = (perf_counter() - t0) * 1000
    t0 = perf_counter()
    repeated = backfill_benchmark_data(benchmark_code='IMOEX', date_from=backfill_start, date_to=args.today, provider=provider)
    repeat_ms = (perf_counter() - t0) * 1000
except PriceProviderError:
    print('Official MOEX provider unavailable; no data was fabricated. Local output: ' + str(output))
    raise SystemExit(1)

measurements = []


def rest_get(path, query):
    with CaptureQueriesContext(connection) as queries:
        response = client.get(path, query)
    assert response.status_code == 200, response.status_code
    assert all(q['sql'].lstrip().upper().startswith('SELECT') for q in queries), 'Summary wrote to database'
    measurements.append({'query_count': len(queries), 'rest_response_bytes': len(response.content)})
    return {'status': response.status_code, 'data': response.json()}


async def executor(method, path, *, query=None, payload=None):
    assert method == 'GET'
    return await sync_to_async(rest_get, thread_sensitive=True)(path, query)


async def verify():
    token = set_agent_api_executor(executor)
    try:
        tool = mcp._tool_manager.get_tool('get_benchmark_range_summary')
        arguments = {'benchmark_code': 'IMOEX', 'date_from': str(args.today - timedelta(days=365)), 'date_to': str(args.today)}
        durations, data = [], None
        # Any accidental provider access makes verification fail immediately.
        with patch('httpx.Client', side_effect=AssertionError('External request from summary')), patch('urllib.request.urlopen', side_effect=AssertionError('External request from summary')):
            for _ in range(21):
                started = perf_counter()
                _, data = await tool.run(arguments, convert_result=True)
                durations.append((perf_counter() - started) * 1000)
            _, completed = await tool.run({**arguments, 'date_to': ingestion['period_to']}, convert_result=True)
        return data, completed, durations, {'name': tool.name, 'inputSchema': tool.parameters,
                                          'outputSchema': tool.fn_metadata.output_schema,
                                          'annotations': tool.annotations.model_dump()}
    finally:
        reset_agent_api_executor(token)


data, completed, durations, schema = asyncio.run(verify())
assert completed['coverage_complete'], 'Completed period has missing sessions'
assert completed['missing_trading_days_count'] == 0
assert data['native_unit'] == 'points'
assert repeated['created'] == 0 and repeated['updated'] == 0
assert Instrument.objects.count() == 0
assert InvestmentTargetAllocation.objects.count() == 0
assert InvestmentOperation.objects.count() == 0
report = {'backfill': ingestion, 'repeated_backfill': repeated,
          'timing': {'backfill_ms': round(backfill_ms, 2), 'repeated_backfill_ms': round(repeat_ms, 2),
                     'moex_requests_total': provider.request_count,
                     'mcp_median_ms': round(median(durations), 2),
                     'mcp_min_ms': round(min(durations), 2), 'mcp_max_ms': round(max(durations), 2),
                     'mcp_samples': len(durations),
                     'mcp_structured_response_bytes': len(json.dumps(data, separators=(',', ':'), ensure_ascii=False).encode()),
                     'max_db_queries': max(m['query_count'] for m in measurements),
                     'rest_response_bytes': measurements[0]['rest_response_bytes'],
                     'summary_external_requests': 0},
          'requested_summary': data, 'completed_period_summary': completed}
(output / 'report.json').write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n')
(output / 'mcp-schema.json').write_text(json.dumps(schema, indent=2) + '\n')
print(json.dumps({'output_directory': str(output), **report}, indent=2, ensure_ascii=False))

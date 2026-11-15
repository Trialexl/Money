import asyncio
from unittest.mock import AsyncMock, patch

import httpx
from django.conf import settings
from django.test import SimpleTestCase

from mcp_gateway.oauth_provider import FrontMoneyAccessToken, READ_SCOPE, WRITE_SCOPE
from mcp_gateway.server import mcp


class BenchmarkMcpTests(SimpleTestCase):
    args = {'benchmark_code': 'IMOEX', 'date_from': '2025-11-15', 'date_to': '2026-11-15'}

    @patch('mcp_gateway.domain_tools.proxy_api_request', new_callable=AsyncMock)
    def test_schema_annotations_and_proxy(self, proxy):
        proxy.return_value = {'status': 200, 'data': {'latest_value': '2511.100000000000'}}
        tool = mcp._tool_manager.get_tool('get_benchmark_range_summary')
        self.assertIsNotNone(tool)
        self.assertEqual(set(tool.parameters['required']), set(self.args))
        self.assertTrue(tool.annotations.readOnlyHint)
        self.assertFalse(tool.annotations.destructiveHint)
        self.assertIn('native_unit', tool.fn_metadata.output_schema['properties'])
        self.assertEqual(asyncio.run(tool.fn(**self.args)), {'latest_value': '2511.100000000000'})
        proxy.assert_awaited_once_with('GET', '/api/v1/investment/benchmarks/range-summary/', query=self.args, payload=None)
        for name in ['refresh_benchmark_data', 'backfill_benchmark_data']:
            self.assertFalse(mcp._tool_manager.get_tool(name).annotations.readOnlyHint)

    @patch('mcp_gateway.api_proxy._delegated_jwt', new_callable=AsyncMock, return_value='test')
    @patch('mcp_gateway.api_proxy.get_access_token')
    @patch('mcp_gateway.api_proxy.httpx.AsyncClient')
    def test_scope_enforcement_and_write_routes(self, client, get_token, jwt):
        response = client.return_value.__aenter__.return_value.request
        response.return_value = httpx.Response(200, json={'found': False})
        for scopes in [[], [READ_SCOPE], [READ_SCOPE, WRITE_SCOPE]]:
            get_token.return_value = FrontMoneyAccessToken(token='test', client_id='test', scopes=scopes, resource=settings.MCP_PUBLIC_URL, record_id=1, user_id='1')
            for name, args, required in [('get_benchmark_range_summary', self.args, READ_SCOPE), ('refresh_benchmark_data', {'benchmark_code': 'IMOEX'}, WRITE_SCOPE), ('backfill_benchmark_data', self.args, WRITE_SCOPE)]:
                with self.subTest(scopes=scopes, tool=name):
                    tool = mcp._tool_manager.get_tool(name)
                    self.assertIsNotNone(tool)
                    if required in scopes:
                        asyncio.run(tool.fn(**args))
                        self.assertEqual(response.call_args.args[0], 'GET' if required == READ_SCOPE else 'POST')
                    else:
                        with self.assertRaisesRegex(ValueError, required):
                            asyncio.run(tool.fn(**args))

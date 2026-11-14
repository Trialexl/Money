import asyncio
import httpx
from unittest.mock import AsyncMock, patch

from django.conf import settings
from django.test import SimpleTestCase

from mcp_gateway.oauth_provider import FrontMoneyAccessToken, READ_SCOPE
from mcp_gateway.server import mcp


class MarketRangeMcpTests(SimpleTestCase):
    arguments = {'instrument_id': '4ec54c02-9c3a-4ff2-85e4-416df421bb29',
                 'date_from': '2025-11-14', 'date_to': '2026-11-14'}

    @patch('mcp_gateway.domain_tools.proxy_api_request', new_callable=AsyncMock)
    def test_summary_maps_to_get_and_preserves_decimal_strings(self, proxy):
        proxy.return_value = {'status': 200, 'data': {'latest_price_usd': '66844.00000000'}}
        tool = mcp._tool_manager.get_tool('get_market_range_summary')
        result = asyncio.run(tool.fn(**self.arguments))
        self.assertEqual(result['latest_price_usd'], '66844.00000000')
        proxy.assert_awaited_once_with('GET', '/api/v1/investment/prices/range-summary/',
                                       query=self.arguments, payload=None)

    def test_schema_and_read_only_annotations(self):
        tool = mcp._tool_manager.get_tool('get_market_range_summary')
        self.assertIsNotNone(tool)
        self.assertEqual(set(tool.parameters['required']), set(self.arguments))
        self.assertEqual(set(tool.parameters['properties']), set(self.arguments))
        self.assertEqual(tool.parameters['properties']['instrument_id']['format'], 'uuid')
        self.assertTrue(tool.annotations.readOnlyHint)
        self.assertFalse(tool.annotations.destructiveHint)
        self.assertTrue(tool.annotations.idempotentHint)
        self.assertFalse(tool.annotations.openWorldHint)
        output = tool.fn_metadata.output_schema
        self.assertIsNotNone(output)
        self.assertIn('min_price_usd', output['properties'])
        self.assertIn('missing_dates_count', output['properties'])

    @patch('mcp_gateway.api_proxy._delegated_jwt', new_callable=AsyncMock, return_value='test-jwt')
    @patch('mcp_gateway.api_proxy.get_access_token')
    @patch('mcp_gateway.api_proxy.httpx.AsyncClient')
    def test_real_proxy_accepts_read_scope_only(self, http_client, get_token, jwt):
        get_token.return_value = FrontMoneyAccessToken(
            token='test-token', client_id='test-client', scopes=[READ_SCOPE],
            resource=settings.MCP_PUBLIC_URL, record_id=1, user_id='1',
        )
        response = http_client.return_value.__aenter__.return_value.request
        response.return_value = httpx.Response(200, json={'point_count': 1})
        result = asyncio.run(mcp._tool_manager.get_tool('get_market_range_summary').fn(**self.arguments))
        self.assertEqual(result, {'point_count': 1})
        self.assertEqual(response.call_args.args[0], 'GET')

    @patch('mcp_gateway.domain_tools.proxy_api_request', new_callable=AsyncMock)
    def test_invalid_uuid_rejected_before_proxy(self, proxy):
        with self.assertRaises(ValueError):
            asyncio.run(mcp._tool_manager.get_tool('get_market_range_summary').fn(
                **{**self.arguments, 'instrument_id': 'bad'}))
        proxy.assert_not_called()

    @patch('mcp_gateway.domain_tools.proxy_api_request', new_callable=AsyncMock)
    def test_list_market_data_route_unchanged(self, proxy):
        proxy.return_value = {'status': 200, 'data': [{'price_usd': '50.00000000'}]}
        result = asyncio.run(mcp._tool_manager.get_tool('list_market_data').fn(kind='price', **self.arguments))
        self.assertEqual(result, [{'price_usd': '50.00000000'}])
        proxy.assert_awaited_once_with('GET', '/api/v1/investment/prices/', query={
            'instrument': self.arguments['instrument_id'],
            'date_from': self.arguments['date_from'], 'date_to': self.arguments['date_to'],
        }, payload=None)

import hashlib
import ssl
from unittest.mock import patch

from django.test import SimpleTestCase
from .price_providers import MoexPriceProvider


class MoexTlsTest(SimpleTestCase):
    @patch('investments.price_providers.httpx.Client')
    def test_scoped_trust(self, client):
        provider = MoexPriceProvider()
        provider._read_json_once('https://iss.moex.com/iss/index.json')
        ctx = client.call_args.kwargs.get('verify')
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertIn('d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31',
                      {hashlib.sha256(c).hexdigest() for c in ctx.get_ca_certs(binary_form=True)})
        provider._read_json_once('https://other.example/iss/index.json')
        self.assertIs(client.call_args.kwargs.get('verify', True), True)

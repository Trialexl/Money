import html
import json
from decimal import Decimal
from xml.etree import ElementTree
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from investments.models import (
    Instrument, InstrumentPriceSnapshot, InvestmentAccount, InvestmentOperation,
    InvestmentPortfolio, InvestmentTargetAllocation,
)
from money.models import TelegramUserBinding
from users.models import CustomUser

from .telegram_reports import build_portfolio_report_text, send_portfolio_report_to_telegram


class PortfolioReportTests(TestCase):
    def setUp(self):
        self.user = CustomUser.objects.create_user(username='report-investor')
        self.portfolio = InvestmentPortfolio.objects.create(user=self.user, name='Крипта', is_default=True)
        self.account = InvestmentAccount.objects.create(portfolio=self.portfolio, name='Биржа')

    def asset(self, ticker, *, cost='100', price='100', target=None):
        instrument = Instrument.objects.create(type='crypto', ticker=ticker, name=ticker)
        if cost is not None:
            InvestmentOperation.objects.create(
                portfolio=self.portfolio, account=self.account, instrument=instrument,
                operation_type='buy', quantity=Decimal('1'),
                price_usd=Decimal(cost), amount_usd=Decimal(cost), date=timezone.now(),
            )
        if price is not None:
            InstrumentPriceSnapshot.objects.create(
                instrument=instrument, price=Decimal(price), price_usd=Decimal(price),
                captured_at=timezone.now(),
            )
        if target is not None:
            InvestmentTargetAllocation.objects.create(
                portfolio=self.portfolio, instrument=instrument,
                target_percent=Decimal(target), tolerance_percent=Decimal('5'),
            )
        return instrument

    def text(self):
        return html.unescape(build_portfolio_report_text(self.portfolio))

    def test_single_table_includes_allocations_profit_and_rebalancing(self):
        self.asset('BTC', cost='100', price='120', target='50')
        self.asset('ETH', cost='100', price='80', target='50')
        text = self.text()
        self.assertIn('<pre>', text)
        self.assertEqual(text.count('<pre>'), 1)
        self.assertIn('Доля', text)
        self.assertIn('Норма', text)
        self.assertIn('Δ п.п.', text)
        self.assertIn('Стоимость: 200.00 $', text)
        self.assertIn('Себестоимость: 200.00 $', text)
        self.assertIn('P/L: 0.00 $', text)
        self.assertRegex(text, r'BTC\s+60\.0%\s+50\.0%\s+\+10\.0')
        self.assertRegex(text, r'ETH\s+40\.0%\s+50\.0%\s+-10\.0')
        self.assertRegex(text, r'BTC[^\n]*\s+120\s+\+20\s+\+20\.0%\s+Продать\s+20\.00')
        self.assertRegex(text, r'ETH[^\n]*\s+80\s+-20\s+-20\.0%\s+Докупить\s+20\.00')
        self.assertIn('факт − норма', text)

    def test_missing_target_is_not_a_zero_target(self):
        self.asset('BTC', price='120')
        self.assertRegex(self.text(), r'BTC\s+100\.0%\s+н/д\s+н/д')

    def test_rebalance_shows_buy_and_sell_amounts_to_restore_target_weights(self):
        self.asset('BTC', price='120', target='50')
        self.asset('ETH', price='80', target='50')
        text = self.text()
        self.assertIn('Действие', text)
        self.assertRegex(text, r'BTC[^\n]*\s+Продать\s+20\.00')
        self.assertRegex(text, r'ETH[^\n]*\s+Докупить\s+20\.00')
        self.assertIn('текущей стоимости портфеля', text)
        self.assertIn('без ввода/вывода средств и комиссий', text)

    def test_rebalance_at_target_is_hold_and_small_amounts_keep_cents(self):
        self.asset('BTC', price='100.01', target='50')
        self.asset('ETH', price='99.99', target='50')
        text = self.text()
        self.assertRegex(text, r'BTC[^\n]*\s+Продать\s+0\.01')
        self.assertRegex(text, r'ETH[^\n]*\s+Докупить\s+0\.01')
        InstrumentPriceSnapshot.objects.all().update(price_usd=Decimal('100'))
        self.assertRegex(self.text(), r'BTC[^\n]*\s+Держать\s+0\.00')

    def test_rebalance_is_unavailable_without_a_target_or_complete_valuation(self):
        self.asset('BTC', price='120')
        self.assertRegex(self.text(), r'BTC[^\n]*\s+н/д\s+н/д\s*</pre>')
        self.asset('ETH', price=None, target='50')
        self.assertRegex(self.text(), r'ETH[^\n]*\s+н/д\s+н/д\s*</pre>')

    def test_target_without_holdings_is_visible(self):
        self.asset('BTC', price='100', target='60')
        self.asset('ETH', cost=None, price=None, target='40')
        text = self.text()
        self.assertRegex(text, r'ETH\s+0\.0%\s+40\.0%\s+-40\.0')
        self.assertRegex(text, r'ETH[^\n]*\s+0\s+0\s+н/д\s+Докупить\s+40\.00')

    def test_incomplete_valuation_does_not_claim_valid_allocations_or_fake_profit(self):
        self.asset('BTC', price='120', target='50')
        self.asset('ETH', price=None, target='50')
        text = self.text()
        self.assertIn('неполная', text)
        self.assertRegex(text, r'BTC\s+н/д\s+50\.0%\s+н/д')
        self.assertRegex(text, r'ETH\s+н/д\s+50\.0%\s+н/д')
        self.assertRegex(text, r'ETH\s+н/д\s+50\.0%\s+н/д\s+н/д\s+н/д\s+н/д\s+н/д\s+н/д')

    def test_stale_prices_do_not_appear_as_current(self):
        from datetime import timedelta
        instrument = self.asset('BTC', price='120', target='100')
        InstrumentPriceSnapshot.objects.filter(instrument=instrument).update(
            captured_at=timezone.now() - timedelta(days=30))
        text = self.text()
        self.assertIn('неполная', text)
        self.assertRegex(text, r'BTC\s+н/д\s+100\.0%\s+н/д')

    def test_html_is_escaped_and_formatting_does_not_write_financial_records(self):
        self.portfolio.name = 'Крипта <A&B>'
        self.portfolio.save()
        self.asset('A&B', price='120', target='100')
        with CaptureQueriesContext(connection) as queries:
            text = build_portfolio_report_text(self.portfolio)
        self.assertIn('Крипта &lt;A&amp;B&gt;', text)
        self.assertIn('A&amp;B', text)
        self.assertTrue(all(q['sql'].lstrip().upper().startswith('SELECT') for q in queries))

    def test_empty_portfolio_has_explicit_message(self):
        self.assertIn('Нет позиций', self.text())

    def test_unfunded_target_does_not_claim_a_measurable_allocation_deviation(self):
        self.asset('BTC', cost=None, price=None, target='100')
        self.assertRegex(self.text(), r'BTC\s+н/д\s+100\.0%\s+н/д')

    @override_settings(AI_TELEGRAM_BOT_TOKEN='test-bot')
    def test_sender_uses_html_and_paginates_all_positions_without_broken_tags(self):
        from .tests import FakeTelegramResponse
        for index in range(120):
            self.asset(f'ASSET{index:02d}', price='120')
        TelegramUserBinding.objects.create(
            user=self.user, telegram_user_id=1, telegram_chat_id=2, linked_at=timezone.now())
        payloads = []

        def fake_urlopen(request, timeout=20):
            payloads.append(json.loads(request.data))
            return FakeTelegramResponse()

        with patch('ops.telegram_reports.urllib.request.urlopen', side_effect=fake_urlopen):
            result = send_portfolio_report_to_telegram()
        self.assertEqual(result['sent'], 1)
        self.assertEqual(result['failed'], 0)
        self.assertGreater(len(payloads), 1)
        combined = '\n'.join(p['text'] for p in payloads)
        for index in range(120):
            self.assertIn(f'ASSET{index:02d}', combined)
        for payload in payloads:
            self.assertEqual(payload['parse_mode'], 'HTML')
            self.assertLessEqual(len(payload['text']), 4000)
            self.assertEqual(payload['text'].count('<pre>'), payload['text'].count('</pre>'))
            ElementTree.fromstring('<root>' + payload['text'] + '</root>')
            self.assertEqual(payload['chat_id'], 2)

import json
from io import BytesIO
from decimal import Decimal
from urllib.error import HTTPError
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

from .telegram_reports import (
    RICH_MESSAGE_BLOCKS, RICH_MESSAGE_LENGTH, _block_count, _report_messages,
    build_portfolio_report_text, send_portfolio_report_to_telegram,
)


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
        return ' '.join(self.document().itertext())

    def document(self):
        return ElementTree.fromstring('<root>' + build_portfolio_report_text(self.portfolio) + '</root>')

    def rows(self):
        return {
            row[0].text: [cell.text for cell in row][1:]
            for row in self.document().findall('./table/tr') if row[0].tag == 'td'
        }

    def test_single_compact_table_has_four_columns_and_signed_rebalance(self):
        self.asset('BTC', cost='100', price='120', target='50')
        self.asset('ETH', cost='100', price='80', target='50')
        text = self.text()
        document = self.document()
        self.assertIsNone(document.find('.//pre'))
        self.assertEqual(len(document.findall('table')), 1)
        table = document.find('table')
        self.assertIn('compact', table.attrib)
        self.assertIn('bordered', table.attrib)
        self.assertIn('striped', table.attrib)
        self.assertEqual([cell.text for cell in table[0]], ['Актив', 'Стоимость', 'P/L $ (%)', 'Ребаланс'])
        self.assertEqual([cell.attrib['align'] for cell in table[1]], ['left', 'right', 'right', 'right'])
        self.assertEqual(document.find('h3').text, '💼 Крипта')
        self.assertEqual(len(document.findall('./p/b')), 2)
        details = document.find('details')
        self.assertEqual(details.find('summary').text, 'Как читать ребаланс')
        self.assertNotIn('open', details.attrib)
        self.assertIn('Все суммы в USD', ' '.join(details.itertext()))
        self.assertIsNotNone(document.find('footer'))
        self.assertIn('Стоимость: 200.00 $', text)
        self.assertIn('Себестоимость: 200.00 $', text)
        self.assertIn('P/L: 0.00 $', text)
        self.assertEqual(self.rows(), {
            'BTC': ['120', '+20 (+20.0%)', '-20'],
            'ETH': ['80', '-20 (-20.0%)', '+20'],
        })
        self.assertIn('Все суммы в USD', text)

    def test_missing_target_is_not_a_zero_target(self):
        self.asset('BTC', price='120')
        self.assertEqual(self.rows()['BTC'], ['120', '+20 (+20.0%)', 'н/д'])

    def test_rebalance_shows_buy_and_sell_amounts_to_restore_target_weights(self):
        self.asset('BTC', price='120', target='50')
        self.asset('ETH', price='80', target='50')
        text = self.text()
        self.assertEqual(self.rows()['BTC'][-1], '-20')
        self.assertEqual(self.rows()['ETH'][-1], '+20')
        self.assertIn('текущей стоимости портфеля', text)
        self.assertIn('без ввода/вывода средств и комиссий', text)

    def test_rebalance_at_target_is_hold_and_small_amounts_keep_cents(self):
        self.asset('BTC', price='100.01', target='50')
        self.asset('ETH', price='99.99', target='50')
        self.assertEqual(self.rows()['BTC'][-1], '-0.01')
        self.assertEqual(self.rows()['ETH'][-1], '+0.01')
        InstrumentPriceSnapshot.objects.all().update(price_usd=Decimal('100'))
        self.assertEqual(self.rows()['BTC'][-1], '0')

    def test_rebalance_is_unavailable_without_a_target_or_complete_valuation(self):
        self.asset('BTC', price='120')
        self.assertEqual(self.rows()['BTC'][-1], 'н/д')
        self.asset('ETH', price=None, target='50')
        self.assertEqual(self.rows()['ETH'], ['н/д', 'н/д', 'н/д'])

    def test_target_without_holdings_is_visible(self):
        self.asset('BTC', price='100', target='60')
        self.asset('ETH', cost=None, price=None, target='40')
        self.assertEqual(self.rows()['ETH'], ['0', '0 (н/д)', '+40'])

    def test_incomplete_valuation_does_not_claim_valid_allocations_or_fake_profit(self):
        self.asset('BTC', price='120', target='50')
        self.asset('ETH', price=None, target='50')
        text = self.text()
        self.assertIn('неполная', text)
        self.assertEqual(self.rows()['BTC'], ['120', '+20 (+20.0%)', 'н/д'])
        self.assertEqual(self.rows()['ETH'], ['н/д', 'н/д', 'н/д'])
        self.assertNotIn('Вне допуска', text)
        self.assertIsNone(self.document().find('details').get('open'))

    def test_stale_prices_do_not_appear_as_current(self):
        from datetime import timedelta
        instrument = self.asset('BTC', price='120', target='100')
        InstrumentPriceSnapshot.objects.filter(instrument=instrument).update(
            captured_at=timezone.now() - timedelta(days=30))
        text = self.text()
        self.assertIn('неполная', text)
        self.assertEqual(self.rows()['BTC'], ['н/д', 'н/д', 'н/д'])

    def test_html_is_escaped_and_formatting_does_not_write_financial_records(self):
        self.portfolio.name = 'Крипта <A&B>'
        self.portfolio.save()
        self.asset('A&B', price='120', target='100')
        with CaptureQueriesContext(connection) as queries:
            text = build_portfolio_report_text(self.portfolio)
        self.assertIn('Крипта &lt;A&amp;B&gt;', text)
        self.assertIn('A&amp;B', text)
        document = ElementTree.fromstring('<root>' + text + '</root>')
        self.assertEqual(document.find('h3').text, '💼 Крипта <A&B>')
        self.assertEqual(document.find('./table/tr/td').text, 'A&B')
        self.assertTrue(all(q['sql'].lstrip().upper().startswith('SELECT') for q in queries))

    def test_empty_portfolio_has_explicit_message(self):
        self.assertIn('Нет позиций', self.text())
        self.assertIsNone(self.document().find('table'))
        self.assertIsNone(self.document().find('details'))

    def test_unfunded_target_does_not_claim_a_measurable_allocation_deviation(self):
        self.asset('BTC', cost=None, price=None, target='100')
        self.assertEqual(self.rows()['BTC'], ['0', '0 (н/д)', 'н/д'])

    @override_settings(AI_TELEGRAM_BOT_TOKEN='test-bot')
    def test_sender_uses_rich_html_and_paginates_all_positions_without_broken_tags(self):
        from .tests import FakeTelegramResponse
        positions = [{
            'instrument_ticker': f'ASSET{index:03d}', 'quantity': Decimal('1'),
            'current_value_usd': Decimal('120'), 'total_pl_usd': Decimal('20'),
            'return_percent': Decimal('20'),
        } for index in range(600)]
        TelegramUserBinding.objects.create(
            user=self.user, telegram_user_id=1, telegram_chat_id=2, linked_at=timezone.now())
        payloads = []

        def fake_urlopen(request, timeout=20):
            self.assertTrue(request.full_url.endswith('/sendRichMessage'))
            payloads.append(json.loads(request.data))
            return FakeTelegramResponse()

        with patch('ops.telegram_reports.calculate_portfolio_totals', return_value={'positions': positions}), \
                patch('ops.telegram_reports.urllib.request.urlopen', side_effect=fake_urlopen):
            result = send_portfolio_report_to_telegram()
        self.assertEqual(result['sent'], 1)
        self.assertEqual(result['failed'], 0)
        self.assertGreater(len(payloads), 1)
        tickers = []
        for payload in payloads:
            self.assertNotIn('parse_mode', payload)
            self.assertNotIn('text', payload)
            self.assertTrue(payload['rich_message']['skip_entity_detection'])
            rich_html = payload['rich_message']['html']
            self.assertLessEqual(len(rich_html), RICH_MESSAGE_LENGTH)
            document = ElementTree.fromstring('<root>' + rich_html + '</root>')
            self.assertLessEqual(_block_count(document), RICH_MESSAGE_BLOCKS)
            for table in document.findall('table'):
                self.assertEqual([cell.text for cell in table[0]], ['Актив', 'Стоимость', 'P/L $ (%)', 'Ребаланс'])
                tickers.extend(row[0].text for row in table[1:])
            self.assertEqual(payload['chat_id'], 2)
        self.assertEqual(tickers, [f'ASSET{index:03d}' for index in range(600)])

    def test_pagination_respects_block_limit_and_repeats_table_headers(self):
        self.asset('A&B', target='100')
        document = self.document()
        table = document.find('table')
        for _ in range(20):
            table.append(ElementTree.fromstring(ElementTree.tostring(table[1])))
        report_html = '\n'.join(ElementTree.tostring(block, encoding='unicode') for block in document)
        messages = list(_report_messages(report_html, max_blocks=10))
        rows = []
        for message in messages:
            page = ElementTree.fromstring('<root>' + message + '</root>')
            self.assertLessEqual(_block_count(page), 10)
            for table in page.findall('table'):
                self.assertEqual(table[0][0].tag, 'th')
                self.assertIn('compact', table.attrib)
                rows.extend(row[0].text for row in table[1:])
        self.assertEqual(rows, ['A&B'] * 21)

    def test_long_tolerance_list_is_split_without_breaking_entities_or_tickers(self):
        text = '<p>Вне допуска: ' + ', '.join(['A&amp;B'] * 100) + '</p>'
        messages = list(_report_messages(text, limit=100))
        self.assertGreater(len(messages), 1)
        words = []
        for message in messages:
            self.assertLessEqual(len(message), 100)
            words.extend(ElementTree.fromstring(message).text.split())
        self.assertEqual(' '.join(words), 'Вне допуска: ' + ', '.join(['A&B'] * 100))

    @override_settings(AI_TELEGRAM_BOT_TOKEN='test-bot')
    def test_rich_message_failure_is_reported_and_other_recipients_still_receive_reports(self):
        from .tests import FakeTelegramResponse
        for chat_id in (1, 2):
            TelegramUserBinding.objects.create(
                user=self.user, telegram_user_id=chat_id, telegram_chat_id=chat_id,
                linked_at=timezone.now())
        sent_to = []

        def fake_urlopen(request, timeout=20):
            chat_id = json.loads(request.data)['chat_id']
            sent_to.append(chat_id)
            if chat_id == 1:
                raise HTTPError(request.full_url, 403, 'Forbidden', {}, BytesIO(b'bot was blocked'))
            return FakeTelegramResponse()

        result = send_portfolio_report_to_telegram(urlopen=fake_urlopen)
        self.assertEqual(sent_to, [1, 2])
        self.assertEqual(result['failed'], 1)
        self.assertEqual(result['sent'], 1)
        self.assertIn('sendRichMessage failed: bot was blocked', result['recipients'][0]['error'])
        self.assertEqual(result['recipients'][1]['status'], 'sent')

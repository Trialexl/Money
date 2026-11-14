import html
import json
import re
import urllib.error
import urllib.request
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.utils import timezone

from investments.models import InvestmentPortfolio
from investments.services import calculate_portfolio_totals
from money.models import TelegramUserBinding


ZERO_AMOUNT = Decimal('0')


def _format_money(value):
    value = value or ZERO_AMOUNT
    sign = '-' if value < ZERO_AMOUNT else ''
    amount = abs(value).quantize(Decimal('0.01'))
    whole, fraction = f'{amount:.2f}'.split('.')
    grouped = f'{int(whole):,}'.replace(',', ' ')
    return f'{sign}{grouped}.{fraction} $'


def _format_signed_money(value):
    value = value or ZERO_AMOUNT
    prefix = '+' if value > ZERO_AMOUNT else ''
    return f'{prefix}{_format_money(value)}'


def _format_percent(value):
    if value is None:
        return 'н/д'
    return f'{value.quantize(Decimal("0.01"))}%'


def _default_portfolio_for_user(user):
    portfolio = InvestmentPortfolio.objects.filter(user=user, is_default=True).first()
    if portfolio is not None:
        return portfolio
    return InvestmentPortfolio.objects.filter(user=user).order_by('name').first()


def _table_number(value, *, signed=False, percent=False):
    if value is None:
        return 'н/д'
    value = value.quantize(Decimal('0.1') if percent else Decimal('1'), rounding=ROUND_HALF_UP)
    if value == ZERO_AMOUNT:
        value = abs(value)
    prefix = '+' if signed and value > ZERO_AMOUNT else ''
    if percent:
        return f'{prefix}{value:.1f}%'
    return prefix + f'{int(value):,}'.replace(',', ' ')


def _html_table(headers, rows):
    widths = [max(len(str(row[index])) for row in [headers, *rows]) for index in range(len(headers))]
    lines = []
    for row in [headers, *rows]:
        lines.append(' '.join(
            str(value).ljust(widths[index]) if index == 0 else str(value).rjust(widths[index])
            for index, value in enumerate(row)
        ).rstrip())
    return '<pre>' + html.escape('\n'.join(lines)) + '</pre>'


def build_portfolio_report_text(portfolio):
    totals = calculate_portfolio_totals(
        portfolio,
        as_of=timezone.now(),
        price_max_age_days=getattr(settings, 'SCHEDULED_JOBS_MARKET_MAX_AGE_DAYS', 2),
        include_targets=True,
    )
    positions = sorted(
        totals.get('positions') or [],
        key=lambda item: item.get('current_value_usd') or ZERO_AMOUNT,
        reverse=True,
    )
    positions = [
        position for position in positions
        if ((position.get('quantity') or ZERO_AMOUNT) != ZERO_AMOUNT
            or position.get('target_allocation_percent') is not None
            or (position.get('realized_pl_usd') or ZERO_AMOUNT) != ZERO_AMOUNT)
    ]

    complete = totals.get('valuation_complete', True)
    allocations_complete = complete and (totals.get('current_value_usd') or ZERO_AMOUNT) > ZERO_AMOUNT
    valuation_label = 'Стоимость' if complete else 'Стоимость (неполная)'
    profit_label = 'P/L' if complete else 'P/L (неполный)'
    lines = [
        f'💼 {html.escape(portfolio.name)}',
        f'{valuation_label}: {_format_money(totals.get("current_value_usd"))}',
        f'{profit_label}: {_format_signed_money(totals.get("total_pl_usd"))} ({_format_percent(totals.get("return_percent"))})',
        f'Себестоимость: {_format_money(totals.get("cost_basis_usd"))}',
        f'Реализованный P/L: {_format_signed_money(totals.get("realized_pl_usd"))}',
    ]

    latest_price_at = totals.get('latest_price_at')
    if latest_price_at is not None:
        lines.append(f'Цены: {timezone.localtime(latest_price_at).strftime("%d.%m.%Y %H:%M")}')
    if not complete:
        lines.append('⚠️ Есть активы без актуальной цены. Доли и отклонения — н/д.')

    if positions:
        allocations, valuations, rebalancing, outside_tolerance = [], [], [], []
        for position in positions:
            ticker = ' '.join((position.get('instrument_ticker') or '').split())
            deviation = position.get('allocation_deviation_percent') if allocations_complete else None
            deviation_text = _table_number(deviation, signed=True, percent=True)
            allocations.append([
                ticker, _table_number(position.get('allocation_percent') if allocations_complete else None, percent=True),
                _table_number(position.get('target_allocation_percent'), percent=True),
                deviation_text.removesuffix('%'),
            ])
            has_quantity = (position.get('quantity') or ZERO_AMOUNT) != ZERO_AMOUNT
            value = position.get('current_value_usd') if has_quantity else ZERO_AMOUNT
            price_missing = has_quantity and value is None
            valuations.append([
                ticker, _table_number(value),
                _table_number(None if price_missing else position.get('total_pl_usd'), signed=True),
                _table_number(None if price_missing else position.get('return_percent'), signed=True, percent=True),
            ])
            can_rebalance = allocations_complete and position.get('target_allocation_percent') is not None
            action = position.get('rebalance_action') if can_rebalance else None
            amount = position.get('rebalance_amount_usd') if can_rebalance else None
            rebalancing.append([
                ticker, {'buy': 'Докупить', 'sell': 'Продать', 'hold': 'Держать'}.get(action, 'н/д'),
                _format_money(amount).removesuffix(' $') if amount is not None else 'н/д',
            ])
            if allocations_complete and position.get('is_within_tolerance') is False:
                outside_tolerance.append(ticker)
        lines.extend(['', 'Распределение:', _html_table(['Актив', 'Доля', 'Норма', 'Δ п.п.'], allocations),
                      'Норма — целевая доля; Δ = факт − норма, п.п.', '+ перевес, − недовес.'])
        if outside_tolerance:
            lines.append('Вне допуска: ' + html.escape(', '.join(outside_tolerance)))
        lines.extend(['', 'Стоимость и результат, USD:',
                      _html_table(['Актив', 'Сумма $', 'P/L $', 'P/L %'], valuations)])
        lines.extend(['', 'К целевым долям:', _html_table(['Актив', 'Действие', 'Сумма $'], rebalancing),
                      'До нормы при текущей стоимости портфеля, без ввода/вывода средств и комиссий.'])
    else:
        lines.append('Нет позиций и целевых долей.')

    return '\n'.join(lines)


def _report_messages(text, *, limit=4000):
    """Keep generated HTML/pre blocks valid and repeat table headers on each page."""
    pieces = []
    for block in re.split(r'(<pre>.*?</pre>)', text, flags=re.S):
        if not block.strip():
            continue
        if not block.startswith('<pre>'):
            # Narrative can include many tickers (e.g. the out-of-tolerance list).
            for line in block.strip().splitlines():
                if len(line) > limit:
                    # Escaped text is split only on whitespace, never inside an HTML entity.
                    words, current = line.split(), ''
                    for word in words:
                        if current and len(current) + len(word) + 1 > limit:
                            pieces.append(current)
                            current = ''
                        current = (current + ' ' + word).strip()
                    pieces.append(current)
                else:
                    pieces.append(line)
            continue
        header, *rows = block[5:-6].splitlines()
        page = [header]
        for row in rows:
            if len('<pre>' + '\n'.join([*page, row]) + '</pre>') > limit:
                pieces.append('<pre>' + '\n'.join(page) + '</pre>')
                page = [header]
            page.append(row)
        pieces.append('<pre>' + '\n'.join(page) + '</pre>')
    message = ''
    for piece in pieces:
        candidate = message + '\n' + piece if message else piece
        if len(candidate) > limit:
            yield message
            message = piece
        else:
            message = candidate
    if message:
        yield message


def _telegram_api_url(method):
    token = getattr(settings, 'AI_TELEGRAM_BOT_TOKEN', '')
    base_url = getattr(settings, 'AI_TELEGRAM_API_BASE_URL', 'https://api.telegram.org').rstrip('/')
    return f'{base_url}/bot{token}/{method}'


def _send_telegram_message(chat_id, text, *, urlopen=None):
    urlopen = urlopen or urllib.request.urlopen
    request = urllib.request.Request(
        _telegram_api_url('sendMessage'),
        data=json.dumps({'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML'}).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        with urlopen(request, timeout=20) as response:
            raw = json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode('utf-8', errors='ignore')
        raise RuntimeError(f'Telegram sendMessage failed: {error_body or exc.reason}') from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f'Telegram sendMessage failed: {exc.reason}') from exc

    if not raw.get('ok', False):
        raise RuntimeError('Telegram sendMessage response is not ok.')
    return raw


def send_portfolio_report_to_telegram(*, urlopen=None):
    if not getattr(settings, 'AI_TELEGRAM_BOT_TOKEN', ''):
        return {
            'sent': 0,
            'skipped': 1,
            'failed': 0,
            'reason': 'telegram_token_missing',
        }

    result = {
        'sent': 0,
        'skipped': 0,
        'failed': 0,
        'recipients': [],
    }
    bindings = (
        TelegramUserBinding.objects
        .select_related('user')
        .filter(user__isnull=False, user__is_active=True)
        .order_by('telegram_user_id')
    )

    for binding in bindings:
        portfolio = _default_portfolio_for_user(binding.user)
        if portfolio is None:
            result['skipped'] += 1
            result['recipients'].append({
                'telegram_user_id': binding.telegram_user_id,
                'status': 'skipped',
                'reason': 'portfolio_missing',
            })
            continue

        try:
            for message in _report_messages(build_portfolio_report_text(portfolio)):
                _send_telegram_message(binding.telegram_chat_id, message, urlopen=urlopen)
        except Exception as exc:
            result['failed'] += 1
            result['recipients'].append({
                'telegram_user_id': binding.telegram_user_id,
                'portfolio_id': str(portfolio.id),
                'status': 'error',
                'error': str(exc),
            })
            continue

        result['sent'] += 1
        result['recipients'].append({
            'telegram_user_id': binding.telegram_user_id,
            'portfolio_id': str(portfolio.id),
            'status': 'sent',
        })

    if not result['recipients']:
        result['skipped'] = 1
        result['reason'] = 'telegram_recipients_missing'
    return result

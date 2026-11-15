import html
import json
import urllib.error
import urllib.request
from decimal import Decimal, ROUND_HALF_UP
from xml.etree import ElementTree

from django.conf import settings
from django.utils import timezone

from investments.models import InvestmentPortfolio
from investments.services import calculate_portfolio_totals
from money.models import TelegramUserBinding


ZERO_AMOUNT = Decimal('0')
# Conservative source-length and block budgets for Rich Messages (32768 / 500).
RICH_MESSAGE_LENGTH = 30000
RICH_MESSAGE_BLOCKS = 450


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
    def table_row(values, tag):
        return '<tr>' + ''.join(
            f'<{tag} align="{"left" if index == 0 else "right"}">{html.escape(str(value))}</{tag}>'
            for index, value in enumerate(values)
        ) + '</tr>'

    return '\n'.join([
        '<table bordered="bordered" striped="striped" compact="compact">',
        table_row(headers, 'th'),
        *(table_row(row, 'td') for row in rows),
        '</table>',
    ])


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
        f'<h3>💼 {html.escape(portfolio.name)}</h3>',
        f'<p><b>{valuation_label}: {_format_money(totals.get("current_value_usd"))}</b><br/>'
        f'<b>{profit_label}: {_format_signed_money(totals.get("total_pl_usd"))} ({_format_percent(totals.get("return_percent"))})</b></p>',
        f'<p>Себестоимость: {_format_money(totals.get("cost_basis_usd"))}<br/>'
        f'Реализованный P/L: {_format_signed_money(totals.get("realized_pl_usd"))}</p>',
    ]

    latest_price_at = totals.get('latest_price_at')
    if latest_price_at is not None:
        lines.append(f'<footer>Цены: {timezone.localtime(latest_price_at).strftime("%d.%m.%Y %H:%M")}</footer>')
    if not complete:
        lines.append('<p>⚠️ Есть активы без актуальной цены. Ребаланс — н/д.</p>')

    if positions:
        rows, outside_tolerance = [], []
        for position in positions:
            ticker = ' '.join((position.get('instrument_ticker') or '').split())
            has_quantity = (position.get('quantity') or ZERO_AMOUNT) != ZERO_AMOUNT
            value = position.get('current_value_usd') if has_quantity else ZERO_AMOUNT
            price_missing = has_quantity and value is None
            can_rebalance = allocations_complete and position.get('target_allocation_percent') is not None
            action = position.get('rebalance_action') if can_rebalance else None
            amount = position.get('rebalance_amount_usd') if can_rebalance else None
            rebalance = 'н/д'
            if amount is not None and action in {'buy', 'sell', 'hold'}:
                signed_amount = -amount if action == 'sell' else amount
                rebalance = _format_signed_money(signed_amount).removesuffix(' $').removesuffix('.00')
            profit = 'н/д' if price_missing else (
                f'{_table_number(position.get("total_pl_usd"), signed=True)} '
                f'({_table_number(position.get("return_percent"), signed=True, percent=True)})'
            )
            rows.append([
                ticker, _table_number(value), profit, rebalance,
            ])
            if allocations_complete and position.get('is_within_tolerance') is False:
                outside_tolerance.append(ticker)
        lines.extend(['<hr/>', _html_table(
            ['Актив', 'Стоимость', 'P/L $ (%)', 'Ребаланс'], rows)])
        if outside_tolerance:
            lines.append('<p>Вне допуска: ' + html.escape(', '.join(outside_tolerance)) + '</p>')
        lines.append(
            '<details><summary>Как читать ребаланс</summary>'
            '<p>Все суммы в USD. Ребаланс: + докупить, − продать, 0 без изменений. '
            'н/д — нет целевой доли или полной положительной оценки портфеля.</p>'
            '<p>При текущей стоимости портфеля, без ввода/вывода средств и комиссий.</p>'
            '</details>'
        )
    else:
        lines.append('<p>Нет позиций и целевых долей.</p>')

    return '\n'.join(lines)


def _block_count(element):
    # Inline styles, line breaks and cells do not count as rich message blocks.
    return sum(node.tag in {'h3', 'p', 'footer', 'hr', 'table', 'tr', 'details'}
               for node in element.iter())


def _split_report_block(block, *, limit, max_blocks):
    def serialize(node):
        return ElementTree.tostring(node, encoding='unicode')

    if block.tag == 'table':
        header, *rows = block
        page = ElementTree.Element('table', block.attrib)
        page.append(header)
        for row in rows:
            page.append(row)
            if len(serialize(page)) > limit or _block_count(page) > max_blocks:
                page.remove(row)
                if len(page) == 1:
                    raise ValueError('A portfolio table row exceeds the rich message limits.')
                yield page
                page = ElementTree.Element('table', block.attrib)
                page.extend([header, row])
                if len(serialize(page)) > limit or _block_count(page) > max_blocks:
                    raise ValueError('A portfolio table row exceeds the rich message limits.')
        yield page
    elif len(serialize(block)) <= limit and _block_count(block) <= max_blocks:
        yield block
    elif block.tag == 'p' and not len(block):
        # The out-of-tolerance list can be longer than a message. Split raw words
        # before escaping, keeping ticker names and HTML entities intact.
        words = (block.text or '').split()
        current = ''
        for word in words:
            if len(html.escape(word)) + len('<p></p>') > limit:
                raise ValueError('A portfolio report word exceeds the rich message limits.')
            candidate = (current + ' ' + word).strip()
            if len(html.escape(candidate)) + len('<p></p>') > limit:
                piece = ElementTree.Element('p')
                piece.text = current
                yield piece
                current = word
            else:
                current = candidate
        if current:
            piece = ElementTree.Element('p')
            piece.text = current
            yield piece
    else:
        raise ValueError('A portfolio report block exceeds the rich message limits.')


def _report_messages(text, *, limit=RICH_MESSAGE_LENGTH, max_blocks=RICH_MESSAGE_BLOCKS):
    """Paginate native tables with repeated headers and intact rich HTML blocks."""
    message, block_count = '', 0
    for block in ElementTree.fromstring('<root>' + text + '</root>'):
        block.tail = None
        for piece in _split_report_block(block, limit=limit, max_blocks=max_blocks):
            rendered = ElementTree.tostring(piece, encoding='unicode')
            count = _block_count(piece)
            candidate = message + '\n' + rendered if message else rendered
            if message and (len(candidate) > limit or block_count + count > max_blocks):
                yield message
                message, block_count = rendered, count
            else:
                message, block_count = candidate, block_count + count
    if message:
        yield message


def _telegram_api_url(method):
    token = getattr(settings, 'AI_TELEGRAM_BOT_TOKEN', '')
    base_url = getattr(settings, 'AI_TELEGRAM_API_BASE_URL', 'https://api.telegram.org').rstrip('/')
    return f'{base_url}/bot{token}/{method}'


def _send_telegram_message(chat_id, text, *, urlopen=None):
    urlopen = urlopen or urllib.request.urlopen
    request = urllib.request.Request(
        _telegram_api_url('sendRichMessage'),
        data=json.dumps({
            'chat_id': chat_id,
            'rich_message': {'html': text, 'skip_entity_detection': True},
        }).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        with urlopen(request, timeout=20) as response:
            raw = json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode('utf-8', errors='ignore')
        raise RuntimeError(f'Telegram sendRichMessage failed: {error_body or exc.reason}') from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f'Telegram sendRichMessage failed: {exc.reason}') from exc

    if not raw.get('ok', False):
        raise RuntimeError('Telegram sendRichMessage response is not ok.')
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

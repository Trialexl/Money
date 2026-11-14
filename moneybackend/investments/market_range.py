"""Read-only aggregation of saved price snapshots; never fetches market data."""
from datetime import timezone as dt_timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext

from django.db.models import Count, Max, Min, Q
from django.db.models.functions import TruncDate

from .models import InstrumentPriceSnapshot


def get_market_range_summary(*, instrument, start, end, period_from, period_to):
    points = InstrumentPriceSnapshot.objects.filter(
        instrument=instrument, captured_at__gte=start, captured_at__lte=end,
    ).order_by()
    stats = points.aggregate(
        min_price_usd=Min('price_usd'), max_price_usd=Max('price_usd'),
        point_count=Count('pk'),
        unique_dates=Count(TruncDate('captured_at', tzinfo=dt_timezone.utc), distinct=True),
        first_at=Min('captured_at'), last_at=Max('captured_at'),
    )
    missing = (end.date() - start.date()).days + 1 - stats['unique_dates']
    result = {
        'found': bool(stats['point_count']), 'detail': None,
        'instrument_id': str(instrument.pk), 'instrument_ticker': instrument.ticker,
        'period_from': period_from, 'period_to': period_to,
        'min_price_usd': stats['min_price_usd'], 'min_price_at': None,
        'max_price_usd': stats['max_price_usd'], 'max_price_at': None,
        'latest_price_usd': None, 'latest_price_at': stats['last_at'],
        'drawdown_from_max_percent': None, 'rise_from_min_percent': None,
        'range_position_percent': None, 'point_count': stats['point_count'],
        'unique_dates': stats['unique_dates'],
        'first_available_date': stats['first_at'].date() if stats['first_at'] else None,
        'last_available_date': stats['last_at'].date() if stats['last_at'] else None,
        'missing_dates_count': missing, 'coverage_complete': missing == 0,
    }
    if not stats['point_count']:
        return {**result, 'found': False, 'detail': 'В указанном периоде нет сохранённых снимков цены.'}

    low, high = stats['min_price_usd'], stats['max_price_usd']
    # Aggregate tied extrema timestamps in the database, without loading rows.
    result.update(points.aggregate(
        min_price_at=Min('captured_at', filter=Q(price_usd=low)),
        max_price_at=Min('captured_at', filter=Q(price_usd=high)),
    ))
    # created_at/pk break ties deterministically when captured_at is identical.
    latest = points.filter(captured_at=stats['last_at']).order_by('-created_at', '-pk').values_list(
        'price_usd', flat=True,
    ).first()
    result['latest_price_usd'] = latest
    with localcontext() as ctx:
        ctx.prec = 60
        ctx.rounding = ROUND_HALF_EVEN
        hundred = Decimal('100')
        quant = Decimal('0.01')
        if high:
            result['drawdown_from_max_percent'] = ((latest / high - 1) * hundred).quantize(quant)
        if low:
            result['rise_from_min_percent'] = ((latest / low - 1) * hundred).quantize(quant)
        if high != low:
            result['range_position_percent'] = ((latest - low) / (high - low) * hundred).quantize(quant)
    return result

"""Benchmark ingestion and strictly stored-data-only range aggregation."""
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext

from django.db import transaction
from django.db.models import Count, Max, Min, Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from .benchmark_provider import MoexBenchmarkProvider
from .models import BenchmarkCoverage, BenchmarkSnapshot, BenchmarkTradingSession, MarketBenchmark
from .price_providers import PriceProviderError


def normalize_period(date_from, date_to):
    def boundary(value):
        if isinstance(value, datetime):
            if timezone.is_naive(value):
                raise ValueError('Use timezone-aware ISO datetimes.')
            return value.astimezone(dt_timezone.utc).date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            parsed = parse_date(value) if len(value) == 10 else parse_datetime(value)
            if parsed is not None:
                return boundary(parsed)
        raise ValueError('Use ISO dates or timezone-aware ISO datetimes.')

    try:
        start, end = boundary(date_from), boundary(date_to)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError('Invalid benchmark period: use ISO dates or timezone-aware ISO datetimes.') from exc
    if start > end:
        raise ValueError('date_to must be on or after date_from (UTC dates).')
    return start, end


def backfill_benchmark_data(*, benchmark_code, date_from, date_to, provider=None):
    start, end = normalize_period(date_from, date_to)
    benchmark = MarketBenchmark.objects.filter(code=benchmark_code.strip().upper(), is_active=True).first()
    if benchmark is None:
        raise ValueError('Active benchmark not found.')
    if benchmark.provider != 'moex' or benchmark.native_unit != 'points':
        raise ValueError('Unsupported benchmark provider or native unit.')
    # The preceding UTC date has fully ended in Moscow as well. No current-day
    # history value can become a canonical close, even if ISS publishes one early.
    end = min(end, timezone.now().astimezone(dt_timezone.utc).date() - timedelta(days=1))
    result = {'benchmark_code': benchmark.code, 'created': 0, 'updated': 0, 'unchanged': 0,
              'expected_trading_days_count': 0, 'point_count': 0,
              'period_from': start.isoformat(), 'period_to': end.isoformat()}
    if start > end:
        return {**result, 'detail': 'No completed UTC dates in the requested period.'}
    history = (provider or MoexBenchmarkProvider()).get_daily_history(benchmark, start, end)
    # Fetch and validate the entire response before the first write. Locking the
    # benchmark serializes concurrent backfills, including overlapping ranges.
    with transaction.atomic():
        MarketBenchmark.objects.select_for_update().get(pk=benchmark.pk)
        for trade_date, value in sorted(history.closes.items()):
            if (trade_date not in history.sessions or not start <= trade_date <= end
                    or not isinstance(value, Decimal) or not value.is_finite() or value <= 0):
                raise PriceProviderError('Invalid native benchmark history.')
            captured_at = datetime.combine(trade_date, time.max, tzinfo=dt_timezone.utc)
            key = f'moex:{benchmark.code}:{trade_date.isoformat()}'
            snapshot, created = BenchmarkSnapshot.objects.get_or_create(
                benchmark=benchmark, trade_date=trade_date,
                defaults={'value': value, 'captured_at': captured_at, 'source': 'moex', 'idempotency_key': key},
            )
            if created:
                result['created'] += 1
            elif snapshot.value != value:
                snapshot.value = value
                snapshot.save(update_fields=['value', 'updated_at'])
                result['updated'] += 1
            else:
                result['unchanged'] += 1
        BenchmarkTradingSession.objects.bulk_create([
            BenchmarkTradingSession(benchmark=benchmark, trade_date=d) for d in sorted(history.sessions)
        ], ignore_conflicts=True)
        # Retain successful calendar intervals; never erase older observations.
        BenchmarkCoverage.objects.get_or_create(benchmark=benchmark, date_from=start, date_to=end)
    return {**result, 'expected_trading_days_count': len(history.sessions), 'point_count': len(history.closes)}


def refresh_benchmark_data(*, benchmark_code, provider=None):
    end = timezone.now().astimezone(dt_timezone.utc).date() - timedelta(days=1)
    benchmark = MarketBenchmark.objects.filter(code=benchmark_code.strip().upper()).first()
    latest = BenchmarkSnapshot.objects.filter(benchmark=benchmark).aggregate(latest=Max('trade_date'))['latest']
    # Recheck recent closes for corrections, and catch up after scheduler outages.
    start = min(latest, end - timedelta(days=14)) if latest else end - timedelta(days=365)
    return backfill_benchmark_data(benchmark_code=benchmark_code, date_from=start, date_to=end, provider=provider)


def _calendar_complete(benchmark, start, end):
    next_date = start
    intervals = BenchmarkCoverage.objects.filter(
        benchmark=benchmark, date_from__lte=end, date_to__gte=start,
    ).order_by('date_from').values_list('date_from', 'date_to')
    for first, last in intervals:
        if first > next_date:
            return False
        if last >= end:
            return True
        next_date = max(next_date, last + timedelta(days=1))
    return False


def get_benchmark_range_summary(*, benchmark_code, date_from, date_to):
    start, end = normalize_period(date_from, date_to)
    code = benchmark_code.strip().upper()
    benchmark = MarketBenchmark.objects.filter(code=code).first()
    result = {
        'benchmark_code': code, 'benchmark_name': benchmark.name if benchmark else None,
        'native_unit': 'points', 'period_from': start.isoformat(), 'period_to': end.isoformat(),
        'min_value': None, 'min_value_at': None, 'max_value': None, 'max_value_at': None,
        'latest_value': None, 'latest_value_at': None, 'drawdown_from_max_percent': None,
        'rise_from_min_percent': None, 'range_position_percent': None, 'point_count': 0,
        'expected_trading_days_count': None, 'missing_trading_days_count': None,
        'first_available_date': None, 'last_available_date': None,
        'coverage_complete': False, 'found': False, 'detail': None,
    }
    if benchmark is None:
        return {**result, 'detail': 'Benchmark not found.'}
    points = BenchmarkSnapshot.objects.filter(benchmark=benchmark, trade_date__gte=start, trade_date__lte=end).order_by()
    stats = points.aggregate(
        min_value=Min('value'), max_value=Max('value'), point_count=Count('pk'),
        first_available_date=Min('trade_date'), last_available_date=Max('trade_date'),
    )
    result.update(stats)
    calendar_complete = _calendar_complete(benchmark, start, end)
    if calendar_complete:
        sessions = BenchmarkTradingSession.objects.filter(benchmark=benchmark, trade_date__gte=start, trade_date__lte=end)
        counts = sessions.aggregate(
            expected_trading_days_count=Count('pk'),
            missing_trading_days_count=Count('pk', filter=~Q(trade_date__in=points.values('trade_date'))),
        )
        result.update(counts)
        result['coverage_complete'] = counts['missing_trading_days_count'] == 0
    else:
        result['detail'] = 'Trading calendar is not verified for the entire period; coverage counts are unknown.'
    if not stats['point_count']:
        result['detail'] = 'No stored benchmark closes in this period.'
        if not calendar_complete:
            result['detail'] += ' Trading calendar is incomplete.'
        return result
    result['found'] = True
    low, high = stats['min_value'], stats['max_value']
    result.update(points.aggregate(
        min_value_at=Min('captured_at', filter=Q(value=low)),
        max_value_at=Min('captured_at', filter=Q(value=high)),
    ))
    latest, latest_at = points.order_by('-captured_at', '-trade_date', '-pk').values_list('value', 'captured_at').first()
    result['latest_value'], result['latest_value_at'] = latest, latest_at
    with localcontext() as ctx:
        ctx.prec = 80
        ctx.rounding = ROUND_HALF_EVEN

        def percent(numerator, denominator):
            return format((numerator / denominator * Decimal('100')).quantize(Decimal('0.01')), '.2f')

        result['drawdown_from_max_percent'] = percent(latest - high, high)
        result['rise_from_min_percent'] = percent(latest - low, low)
        if high != low:
            result['range_position_percent'] = percent(latest - low, high - low)
    return result

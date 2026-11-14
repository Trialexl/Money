from datetime import datetime, time, timezone as dt_timezone
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from django.utils.dateparse import parse_date, parse_datetime

from .models import (
    FxRateSnapshot,
    Instrument,
    InstrumentPriceSnapshot,
    InvestmentAccount,
    InvestmentOperation,
    InvestmentPortfolio,
    InvestmentTargetAllocation,
    SUPPORTED_CURRENCIES,
)
from .services import (
    PRICE_QUANT,
    apply_portfolio_display_currency,
    calculate_instrument_quantity,
    calculate_portfolio_totals,
    calculate_positions,
    display_money_for_date,
    display_unit_price_for_date,
)


def _serialize_decimal(value):
    return f'{value:.2f}' if value is not None else None


def _normalize_currency(value, default='USD'):
    currency = (value or default).strip().upper()
    if currency not in SUPPORTED_CURRENCIES:
        raise serializers.ValidationError(f'Поддерживаются валюты: {", ".join(SUPPORTED_CURRENCIES)}.')
    return currency


def get_default_portfolio(user):
    portfolio = InvestmentPortfolio.objects.filter(user=user, is_default=True).first()
    if portfolio is not None:
        return portfolio
    return InvestmentPortfolio.objects.filter(user=user).order_by('name').first()


class InstrumentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Instrument
        fields = [
            'id',
            'type',
            'ticker',
            'isin',
            'isin_verified',
            'name',
            'provider_symbol',
            'provider_market',
            'provider_board',
            'quote_currency',
            'precision',
            'is_active',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'isin_verified', 'created_at', 'updated_at']

    def validate_ticker(self, value):
        return (value or '').strip().upper()

    def validate_provider_symbol(self, value):
        return (value or '').strip()

    def validate_isin(self, value):
        return (value or '').strip().upper() or None

    def validate_quote_currency(self, value):
        return _normalize_currency(value)


class MarketRangeBoundaryField(serializers.CharField):
    """A UTC calendar date or an exact, timezone-aware ISO timestamp."""

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            if len(value) == 10:
                parsed = parse_date(value)
                if parsed is not None:
                    return parsed
            parsed = parse_datetime(value)
            if parsed is not None and parsed.tzinfo is not None:
                return parsed.astimezone(dt_timezone.utc)
        except (ValueError, OverflowError):
            pass
        raise serializers.ValidationError('Используйте ISO дату YYYY-MM-DD или datetime с часовым поясом.')


class MarketRangeQuerySerializer(serializers.Serializer):
    instrument_id = serializers.UUIDField()
    date_from = MarketRangeBoundaryField()
    date_to = MarketRangeBoundaryField()

    def validate(self, attrs):
        for name, boundary in [('date_from', time.min), ('date_to', time.max)]:
            value = attrs[name]
            attrs['start' if name == 'date_from' else 'end'] = (
                value if isinstance(value, datetime)
                else datetime.combine(value, boundary, tzinfo=dt_timezone.utc)
            )
        if attrs['start'] > attrs['end']:
            raise serializers.ValidationError({'date_to': 'Дата окончания должна быть не раньше даты начала.'})
        return attrs


class MarketRangeSummarySerializer(serializers.Serializer):
    instrument_id = serializers.UUIDField()
    instrument_ticker = serializers.CharField()
    period_from = serializers.CharField()
    period_to = serializers.CharField()
    min_price_usd = serializers.DecimalField(max_digits=24, decimal_places=8, allow_null=True)
    min_price_at = serializers.DateTimeField(allow_null=True, default_timezone=dt_timezone.utc)
    max_price_usd = serializers.DecimalField(max_digits=24, decimal_places=8, allow_null=True)
    max_price_at = serializers.DateTimeField(allow_null=True, default_timezone=dt_timezone.utc)
    latest_price_usd = serializers.DecimalField(max_digits=24, decimal_places=8, allow_null=True)
    latest_price_at = serializers.DateTimeField(allow_null=True, default_timezone=dt_timezone.utc)
    drawdown_from_max_percent = serializers.DecimalField(max_digits=32, decimal_places=2, allow_null=True)
    rise_from_min_percent = serializers.DecimalField(max_digits=32, decimal_places=2, allow_null=True)
    range_position_percent = serializers.DecimalField(max_digits=32, decimal_places=2, allow_null=True)
    point_count = serializers.IntegerField()
    unique_dates = serializers.IntegerField()
    first_available_date = serializers.DateField(allow_null=True)
    last_available_date = serializers.DateField(allow_null=True)
    missing_dates_count = serializers.IntegerField()
    coverage_complete = serializers.BooleanField()
    found = serializers.BooleanField()
    detail = serializers.CharField(allow_null=True)


class InstrumentPriceSnapshotSerializer(serializers.ModelSerializer):
    instrument_ticker = serializers.CharField(source='instrument.ticker', read_only=True)
    instrument_name = serializers.CharField(source='instrument.name', read_only=True)

    class Meta:
        model = InstrumentPriceSnapshot
        fields = [
            'id',
            'instrument',
            'instrument_ticker',
            'instrument_name',
            'captured_at',
            'price',
            'price_currency',
            'fx_rate_to_usd',
            'price_usd',
            'source',
            'idempotency_key',
            'created_at',
        ]
        read_only_fields = ['id', 'instrument_ticker', 'instrument_name', 'created_at']
        extra_kwargs = {
            'price_usd': {'required': False},
            'source': {'required': False},
        }

    def validate_price_currency(self, value):
        return _normalize_currency(value)

    def validate_source(self, value):
        return (value or InstrumentPriceSnapshot.SOURCE_MANUAL).strip()

    def validate(self, attrs):
        price = attrs.get('price') if 'price' in attrs else getattr(self.instance, 'price', None)
        fx_rate_to_usd = attrs.get('fx_rate_to_usd') if 'fx_rate_to_usd' in attrs else getattr(self.instance, 'fx_rate_to_usd', Decimal('1'))
        price_usd = attrs.get('price_usd') if 'price_usd' in attrs else getattr(self.instance, 'price_usd', None)

        if price is None or price <= 0:
            raise serializers.ValidationError({'price': 'Укажите положительную цену.'})
        if fx_rate_to_usd is None or fx_rate_to_usd <= 0:
            raise serializers.ValidationError({'fx_rate_to_usd': 'Укажите положительный курс к USD.'})

        should_recalculate_price_usd = (
            price_usd is None or price_usd <= 0 or 'price' in attrs or 'fx_rate_to_usd' in attrs
        )
        if should_recalculate_price_usd:
            attrs['price_usd'] = (price * fx_rate_to_usd).quantize(PRICE_QUANT)
        elif price_usd <= 0:
            raise serializers.ValidationError({'price_usd': 'Укажите положительную цену в USD.'})

        return attrs


class FxRateSnapshotSerializer(serializers.ModelSerializer):
    class Meta:
        model = FxRateSnapshot
        fields = [
            'id',
            'captured_at',
            'base_currency',
            'quote_currency',
            'rate',
            'source',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']
        extra_kwargs = {
            'source': {'required': False},
            'quote_currency': {'required': False},
        }

    def validate_base_currency(self, value):
        return _normalize_currency(value, default='')

    def validate_quote_currency(self, value):
        return _normalize_currency(value)

    def validate_source(self, value):
        return (value or FxRateSnapshot.SOURCE_MANUAL).strip()

    def validate(self, attrs):
        rate = attrs.get('rate') if 'rate' in attrs else getattr(self.instance, 'rate', None)
        if not attrs.get('base_currency') and self.instance is None:
            raise serializers.ValidationError({'base_currency': 'Укажите базовую валюту.'})
        if rate is None or rate <= 0:
            raise serializers.ValidationError({'rate': 'Укажите положительный курс.'})
        return attrs


class InvestmentPortfolioSerializer(serializers.ModelSerializer):
    user = serializers.UUIDField(source='user_id', read_only=True)

    class Meta:
        model = InvestmentPortfolio
        fields = [
            'id',
            'user',
            'name',
            'base_currency',
            'project',
            'is_default',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'user', 'base_currency', 'created_at', 'updated_at']


class InvestmentAccountSerializer(serializers.ModelSerializer):
    portfolio_name = serializers.CharField(source='portfolio.name', read_only=True)

    class Meta:
        model = InvestmentAccount
        fields = [
            'id',
            'portfolio',
            'portfolio_name',
            'name',
            'type',
            'currency',
            'hidden',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'portfolio_name', 'created_at', 'updated_at']

    def validate_portfolio(self, portfolio):
        request = self.context.get('request')
        if request and not request.user.is_staff and portfolio.user_id != request.user.id:
            raise serializers.ValidationError('Портфель недоступен.')
        return portfolio

    def validate_currency(self, value):
        return _normalize_currency(value)


class InvestmentTargetAllocationSerializer(serializers.ModelSerializer):
    portfolio_name = serializers.CharField(source='portfolio.name', read_only=True)
    instrument_ticker = serializers.CharField(source='instrument.ticker', read_only=True)
    instrument_name = serializers.CharField(source='instrument.name', read_only=True)

    class Meta:
        model = InvestmentTargetAllocation
        fields = [
            'id',
            'portfolio',
            'portfolio_name',
            'instrument',
            'instrument_ticker',
            'instrument_name',
            'target_percent',
            'tolerance_percent',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'portfolio_name', 'instrument_ticker', 'instrument_name', 'created_at', 'updated_at']

    def validate_portfolio(self, portfolio):
        request = self.context.get('request')
        if request and not request.user.is_staff and portfolio.user_id != request.user.id:
            raise serializers.ValidationError('Портфель недоступен.')
        return portfolio

    def validate(self, attrs):
        portfolio = attrs.get('portfolio') or getattr(self.instance, 'portfolio', None)
        target_percent = attrs.get('target_percent') if 'target_percent' in attrs else getattr(self.instance, 'target_percent', None)
        tolerance_percent = attrs.get('tolerance_percent') if 'tolerance_percent' in attrs else getattr(self.instance, 'tolerance_percent', None)

        if target_percent is None or target_percent <= 0 or target_percent > 100:
            raise serializers.ValidationError({'target_percent': 'Целевая доля должна быть больше 0 и не больше 100.'})
        if tolerance_percent is None or tolerance_percent < 0 or tolerance_percent > 100:
            raise serializers.ValidationError({'tolerance_percent': 'Допуск должен быть от 0 до 100.'})
        if portfolio is not None:
            allocations = InvestmentTargetAllocation.objects.filter(portfolio=portfolio)
            if self.instance is not None and self.instance.pk:
                allocations = allocations.exclude(pk=self.instance.pk)
            total_percent = sum((allocation.target_percent for allocation in allocations), Decimal('0')) + target_percent
            if total_percent > Decimal('100'):
                raise serializers.ValidationError({'target_percent': 'Сумма целевых долей портфеля не должна превышать 100%.'})
        return attrs


class InvestmentOperationSerializer(serializers.ModelSerializer):
    portfolio_name = serializers.CharField(source='portfolio.name', read_only=True)
    account_name = serializers.CharField(source='account.name', read_only=True)
    account_to_name = serializers.CharField(source='account_to.name', read_only=True)
    instrument_ticker = serializers.CharField(source='instrument.ticker', read_only=True)
    instrument_name = serializers.CharField(source='instrument.name', read_only=True)
    display_currency = serializers.SerializerMethodField()
    fx_rate_to_display = serializers.SerializerMethodField()
    fx_rate_at = serializers.SerializerMethodField()
    price_display = serializers.SerializerMethodField()
    amount_display = serializers.SerializerMethodField()
    fee_display = serializers.SerializerMethodField()

    class Meta:
        model = InvestmentOperation
        fields = [
            'id',
            'number',
            'date',
            'portfolio',
            'portfolio_name',
            'account',
            'account_name',
            'account_to',
            'account_to_name',
            'instrument',
            'instrument_ticker',
            'instrument_name',
            'operation_type',
            'quantity',
            'price_usd',
            'amount_usd',
            'fee_usd',
            'display_currency',
            'fx_rate_to_display',
            'fx_rate_at',
            'price_display',
            'amount_display',
            'fee_display',
            'comment',
            'idempotency_key',
            'deleted',
            'posted',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'number',
            'portfolio_name',
            'account_name',
            'account_to_name',
            'instrument_ticker',
            'instrument_name',
            'display_currency',
            'fx_rate_to_display',
            'fx_rate_at',
            'price_display',
            'amount_display',
            'fee_display',
            'created_at',
            'updated_at',
        ]
        extra_kwargs = {
            'portfolio': {'required': False},
        }

    def _display_currency(self):
        request = self.context.get('request')
        value = request.query_params.get('display_currency') if request is not None else None
        return _normalize_currency(value or 'USD')

    def _display_values(self, obj):
        cache_name = '_operation_display_cache'
        if not hasattr(self, cache_name):
            setattr(self, cache_name, {})
        cache = getattr(self, cache_name)
        currency = self._display_currency()
        cache_key = (obj.pk, currency)
        if cache_key not in cache:
            amount_info = display_money_for_date(obj.amount_usd, obj.date, currency)
            price_info = display_unit_price_for_date(obj.price_usd, obj.date, currency) if obj.price_usd is not None else {
                'amount_display': None,
            }
            fee_info = display_money_for_date(obj.fee_usd, obj.date, currency)
            cache[cache_key] = {
                'display_currency': amount_info['display_currency'],
                'fx_rate_to_display': amount_info['fx_rate_to_display'],
                'fx_rate_at': amount_info['fx_rate_at'],
                'price_display': price_info['amount_display'],
                'amount_display': amount_info['amount_display'],
                'fee_display': fee_info['amount_display'],
            }
        return cache[cache_key]

    def get_display_currency(self, obj) -> str:
        return self._display_values(obj)['display_currency']

    def get_fx_rate_to_display(self, obj) -> Decimal | None:
        return self._display_values(obj)['fx_rate_to_display']

    def get_fx_rate_at(self, obj) -> datetime | None:
        return self._display_values(obj)['fx_rate_at']

    def get_price_display(self, obj) -> Decimal | None:
        return self._display_values(obj)['price_display']

    def get_amount_display(self, obj) -> Decimal | None:
        return self._display_values(obj)['amount_display']

    def get_fee_display(self, obj) -> Decimal | None:
        return self._display_values(obj)['fee_display']

    def validate(self, attrs):
        request = self.context.get('request')
        user = getattr(request, 'user', None)

        portfolio = attrs.get('portfolio') or getattr(self.instance, 'portfolio', None)
        account = attrs.get('account') or getattr(self.instance, 'account', None)
        account_to = attrs.get('account_to') if 'account_to' in attrs else getattr(self.instance, 'account_to', None)

        if portfolio is None:
            if account is not None:
                portfolio = account.portfolio
                attrs['portfolio'] = portfolio
            elif user and user.is_authenticated:
                portfolio = get_default_portfolio(user)
                if portfolio is not None:
                    attrs['portfolio'] = portfolio

        if portfolio is None:
            raise serializers.ValidationError({'portfolio': 'Укажите портфель.'})

        if user and user.is_authenticated and not user.is_staff and portfolio.user_id != user.id:
            raise serializers.ValidationError({'portfolio': 'Портфель недоступен.'})
        if account is not None and account.portfolio_id != portfolio.id:
            raise serializers.ValidationError({'account': 'Счет должен принадлежать портфелю операции.'})
        if account_to is not None and account_to.portfolio_id != portfolio.id:
            raise serializers.ValidationError({'account_to': 'Счет-получатель должен принадлежать портфелю операции.'})

        probe = InvestmentOperation(
            **{
                field.name: getattr(self.instance, field.name)
                for field in InvestmentOperation._meta.fields
                if self.instance is not None and field.name != 'id'
            }
        ) if self.instance is not None else InvestmentOperation()

        for key, value in {**attrs, 'portfolio': portfolio}.items():
            setattr(probe, key, value)

        try:
            probe.clean()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict)

        operation_type = attrs.get('operation_type') or getattr(self.instance, 'operation_type', None)
        instrument = attrs.get('instrument') or getattr(self.instance, 'instrument', None)
        quantity = attrs.get('quantity') if 'quantity' in attrs else getattr(self.instance, 'quantity', None)
        operation_date = attrs.get('date') if 'date' in attrs else getattr(self.instance, 'date', None)
        if operation_type == InvestmentOperation.TYPE_SELL and instrument is not None and quantity is not None:
            available_quantity = calculate_instrument_quantity(
                portfolio,
                instrument,
                exclude_operation=self.instance,
                as_of=operation_date,
            )
            if quantity > available_quantity:
                raise serializers.ValidationError({
                    'quantity': f'Продажа превышает текущий остаток: доступно {available_quantity}.'
                })

        return attrs


class InvestmentPositionSerializer(serializers.Serializer):
    instrument_id = serializers.UUIDField()
    instrument_ticker = serializers.CharField()
    instrument_name = serializers.CharField()
    quantity = serializers.DecimalField(max_digits=24, decimal_places=10)
    cost_basis_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    average_buy_price_usd = serializers.DecimalField(max_digits=24, decimal_places=8)
    latest_price_usd = serializers.DecimalField(max_digits=24, decimal_places=8, allow_null=True)
    latest_price_at = serializers.DateTimeField(allow_null=True)
    current_value_usd = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    realized_pl_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    unrealized_pl_usd = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    total_pl_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    return_percent = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)
    bought_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    sold_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    display_currency = serializers.CharField(required=False)
    fx_rate_to_display = serializers.DecimalField(max_digits=18, decimal_places=8, allow_null=True, required=False)
    fx_rate_at = serializers.DateTimeField(allow_null=True, required=False)
    display_valuation_complete = serializers.BooleanField(required=False)
    cost_basis_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    average_buy_price_display = serializers.DecimalField(max_digits=24, decimal_places=8, allow_null=True, required=False)
    latest_price_display = serializers.DecimalField(max_digits=24, decimal_places=8, allow_null=True, required=False)
    current_value_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    realized_pl_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    unrealized_pl_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    total_pl_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    bought_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    sold_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    allocation_percent = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)
    target_allocation_percent = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)
    tolerance_percent = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)
    allocation_deviation_percent = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)
    target_value_usd = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    allocation_deviation_usd = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    rebalance_action = serializers.CharField(allow_null=True)
    rebalance_amount_usd = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    rebalance_to_threshold_action = serializers.CharField(allow_null=True)
    rebalance_to_threshold_amount_usd = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    is_within_tolerance = serializers.BooleanField(allow_null=True)


class InvestmentPortfolioOverviewSerializer(serializers.Serializer):
    portfolio = InvestmentPortfolioSerializer()
    cost_basis_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    current_value_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    realized_pl_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    unrealized_pl_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    total_pl_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    return_percent = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)
    valuation_complete = serializers.BooleanField()
    bought_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    sold_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    display_currency = serializers.CharField(required=False)
    fx_rate_to_display = serializers.DecimalField(max_digits=18, decimal_places=8, allow_null=True, required=False)
    fx_rate_at = serializers.DateTimeField(allow_null=True, required=False)
    display_valuation_complete = serializers.BooleanField(required=False)
    cost_basis_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    current_value_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    realized_pl_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    unrealized_pl_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    total_pl_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    bought_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    sold_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True, required=False)
    largest_asset = InvestmentPositionSerializer(allow_null=True)
    latest_price_at = serializers.DateTimeField(allow_null=True)
    positions = InvestmentPositionSerializer(many=True)


class InvestmentPerformancePointSerializer(serializers.Serializer):
    label = serializers.CharField()
    date = serializers.DateField()
    period_start = serializers.DateField(allow_null=True)
    period_end = serializers.DateField()
    cost_basis_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    current_value_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    realized_pl_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    unrealized_pl_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    total_pl_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    bought_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    sold_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    valuation_complete = serializers.BooleanField()
    missing_reason = serializers.CharField(allow_null=True, required=False)
    display_currency = serializers.CharField()
    fx_rate_to_display = serializers.DecimalField(max_digits=18, decimal_places=8, allow_null=True)
    fx_rate_at = serializers.DateTimeField(allow_null=True)
    display_valuation_complete = serializers.BooleanField()
    cost_basis_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    current_value_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    realized_pl_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    unrealized_pl_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    total_pl_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    bought_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)
    sold_display = serializers.DecimalField(max_digits=18, decimal_places=2, allow_null=True)


class InvestmentInstrumentPerformanceSeriesSerializer(serializers.Serializer):
    instrument_id = serializers.UUIDField()
    instrument_ticker = serializers.CharField()
    instrument_name = serializers.CharField()
    points = InvestmentPerformancePointSerializer(many=True)
    missing_points = InvestmentPerformancePointSerializer(many=True)


class InvestmentPerformanceSerializer(serializers.Serializer):
    portfolio_id = serializers.UUIDField()
    date_from = serializers.DateField()
    date_to = serializers.DateField()
    group_by = serializers.CharField()
    display_currency = serializers.CharField()
    scope = serializers.CharField()
    opening = InvestmentPerformancePointSerializer()
    points = InvestmentPerformancePointSerializer(many=True)
    instrument_series = InvestmentInstrumentPerformanceSeriesSerializer(many=True)


class InvestmentRebalanceStatusSerializer(serializers.Serializer):
    portfolio_id = serializers.UUIDField()
    current_value_usd = serializers.DecimalField(max_digits=18, decimal_places=2)
    positions = InvestmentPositionSerializer(many=True)
    disclaimer = serializers.CharField()


def serialize_portfolio_overview(portfolio, *, display_currency='USD'):
    totals = calculate_portfolio_totals(portfolio)
    return {
        'portfolio': InvestmentPortfolioSerializer(portfolio).data,
        **apply_portfolio_display_currency(portfolio, totals, display_currency=display_currency),
    }

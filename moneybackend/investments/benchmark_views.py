from datetime import timezone as dt_timezone

from drf_spectacular.utils import extend_schema
from rest_framework import permissions, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from .benchmarks import backfill_benchmark_data, get_benchmark_range_summary, normalize_period, refresh_benchmark_data
from .price_providers import PriceProviderError


class BenchmarkCodeSerializer(serializers.Serializer):
    benchmark_code = serializers.RegexField(r'^[A-Za-z0-9_\-]{1,32}$')


class BenchmarkRangeQuerySerializer(BenchmarkCodeSerializer):
    date_from = serializers.CharField()
    date_to = serializers.CharField()

    def validate(self, attrs):
        try:
            attrs['date_from'], attrs['date_to'] = normalize_period(attrs['date_from'], attrs['date_to'])
        except ValueError as exc:
            raise serializers.ValidationError({'date_to': str(exc)}) from exc
        return attrs


class BenchmarkRangeSummarySerializer(serializers.Serializer):
    benchmark_code = serializers.CharField()
    benchmark_name = serializers.CharField(allow_null=True)
    native_unit = serializers.ChoiceField(choices=['points'])
    period_from = serializers.CharField()
    period_to = serializers.CharField()
    min_value = serializers.DecimalField(max_digits=32, decimal_places=12, allow_null=True)
    min_value_at = serializers.DateTimeField(allow_null=True, default_timezone=dt_timezone.utc)
    max_value = serializers.DecimalField(max_digits=32, decimal_places=12, allow_null=True)
    max_value_at = serializers.DateTimeField(allow_null=True, default_timezone=dt_timezone.utc)
    latest_value = serializers.DecimalField(max_digits=32, decimal_places=12, allow_null=True)
    latest_value_at = serializers.DateTimeField(allow_null=True, default_timezone=dt_timezone.utc)
    drawdown_from_max_percent = serializers.CharField(allow_null=True)
    rise_from_min_percent = serializers.CharField(allow_null=True)
    range_position_percent = serializers.CharField(allow_null=True)
    point_count = serializers.IntegerField()
    expected_trading_days_count = serializers.IntegerField(allow_null=True)
    missing_trading_days_count = serializers.IntegerField(allow_null=True)
    first_available_date = serializers.DateField(allow_null=True)
    last_available_date = serializers.DateField(allow_null=True)
    coverage_complete = serializers.BooleanField()
    found = serializers.BooleanField()
    detail = serializers.CharField(allow_null=True)


class BenchmarkScopePermission(permissions.IsAuthenticated):
    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        # Respect delegated MCP scopes also when calling REST directly. Regular
        # authenticated application sessions retain existing REST permissions.
        if request.auth is not None and 'mcp_scopes' in request.auth:
            required = 'frontmoney.read' if request.method == 'GET' else 'frontmoney.write'
            return required in request.auth['mcp_scopes']
        return True


class MarketBenchmarkViewSet(viewsets.GenericViewSet):
    permission_classes = [BenchmarkScopePermission]
    serializer_class = BenchmarkRangeQuerySerializer

    @extend_schema(parameters=[BenchmarkRangeQuerySerializer], responses={200: BenchmarkRangeSummarySerializer},
                   description='Stored native benchmark closes only. Inclusive UTC calendar dates; no network or writes.')
    @action(detail=False, methods=['get'], url_path='range-summary')
    def range_summary(self, request):
        query = BenchmarkRangeQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        result = get_benchmark_range_summary(**query.validated_data)
        return Response(BenchmarkRangeSummarySerializer(result).data)

    def _ingest(self, request, serializer_class, service):
        query = serializer_class(data=request.data)
        query.is_valid(raise_exception=True)
        try:
            return Response(service(**query.validated_data))
        except ValueError as exc:
            raise serializers.ValidationError({'detail': str(exc)}) from exc
        except PriceProviderError:
            # Transport exceptions can contain proxy credentials. Never return
            # or log their chained messages in an API response.
            return Response({'detail': 'MOEX benchmark provider failed; stored data was preserved.'}, status=502)

    @extend_schema(request=BenchmarkRangeQuerySerializer, responses={200: dict})
    @action(detail=False, methods=['post'])
    def backfill(self, request):
        return self._ingest(request, BenchmarkRangeQuerySerializer, backfill_benchmark_data)

    @extend_schema(request=BenchmarkCodeSerializer, responses={200: dict})
    @action(detail=False, methods=['post'])
    def refresh(self, request):
        return self._ingest(request, BenchmarkCodeSerializer, refresh_benchmark_data)

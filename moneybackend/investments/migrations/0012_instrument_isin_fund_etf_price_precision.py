from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('investments', '0011_add_bond_instrument_type'),
    ]

    operations = [
        migrations.AddField(
            model_name='instrument',
            name='isin',
            field=models.CharField(blank=True, max_length=12, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='instrument',
            name='isin_verified',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='instrumentpricesnapshot',
            name='idempotency_key',
            field=models.CharField(blank=True, max_length=64, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='instrument',
            name='provider_board',
            field=models.CharField(blank=True, default='', max_length=20),
        ),
        migrations.AddField(
            model_name='instrument',
            name='provider_market',
            field=models.CharField(blank=True, default='', max_length=20),
        ),
        migrations.AddField(
            model_name='investmentoperation',
            name='idempotency_key',
            field=models.CharField(blank=True, max_length=64, null=True, unique=True),
        ),
        migrations.AlterField(
            model_name='instrument',
            name='type',
            field=models.CharField(
                choices=[
                    ('crypto', 'Криптовалюта'),
                    ('stock', 'Акция'),
                    ('bond', 'Облигация'),
                    ('fund', 'Фонд'),
                    ('etf', 'ETF'),
                ],
                default='crypto',
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name='instrumentpricesnapshot',
            name='price_usd',
            field=models.DecimalField(decimal_places=8, max_digits=24),
        ),
    ]

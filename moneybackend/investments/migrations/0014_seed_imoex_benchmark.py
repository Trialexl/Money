from django.db import migrations


def seed_imoex(apps, schema_editor):
    apps.get_model('investments', 'MarketBenchmark').objects.using(schema_editor.connection.alias).get_or_create(
        code='IMOEX', defaults={
            'name': 'MOEX Russia Index', 'provider': 'moex', 'engine': 'stock',
            'market': 'index', 'board': 'SNDX', 'native_unit': 'points',
            'precision': 2, 'is_active': True,
        },
    )


class Migration(migrations.Migration):
    dependencies = [('investments', '0013_benchmark_daily_history')]
    operations = [migrations.RunPython(seed_imoex, migrations.RunPython.noop)]

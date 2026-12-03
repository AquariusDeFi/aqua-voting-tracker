from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('voting', '0011_auto_20261203_1107'),
    ]

    operations = [
        migrations.AddField(
            model_name='contractvotefeed',
            name='registry_ready',
            field=models.BooleanField(default=False),
        ),
        migrations.CreateModel(
            name='ContractMarketRegistration',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('first_asset', models.CharField(max_length=56)),
                ('second_asset', models.CharField(max_length=56)),
                ('market_key', models.CharField(max_length=56)),
                ('registered_at', models.PositiveBigIntegerField()),
                ('feed', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='voting.contractvotefeed')),
            ],
            options={
                'unique_together': {('feed', 'market_key'), ('feed', 'first_asset', 'second_asset')},
            },
        ),
    ]

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('voting', '0011_vote_market_claimed_idx')]
    operations = [
        migrations.CreateModel(
            name='VoteIngestion',
            fields=[
                ('network_id', models.CharField(max_length=64, primary_key=True, serialize=False)),
                ('cursor', models.CharField(max_length=64)),
                ('started_at', models.DateTimeField()),
                ('processed_at', models.DateTimeField()),
            ],
        ),
    ]

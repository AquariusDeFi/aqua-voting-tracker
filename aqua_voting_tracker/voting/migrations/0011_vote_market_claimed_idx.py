from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction. It does not block reads or writes of the table.
    atomic = False

    dependencies = [
        ('voting', '0010_votingsnapshot_whitelisted_for_rewards'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='vote',
            index=models.Index(fields=['market_key', 'claimed_back_at'], name='voting_vote_market_claimed_idx'),
        ),
    ]

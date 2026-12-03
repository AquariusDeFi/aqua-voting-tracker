from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('voting', '0010_votingsnapshot_whitelisted_for_rewards'),
    ]

    operations = [
        migrations.CreateModel(
            name='ContractVoteFeed',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('network', models.CharField(max_length=64)),
                ('contract', models.CharField(max_length=56)),
                ('last_ledger', models.PositiveBigIntegerField(default=0)),
                ('last_cursor', models.PositiveBigIntegerField(default=0)),
            ],
            options={
                'unique_together': {('network', 'contract')},
            },
        ),
        migrations.CreateModel(
            name='ContractVoteClose',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('sequence', models.PositiveBigIntegerField()),
                ('closed_at', models.PositiveBigIntegerField()),
                ('ledger_hash', models.CharField(max_length=64)),
                ('feed', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='voting.contractvotefeed')),
            ],
        ),
        migrations.CreateModel(
            name='ContractVoteRevision',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('cursor', models.PositiveBigIntegerField()),
                ('ledger', models.PositiveBigIntegerField()),
                ('voter', models.CharField(max_length=56)),
                ('lane', models.CharField(max_length=8)),
                ('votes', models.JSONField()),
                ('curve', models.JSONField(null=True)),
                ('feed', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='voting.contractvotefeed')),
            ],
            options={
                'unique_together': {('feed', 'cursor'), ('feed', 'voter', 'lane', 'ledger')},
            },
        ),
        migrations.AddIndex(
            model_name='contractvoteclose',
            index=models.Index(fields=['feed', 'closed_at'], name='voting_cont_feed_id_3977b1_idx'),
        ),
        migrations.AlterUniqueTogether(
            name='contractvoteclose',
            unique_together={('feed', 'sequence')},
        ),
    ]

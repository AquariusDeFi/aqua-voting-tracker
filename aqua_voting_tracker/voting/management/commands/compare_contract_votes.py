import json
from datetime import datetime, timezone

from django.core.management import BaseCommand, CommandError

from aqua_voting_tracker.voting.contract_votes import (
    STROOPS,
    configured_feed,
    current_revisions,
    lane_assets,
    market_mapping,
    market_votes,
)
from aqua_voting_tracker.voting.marketkeys import get_marketkeys_provider
from aqua_voting_tracker.voting.models import Vote
from aqua_voting_tracker.voting.services.contract_vote_comparison import compare_votes


class Command(BaseCommand):
    help = 'Compare indexed Market weights with raw Classic votes and an independent lane power snapshot.'

    def add_arguments(self, parser):
        parser.add_argument('power_snapshot', help='JSON containing network_id, ledger, ledger_hash, and lanes.')

    def handle(self, *args, **opts):
        with open(opts['power_snapshot']) as source:
            evidence = json.load(source)
        feed = configured_feed().get()
        close = feed.contractvoteclose_set.get(sequence=evidence['ledger'])
        if evidence['network_id'] != feed.network or evidence['ledger_hash'] != close.ledger_hash:
            raise CommandError('Voting power evidence does not match the indexed network and ledger.')
        powers = {(row['voter'], row['lane']): row['power_stroops'] for row in evidence['lanes']}
        if len(powers) != len(evidence['lanes']):
            raise CommandError('Duplicate voting lanes in power evidence.')
        at = datetime.fromtimestamp(close.closed_at, tz=timezone.utc)
        aggregate = market_votes(at)
        actual = {market: int(stats[0]['market_total'] * STROOPS) for market, stats in aggregate.items()}
        classic = Vote.objects.filter_exist_at(at).values_list('voting_account', 'market_key', 'asset', 'amount')
        rows = ((voter, key, asset, int(value * STROOPS)) for voter, key, asset, value in classic.iterator())
        registry = market_mapping(get_marketkeys_provider())
        mapped = {key for key, registered in registry.values() if registered <= close.closed_at}
        report = compare_votes(rows, powers, mapped, {asset: lane for lane, asset in lane_assets().items()}, actual)
        unknown = 0
        multi = 0
        for revision in current_revisions(close).iterator():
            for vote in revision.votes:
                if len(vote['assets']) != 2:
                    multi += 1
                elif tuple(vote['assets']) not in registry or registry[tuple(vote['assets'])][1] > close.closed_at:
                    unknown += 1
        report.update(unmapped_contract_routes=unknown, multi_asset_contract_routes=multi, ledger=close.sequence,
                      ledger_hash=close.ledger_hash, closed_at=close.closed_at,
                      network_id=feed.network)
        self.stdout.write(json.dumps(report, sort_keys=True))
        if report['failing_market_count']:
            raise CommandError('Market weights differ from the Classic-to-Market prediction by more than 1%.')

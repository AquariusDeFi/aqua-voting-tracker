from decimal import Decimal
from typing import Iterable, Mapping

from django.conf import settings

import requests

from aqua_voting_tracker.voting.models import VotingSnapshot
from aqua_voting_tracker.voting.serializers import VotingSnapshotSerializer, VotingSnapshotStatsSerializer


MARKET_PAIRS_REQUEST_TIMEOUT = 60


def get_voting_rewards_candidate(reward_zone_min_share: Decimal) -> Iterable[Mapping]:
    limit = int(1 / reward_zone_min_share)
    queryset = VotingSnapshot.objects.filter_last_snapshot().order_by('-adjusted_votes_value')[:limit]
    return VotingSnapshotSerializer(instance=queryset, many=True).data


def get_voting_stats() -> Mapping:
    stats = VotingSnapshot.objects.filter_last_snapshot().current_stats()
    return VotingSnapshotStatsSerializer(instance=stats).data


def get_market_pairs(market_keys: Iterable[str]) -> Iterable[Mapping]:
    market_keys_tracker_url = settings.MARKETKEYS_TRACKER_URL.rstrip('/')
    resp = requests.get(f'{market_keys_tracker_url}/api/market-keys/',
                        params=[('account_id', market_key) for market_key in market_keys],
                        timeout=MARKET_PAIRS_REQUEST_TIMEOUT)
    resp.raise_for_status()
    return resp.json()['results']

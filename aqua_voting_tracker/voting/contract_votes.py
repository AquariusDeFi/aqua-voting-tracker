"""Local, ledger-bound Market voting history shared by snapshot and per-account readers."""
import hashlib
from collections import Counter, defaultdict
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware

from rest_framework.exceptions import APIException

import requests

from aqua_voting_tracker.voting.models import (
    ContractMarketRegistration,
    ContractVoteClose,
    ContractVoteFeed,
    ContractVoteRevision,
)


HORIZON = 156 * 7 * 86400
STROOPS = Decimal(10_000_000)


class VotesUnavailable(APIException):
    status_code = 503
    default_detail = 'Contract vote history does not cover the requested timestamp.'


def network_id():
    return hashlib.sha256(settings.STELLAR_PASSPHRASE.encode()).hexdigest()


def configured_feed():
    return ContractVoteFeed.objects.filter(network=network_id(), contract=settings.MARKET_VOTING_CONTRACT_ID)


def uses_contract(timestamp):
    cutover = settings.CONTRACT_VOTES_CUTOVER_AT
    return cutover > 0 and timestamp.timestamp() >= cutover


def latest_timestamp(now, exact=False):
    if not exact and not uses_contract(now):
        return int(now.timestamp())
    closes = ContractVoteClose.objects.filter(feed__in=configured_feed().filter(registry_ready=True))
    latest = closes.order_by('-sequence').first()
    if not latest or (not exact and latest.closed_at < settings.CONTRACT_VOTES_CUTOVER_AT):
        raise VotesUnavailable()
    return min(latest.closed_at, int(now.timestamp()))


def close_at(timestamp):
    at = int(timestamp.timestamp())
    closes = ContractVoteClose.objects.filter(feed__in=configured_feed().filter(registry_ready=True))
    last = closes.order_by('-sequence').first()
    if not last or last.closed_at < at:
        raise VotesUnavailable()
    close = closes.filter(closed_at__lte=at).order_by('-sequence').first()
    if not close:
        raise VotesUnavailable()
    return close


def numerator(curve, bps, at):
    if at < curve['ts']:
        raise ValueError('Weight precedes the Market curve.')

    def scale(n):
        return (n * bps + 9999) // 10000

    n = HORIZON * (scale(curve['permanent']) + 10 * scale(curve['pin']))
    n += scale(curve['shelf'] * HORIZON + curve['bonus'])
    for end, d, m in curve['buckets']:
        n += scale(m) * HORIZON if at >= end else scale(d) * (HORIZON + 9 * min(end - at, HORIZON))
    return n


def validate_curve(curve, at):
    for key in ('ts', 'permanent', 'pin', 'shelf', 'bonus'):
        if type(curve[key]) is not int or curve[key] < 0:
            raise ValueError('Invalid Market curve coefficient.')
    previous = curve['ts']
    if previous > at:
        raise ValueError('Market curve starts after its ledger.')
    for end, d, m in curve['buckets']:
        if any(type(n) is not int or n < 0 for n in (end, d, m)) or end <= previous:
            raise ValueError('Invalid Market curve buckets.')
        previous = end


def allocation_routes(votes):
    result = []
    total = 0
    pairs = set()
    for vote in votes:
        bps, assets = vote['bps'], tuple(sorted(vote['assets']))
        if (type(bps) is not int or bps <= 0 or len(assets) < 2 or len(set(assets)) != len(assets)
                or assets in pairs or total + bps > 10000):
            raise ValueError('Invalid Market vote allocation.')
        total += bps
        pairs.add(assets)
        result.append({'assets': list(assets), 'bps': bps})
    if len(result) > 8:
        raise ValueError('Market lane exceeds eight allocations.')
    return result


@transaction.atomic
def apply_window(after, data, market_keys):
    if (data['network_id'] != network_id() or data['contract_id'] != settings.MARKET_VOTING_CONTRACT_ID
            or data['numerator_denominator'] != HORIZON):
        raise ValueError('Wrong Market feed identity or units.')
    feed, _ = ContractVoteFeed.objects.select_for_update().get_or_create(
        network=data['network_id'], contract=data['contract_id'],
    )
    if after != feed.last_ledger:
        return False
    closes = data['closes']
    expected = after + 1 if after else closes[0]['sequence'] if closes else 1
    previous = feed.contractvoteclose_set.order_by('-sequence').first()
    last_time = previous.closed_at if previous else 0
    times = {}
    objects = []
    for row in closes:
        seq, at, digest = row['sequence'], row['closed_at'], row['ledger_hash']
        if (seq != expected or at <= last_time or len(digest) != 64
                or len(bytes.fromhex(digest)) != 32):
            raise ValueError('Invalid Market close window.')
        times[seq] = at
        objects.append(ContractVoteClose(feed=feed, sequence=seq, closed_at=at, ledger_hash=digest))
        expected, last_time = seq + 1, at
    end = closes[-1]['sequence'] if closes else after
    if (end != data['next_after_ledger'] or end > data['ledger'] or data['has_more'] != (end < data['ledger'])
            or not closes and data['has_more']):
        raise ValueError('Invalid Market window boundary.')
    if closes and end == data['ledger'] and (closes[-1]['ledger_hash'], last_time) != (
            data['ledger_hash'], data['closed_at']):
        raise ValueError('Market window disagrees with ledger watermark.')
    revisions = []
    previous_seq = after
    for row in data['results']:
        cursor, seq, curve = row['cursor'], row['ledger'], row['curve']
        if (cursor <= feed.last_cursor or seq < previous_seq or seq not in times or row['closed_at'] != times[seq]
                or row['lane'] not in ('Own', 'Incoming') or not row['voter'] or bool(row['votes']) != bool(curve)):
            raise ValueError('Invalid Market vote change order or content.')
        if curve:
            validate_curve(curve, times[seq])
        revisions.append(ContractVoteRevision(
            feed=feed, ledger=seq, cursor=cursor, voter=row['voter'], lane=row['lane'],
            curve=curve, votes=allocation_routes(row['votes']),
        ))
        previous_seq, feed.last_cursor = seq, cursor
    ContractVoteClose.objects.bulk_create(objects)
    ContractVoteRevision.objects.bulk_create(revisions)
    save_registrations(feed, market_keys)
    feed.last_ledger = end
    feed.registry_ready = True
    feed.save(update_fields=['last_ledger', 'last_cursor', 'registry_ready'])
    return True


def sync_windows(market_keys, limit=200, max_pages=10):
    url = settings.CONTRACT_VOTES_URL.rstrip('/') + '/api/market-votes/changes/'
    after = configured_feed().values_list('last_ledger', flat=True).first() or 0
    params = {'limit': limit}
    for _ in range(max_pages):
        response = requests.get(url, params=dict(params, after_ledger=after), timeout=(5, 30))
        response.raise_for_status()
        data = response.json()
        if 'ledger' in params and data['ledger'] != params['ledger']:
            raise ValueError('Market feed watermark moved during pagination.')
        params['ledger'] = data['ledger']
        if not apply_window(after, data, market_keys) or not data['has_more']:
            break
        after = data['next_after_ledger']


def lane_assets():
    own, = [asset for asset in settings.VOTING_ASSETS if asset.partition(':')[0] == 'upvoteICE']
    incoming, = [asset for asset in settings.VOTING_ASSETS if asset.partition(':')[0] == 'dICE']
    return {'Own': own, 'Incoming': incoming}


def current_revisions(close):
    rows = ContractVoteRevision.objects.filter(feed_id=close.feed_id, ledger__lte=close.sequence)
    latest = rows.filter(voter=OuterRef('voter'), lane=OuterRef('lane')).order_by('-ledger').values('pk')[:1]
    rows = rows.filter(pk=Subquery(latest)).exclude(votes=[])
    return rows


def contributions(close, market_key=None):
    registrations = ContractMarketRegistration.objects.filter(feed_id=close.feed_id, registered_at__lte=close.closed_at)
    rows = current_revisions(close)
    if market_key is not None:
        registrations = registrations.filter(market_key=market_key)
    markets = {(a, b): k for a, b, k in registrations.values_list('first_asset', 'second_asset', 'market_key')}
    if market_key is not None:
        if not markets:
            return
        pair, = markets
        rows = rows.filter(votes__contains=[{'assets': list(pair)}])
    assets = lane_assets()
    for row in rows.iterator():
        for vote in row.votes:
            market = markets.get(tuple(vote['assets']))
            if market:
                yield market, row.voter, assets[row.lane], numerator(row.curve, vote['bps'], close.closed_at)


def amount(n):
    return Decimal(n // HORIZON) / STROOPS


def account_votes(timestamp, market, close=None):
    weights = defaultdict(Counter)
    for _, voter, asset, n in contributions(close or close_at(timestamp), market):
        weights[voter][asset] += n
    return [{'voting_account': voter, 'votes_value': amount(sum(components.values())),
             'asset_components': [{'asset': a, 'votes_value': amount(n), 'weight_numerator': str(n)}
                                  for a, n in sorted(components.items())]}
            for voter, components in sorted(weights.items())]


def market_votes(timestamp):
    weights = defaultdict(Counter)
    voters = defaultdict(set)
    for market, voter, asset, n in contributions(close_at(timestamp)):
        weights[market][asset] += n
        voters[market, asset].add(voter)
    return {market: [{'market_key': market, 'asset': asset, 'votes_value': amount(n),
                      'voting_amount': len(voters[market, asset]), 'market_total': amount(sum(assets.values()))}
                     for asset, n in sorted(assets.items())] for market, assets in weights.items()}


def market_mapping(provider):
    markets = {}
    seen = {}
    for row in provider:
        assets = [row['asset1_contract'], row['asset2_contract']]
        if not all(assets) or assets[0] == assets[1]:
            continue
        pair = tuple(sorted(assets))
        key = row['account_id']
        # The market-key service timestamps insertion into its registry with created_at.
        # An on-chain lock's locked_at can precede public registration.
        created_at = parse_datetime(row['created_at'])
        if created_at is None or not is_aware(created_at):
            raise ValueError('Market-key registration has no timezone-aware timestamp.')
        registered = int(created_at.timestamp()) + int(bool(created_at.microsecond))
        record = (key, registered)
        if markets.get(pair, record) != record or seen.get(key, pair) != pair:
            raise ValueError('Ambiguous market-key mapping.')
        markets[pair] = record
        seen[key] = pair
    return markets


def save_registrations(feed, market_keys):
    existing = {(a, b): (key, at) for a, b, key, at in feed.contractmarketregistration_set.values_list(
        'first_asset', 'second_asset', 'market_key', 'registered_at',
    )}
    new = []
    for pair, record in market_keys.items():
        key, at = record
        if pair in existing:
            if existing[pair] != record:
                raise ValueError('Market registry changed an existing pair identity or registration time.')
        else:
            new.append(ContractMarketRegistration(feed=feed, first_asset=pair[0], second_asset=pair[1],
                                                  market_key=key, registered_at=at))
    ContractMarketRegistration.objects.bulk_create(new)

"""Independent Classic-to-Market scalar prediction versus indexed Market weights at one ledger close."""
from collections import Counter, defaultdict
from decimal import Decimal


def compare_votes(classic_rows, powers, mapped_keys, assets, market_stroops):
    raw = Counter()
    lane_votes = defaultdict(Counter)
    counts, excluded = Counter(), Counter()
    for voter, market, asset, stroops in classic_rows:
        counts['classic_rows'] += 1
        raw[market] += stroops
        if market not in mapped_keys:
            counts['unmapped_classic_rows'] += 1
            excluded['unmapped_classic_stroops'] += stroops
        if asset in assets:
            lane_votes[voter, assets[asset]][market] += stroops
        else:
            counts['excluded_asset_rows'] += 1
            excluded['excluded_asset_stroops'] += stroops

    expected = Counter()
    for lane, amounts in lane_votes.items():
        power = powers[lane]  # Omitted evidence is an error. Null explicitly records a missing voting source.
        if power is None:
            counts['missing_source_lanes'] += 1
            excluded['missing_source_stroops'] += sum(amounts.values())
            continue
        if type(power) is not int or power < 0:
            raise ValueError('Invalid voting power.')
        ranked = sorted(amounts.items(), key=lambda row: (-row[1], row[0]))
        if len(ranked) > 8:
            counts['truncated_lanes'] += 1
            excluded['outside_top_eight_stroops'] += sum(value for _, value in ranked[8:])
        denominator = max(sum(amounts.values()), power)
        for key, value in ranked[:8]:
            if key not in mapped_keys:
                continue
            bps = 10000 * value // denominator
            expected[key] += power * bps

    markets, failed = [], 0
    worst = Decimal(0)
    for market in sorted(raw.keys() | market_stroops.keys() | expected.keys()):
        predicted = expected[market]
        observed = market_stroops.get(market, 0)
        difference = abs(observed * 10000 - predicted)
        within = 100 * difference <= predicted
        failed += int(not within)
        deviation = 100 * Decimal(difference) / predicted if predicted else None
        if deviation is not None:
            worst = max(worst, deviation)
        markets.append({'market_key': market, 'raw_stroops': str(raw[market]), 'market_stroops': str(observed),
                        'actual_minus_raw_stroops': str(observed - raw[market]),
                        'expected_stroops_times_10000': str(predicted),
                        'deviation_percent': str(deviation) if deviation is not None else None,
                        'within_one_pct': within})
    return {'counts': dict(counts), 'excluded_stroops': {k: str(v) for k, v in excluded.items()},
            'positive_market_count': sum(v > 0 for v in market_stroops.values()), 'failing_market_count': failed,
            'maximum_relative_deviation_percent': str(worst), 'markets': markets}

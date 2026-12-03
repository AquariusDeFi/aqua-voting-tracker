from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings

from aqua_voting_tracker.voting.contract_votes import HORIZON, apply_window, network_id
from aqua_voting_tracker.voting.services.snapshot_creation import SnapshotCreationUseCase


@override_settings(MARKET_VOTING_CONTRACT_ID='contract', CONTRACT_VOTES_CUTOVER_AT=101,
                   VOTING_ASSETS=['upvoteICE:issuer', 'dICE:issuer'])
class ContractVotesTest(TestCase):
    def window(self):
        curve = {'ts': 101, 'permanent': 1, 'pin': 0, 'shelf': 0, 'bonus': HORIZON // 2, 'buckets': []}
        rows = [{'cursor': i, 'ledger': 10, 'closed_at': 101, 'voter': voter, 'lane': lane,
                 'votes': [{'assets': ['A', 'B'], 'bps': 10000}], 'curve': curve}
                for i, (voter, lane) in enumerate([('A', 'Own'), ('B', 'Incoming')], start=1)]
        return {'network_id': network_id(), 'contract_id': 'contract', 'numerator_denominator': HORIZON,
                'ledger': 12, 'closed_at': 110, 'ledger_hash': 'c' * 64, 'next_after_ledger': 12, 'has_more': False,
                'closes': [{'sequence': i, 'closed_at': t, 'ledger_hash': h * 64}
                           for i, t, h in [(10, 101, 'a'), (11, 104, 'b'), (12, 110, 'c')]],
                'results': rows + [dict(rows[0], cursor=3, ledger=12, closed_at=110, votes=[], curve=None)]}

    def test_pinned_history_preserves_individual_floors_and_exact_market_weight(self):
        window = self.window()
        apply_window(0, window, {('A', 'B'): ('market', 50)})
        apply_window(0, window, {('A', 'B'): ('market', 50)})
        with patch('requests.get', side_effect=AssertionError('user request touched HTTP')):
            current = self.client.get('/api/market-keys/market/votes/?timestamp=107&include_assets=1')
            self.assertEqual([(r['voting_account'], r['votes_value'], r['asset_votes'][0]['votes_value'])
                              for r in current.json()['results']], [('A', '0.0000001', '0.0000001'),
                                                                    ('B', '0.0000001', '0.0000001')])
            after = self.client.get('/api/market-keys/market/votes/?timestamp=110')
            self.assertEqual(after.json()['results'], [{'voting_account': 'B', 'votes_value': '0.0000001'}])
            self.assertEqual(self.client.get('/api/market-keys/market/votes/?timestamp=111').status_code, 503)
            self.assertEqual(self.client.get('/api/market-keys/market/votes/?timestamp=100').status_code, 200)
        use_case = SnapshotCreationUseCase(None)
        use_case.market_key_provider = type('Provider', (), {'get_multiple': lambda _, keys: [
            {'account_id': 'market', 'upvote_account_id': 'market'}]})()
        when = datetime.fromtimestamp(107, tz=timezone.utc)
        use_case.create_snapshot(when)
        from aqua_voting_tracker.voting.models import VotingSnapshot
        snapshot = VotingSnapshot.objects.get()
        self.assertEqual((snapshot.votes_value, snapshot.adjusted_votes_value), (Decimal('0.0000003'),) * 2)
        self.assertEqual(sorted(snapshot.assets.values_list('votes_sum', flat=True)), [Decimal('0.0000001')] * 2)

    def test_independent_comparison_scales_all_original_votes_and_distinguishes_raw_exclusions(self):
        from aqua_voting_tracker.voting.services.contract_vote_comparison import compare_votes
        votes = [('one', str(i), 'own', 100 * (10 - i)) for i in range(10)]
        votes += [('two', '1', 'in', 10), ('three', '0', 'in', 1000), ('four', 'raw-only', 'aqua', 50)]
        actual = {str(i): 10 * (10 - i) for i in range(8)}
        del actual['2']
        actual['1'] += 10
        result = compare_votes(votes, {('one', 'Own'): 550, ('two', 'Incoming'): 10, ('three', 'Incoming'): None},
                               set(actual), {'own': 'Own', 'in': 'Incoming'}, actual)
        self.assertEqual(result['counts']['missing_source_lanes'], 1)
        self.assertEqual(result['counts']['truncated_lanes'], 1)
        self.assertEqual(result['excluded_stroops']['outside_top_eight_stroops'], '300')
        self.assertEqual(result['excluded_stroops']['excluded_asset_stroops'], '50')
        self.assertEqual(result['failing_market_count'], 0)
        self.assertEqual(next(r for r in result['markets'] if r['market_key'] == '0')['raw_stroops'], '2000')

    def test_invalid_page_is_atomic_and_unknown_and_multi_asset_markets_are_excluded(self):
        from aqua_voting_tracker.voting.models import ContractVoteClose
        window = self.window()
        window['closes'][2]['sequence'] += 1
        with self.assertRaises(ValueError):
            apply_window(0, window, {})
        self.assertFalse(ContractVoteClose.objects.exists())
        window = self.window()
        window['results'][0]['votes'][0]['assets'] = ['A', 'B', 'C']
        apply_window(0, window, {('A', 'B'): ('known', 50)})
        rows = self.client.get('/api/market-keys/known/votes/?timestamp=107').json()['results']
        self.assertEqual([r['voting_account'] for r in rows], ['B'])

    def test_snapshot_retry_keeps_the_original_timestamp_when_the_index_lags(self):
        from aqua_voting_tracker.voting.contract_votes import VotesUnavailable
        from aqua_voting_tracker.voting.tasks import task_create_voting_snapshot
        with patch.object(task_create_voting_snapshot, 'retry', side_effect=VotesUnavailable) as retry:
            with self.assertRaises(VotesUnavailable):
                task_create_voting_snapshot.run(107)
        self.assertEqual(retry.call_args.kwargs['args'], (107,))
        self.assertFalse(SnapshotCreationUseCase(None).get_votes_aggregation(datetime.fromtimestamp(100, timezone.utc)))

    def test_same_voter_both_lanes_keep_separate_floors(self):
        window = self.window()
        window['results'][1]['voter'] = 'A'
        apply_window(0, window, {('A', 'B'): ('market', 50)})
        data = self.client.get('/api/market-keys/market/votes/?timestamp=107&include_assets=1').json()['results']
        self.assertEqual(data, [{'voting_account': 'A', 'votes_value': '0.0000003', 'asset_votes': [
            {'asset': 'dICE:issuer', 'votes_value': '0.0000001'},
            {'asset': 'upvoteICE:issuer', 'votes_value': '0.0000001'},
        ]}])

    def test_latest_read_pins_the_indexed_close_and_preserves_explicit_uncovered_time(self):
        apply_window(0, self.window(), {('A', 'B'): ('market', 50)})
        page = self.client.get('/api/market-keys/market/votes/?include_assets=1')
        self.assertEqual((page.status_code, page.json().get('as_of')), (200, 110))
        self.assertEqual(self.client.get('/api/market-keys/market/votes/?timestamp=111').status_code, 503)

    def test_registration_between_closes_revalues_an_unchanged_route_only_from_the_next_close(self):
        from aqua_voting_tracker.voting.contract_votes import account_votes, market_mapping
        window = self.window()
        window['results'] = window['results'][:2]
        apply_window(0, window, {})
        registry = market_mapping([{'asset1_contract': 'A', 'asset2_contract': 'B', 'account_id': 'market',
                                    'created_at': '1970-01-01T00:01:50.250Z'}])
        window.update(ledger=14, closed_at=120, ledger_hash='f' * 64, next_after_ledger=14, results=[],
                      closes=[{'sequence': 13, 'closed_at': 116, 'ledger_hash': 'd' * 64},
                              {'sequence': 14, 'closed_at': 120, 'ledger_hash': 'f' * 64}])
        apply_window(12, window, registry)
        for t, count in [(104, 0), (110, 0), (114, 0), (116, 2), (120, 2)]:
            with self.subTest(t=t):
                self.assertEqual(len(account_votes(datetime.fromtimestamp(t, timezone.utc), 'market')), count)

    @override_settings(CONTRACT_VOTES_CUTOVER_AT=0)
    def test_exact_request_defaults_to_latest_indexed_market_in_shadow(self):
        apply_window(0, self.window(), {('A', 'B'): ('market', 50)})
        response = self.client.get('/api/market-keys/market/votes/', {'include_assets': 1, 'exact': 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['as_of'], 110)

    def test_exact_components_bind_vote_and_donor_readers_to_the_same_close(self):
        window = self.window()
        window['results'][1]['voter'] = 'A'
        apply_window(0, window, {('A', 'B'): ('market', 50)})
        response = self.client.get('/api/market-keys/market/votes/?timestamp=107&include_assets=1&exact=1').json()
        self.assertEqual(response['ledger'], {'sequence': 11, 'closed_at': 104, 'hash': 'b' * 64})
        self.assertEqual(response['market_contract'], 'contract')
        self.assertEqual(response['weight_denominator'], HORIZON)
        self.assertEqual([a['weight_numerator'] for a in response['results'][0]['asset_votes']],
                         [str(3 * HORIZON // 2)] * 2)

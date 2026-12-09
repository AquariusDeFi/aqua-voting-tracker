import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from asgiref.sync import sync_to_async
from dateutil.parser import parse as date_parse
from stellar_sdk.client.response import Response
from stellar_sdk.exceptions import ConnectionError, NotFoundError

from aqua_voting_tracker.voting.loaders.effects import EffectsStream
from aqua_voting_tracker.voting.models import Vote
from aqua_voting_tracker.voting.parser import parse_claimable_balance
from aqua_voting_tracker.voting.tasks import (
    CLAIM_BACK_CURSOR_CACHE_KEY,
    CLAIMABLE_BALANCES_CURSOR_CACHE_KEY,
    CLOSED_BALANCE_CACHE_KEY,
    task_load_new_claimable_balances,
    task_parse_close_claimable_balance_effects,
    task_parse_create_claimable_balance_effects,
    task_update_claim_back_time,
)
from aqua_voting_tracker.voting.tests.factories import VoteFactory


class LoadNewClaimableBalancesTests(TransactionTestCase):
    @staticmethod
    def _claimable_balance(sequence):
        balance_id = '00000000' + f'{sequence:064x}'
        return {
            'id': balance_id,
            'asset': settings.VOTING_ASSETS[0],
            'amount': '5.0000000',
            'sponsor': 'G' + 'V' * 55,
            'last_modified_time': '2021-12-06T18:15:25Z',
            'claimants': [
                {
                    'destination': 'G' + 'M' * 55,
                    'predicate': {
                        'not': {
                            'unconditional': True,
                        },
                    },
                },
                {
                    'destination': 'G' + 'V' * 55,
                    'predicate': {
                        'not': {
                            'abs_before': '2022-06-06T18:15:25Z',
                        },
                    },
                },
            ],
            'paging_token': str(sequence),
        }

    @patch('aqua_voting_tracker.voting.tasks.Server')
    @patch('aqua_voting_tracker.voting.tasks.load_all_records')
    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_existing_duplicate_does_not_drop_new_vote(self, cache, load_all_records, _server):
        duplicate = self._claimable_balance(1)
        new_vote = self._claimable_balance(2)
        parse_claimable_balance(duplicate).save()
        cache.get.return_value = 'cursor-before-page'
        load_all_records.return_value = [duplicate, new_vote]

        task_load_new_claimable_balances.run()

        self.assertEqual(
            set(Vote.objects.values_list('balance_id', flat=True)),
            {duplicate['id'], new_vote['id']},
        )
        cache.set.assert_called_once_with(
            CLAIMABLE_BALANCES_CURSOR_CACHE_KEY,
            new_vote['paging_token'],
            None,
        )

    @patch('aqua_voting_tracker.voting.tasks.Server')
    @patch('aqua_voting_tracker.voting.tasks.load_all_records')
    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_balance_without_last_modified_time_is_skipped(self, cache, load_all_records, _server):
        without_time = self._claimable_balance(1)
        without_time['last_modified_time'] = None
        new_vote = self._claimable_balance(2)
        cache.get.return_value = 'cursor-before-page'
        load_all_records.return_value = [without_time, new_vote]

        task_load_new_claimable_balances.run()

        self.assertEqual(list(Vote.objects.values_list('balance_id', flat=True)), [new_vote['id']])
        cache.set.assert_called_once_with(
            CLAIMABLE_BALANCES_CURSOR_CACHE_KEY,
            new_vote['paging_token'],
            None,
        )

    @patch('aqua_voting_tracker.voting.tasks.Server')
    @patch('aqua_voting_tracker.voting.tasks.load_all_records')
    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_balance_with_claim_back_date_out_of_range_is_skipped(self, cache, load_all_records, _server):
        out_of_range = self._claimable_balance(1)
        out_of_range['claimants'][1]['predicate']['not']['abs_before'] = '9999999999-12-31T23:59:59Z'
        new_vote = self._claimable_balance(2)
        cache.get.return_value = 'cursor-before-page'
        load_all_records.return_value = [out_of_range, new_vote]

        task_load_new_claimable_balances.run()

        self.assertEqual(list(Vote.objects.values_list('balance_id', flat=True)), [new_vote['id']])
        cache.set.assert_called_once_with(
            CLAIMABLE_BALANCES_CURSOR_CACHE_KEY,
            new_vote['paging_token'],
            None,
        )

    @patch('aqua_voting_tracker.voting.tasks.Server')
    @patch('aqua_voting_tracker.voting.tasks.load_all_records')
    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_database_failure_propagates_without_advancing_cursor(self, cache, load_all_records, _server):
        invalid_vote = self._claimable_balance(1)
        invalid_vote['sponsor'] = settings.VOTING_BALANCES_DISTRIBUTOR
        invalid_vote['claimants'][1]['destination'] = None
        cache.get.return_value = 'cursor-before-page'
        load_all_records.return_value = [invalid_vote]

        with self.assertRaises(IntegrityError):
            task_load_new_claimable_balances.run()

        self.assertFalse(Vote.objects.exists())
        cache.set.assert_not_called()

    @patch('aqua_voting_tracker.voting.tasks.Server')
    @patch('aqua_voting_tracker.voting.tasks.load_all_records')
    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_cache_failure_replays_committed_vote_and_then_advances_cursor(self, cache, load_all_records, _server):
        claimable_balance = self._claimable_balance(1)
        cursor = {'value': 'cursor-before-page'}
        set_attempts = 0

        cache.get.side_effect = lambda key, default=None: cursor['value']

        def set_cursor(key, value, timeout):
            nonlocal set_attempts
            set_attempts += 1
            if set_attempts == 1:
                raise RuntimeError('cache unavailable')
            cursor['value'] = value

        cache.set.side_effect = set_cursor
        load_all_records.return_value = [claimable_balance]

        with self.assertRaisesRegex(RuntimeError, 'cache unavailable'):
            task_load_new_claimable_balances.run()

        self.assertEqual(Vote.objects.filter(balance_id=claimable_balance['id']).count(), 1)
        self.assertEqual(cursor['value'], 'cursor-before-page')

        task_load_new_claimable_balances.run()

        self.assertEqual(Vote.objects.filter(balance_id=claimable_balance['id']).count(), 1)
        self.assertEqual(cursor['value'], claimable_balance['paging_token'])

    @patch('aqua_voting_tracker.voting.tasks.Server')
    @patch('aqua_voting_tracker.voting.tasks.load_all_records')
    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_competing_and_repeated_ingestion_creates_no_duplicates_or_loss(
            self, cache, load_all_records, _server):
        first_vote = self._claimable_balance(1)
        second_vote = self._claimable_balance(2)
        cache.get.return_value = None

        def records_with_competing_insert():
            yield first_vote
            parse_claimable_balance(first_vote).save()
            yield second_vote

        load_all_records.side_effect = [
            records_with_competing_insert(),
            [first_vote, second_vote],
        ]

        task_load_new_claimable_balances.run()
        task_load_new_claimable_balances.run()

        self.assertEqual(
            set(Vote.objects.values_list('balance_id', flat=True)),
            {first_vote['id'], second_vote['id']},
        )
        self.assertEqual(Vote.objects.count(), 2)


class UpdateClaimBackTimeTests(TransactionTestCase):
    def tearDown(self):
        # Votes are saved from the sync_to_async worker thread; close its connection so the test DB can be dropped.
        asyncio.run(sync_to_async(connections.close_all)())
        super().tearDown()

    @staticmethod
    def _horizon(responses):
        server = MagicMock()

        def for_claimable_balance(balance_id):
            builder = MagicMock()
            builder.order.return_value.limit.return_value.call = AsyncMock(side_effect=[responses[balance_id]])
            return builder

        server.operations.return_value.for_claimable_balance.side_effect = for_claimable_balance
        return server

    @patch('aqua_voting_tracker.voting.tasks.ServerAsync')
    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_vote_without_retained_history_does_not_block_bunch(self, cache, server_async):
        locked_until = timezone.now() - timezone.timedelta(days=1)
        not_found_vote = VoteFactory(locked_until=locked_until)
        empty_history_vote = VoteFactory(locked_until=locked_until)
        claimed_vote = VoteFactory(locked_until=locked_until)
        cache.get.return_value = None
        server_async.return_value.__aenter__.return_value = self._horizon({
            not_found_vote.balance_id: NotFoundError(Response(404, '{"status": 404}', {}, '')),
            empty_history_vote.balance_id: {'_embedded': {'records': []}},
            claimed_vote.balance_id: {'_embedded': {'records': [
                {'type': 'claim_claimable_balance', 'created_at': '2022-06-07T10:00:00Z'},
            ]}},
        })

        task_update_claim_back_time.run()

        for vote in (not_found_vote, empty_history_vote, claimed_vote):
            vote.refresh_from_db()
        self.assertIsNone(not_found_vote.claimed_back_at)
        self.assertIsNone(empty_history_vote.claimed_back_at)
        self.assertEqual(claimed_vote.claimed_back_at, date_parse('2022-06-07T10:00:00Z'))
        cache.delete.assert_called_once_with(CLAIM_BACK_CURSOR_CACHE_KEY)

    @patch('aqua_voting_tracker.voting.tasks.ServerAsync')
    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_failed_request_does_not_block_bunch(self, cache, server_async):
        locked_until = timezone.now() - timezone.timedelta(days=1)
        failed_vote = VoteFactory(locked_until=locked_until)
        claimed_vote = VoteFactory(locked_until=locked_until)
        cache.get.return_value = None
        server_async.return_value.__aenter__.return_value = self._horizon({
            failed_vote.balance_id: ConnectionError('Connection timeout.'),
            claimed_vote.balance_id: {'_embedded': {'records': [
                {'type': 'claim_claimable_balance', 'created_at': '2022-06-07T10:00:00Z'},
            ]}},
        })

        task_update_claim_back_time.run()

        failed_vote.refresh_from_db()
        claimed_vote.refresh_from_db()
        self.assertIsNone(failed_vote.claimed_back_at)
        self.assertEqual(claimed_vote.claimed_back_at, date_parse('2022-06-07T10:00:00Z'))
        cache.delete.assert_called_once_with(CLAIM_BACK_CURSOR_CACHE_KEY)

    @patch('aqua_voting_tracker.voting.tasks.ServerAsync')
    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_failed_requests_are_logged_once_per_bunch_as_error(self, cache, server_async):
        locked_until = timezone.now() - timezone.timedelta(days=1)
        failed_votes = [VoteFactory(locked_until=locked_until) for _ in range(2)]
        claimed_vote = VoteFactory(locked_until=locked_until)
        cache.get.return_value = None
        server_async.return_value.__aenter__.return_value = self._horizon({
            failed_votes[0].balance_id: ConnectionError('Connection timeout.'),
            failed_votes[1].balance_id: ConnectionError('Connection timeout.'),
            claimed_vote.balance_id: {'_embedded': {'records': [
                {'type': 'claim_claimable_balance', 'created_at': '2022-06-07T10:00:00Z'},
            ]}},
        })

        with self.assertLogs(level='ERROR') as logs:
            task_update_claim_back_time.run()

        self.assertEqual(len(logs.records), 1)
        self.assertIn('2 of 3', logs.records[0].getMessage())
        self.assertIsInstance(logs.records[0].exc_info[1], ConnectionError)
        cache.delete.assert_called_once_with(CLAIM_BACK_CURSOR_CACHE_KEY)

    @patch('aqua_voting_tracker.voting.tasks.CLAIM_BACK_BUNCH_LIMIT', 2)
    @patch('aqua_voting_tracker.voting.tasks._bunch_update_claim_back_time', new_callable=AsyncMock)
    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_votes_are_taken_in_id_order(self, cache, bunch_update):
        locked_until = timezone.now() - timezone.timedelta(days=1)
        votes = [VoteFactory(locked_until=locked_until) for _ in range(3)]
        # An updated row is written to a new place in the table, after the rows created later.
        Vote.objects.filter(id=votes[0].id).update(amount=1)
        cache.get.return_value = None

        task_update_claim_back_time.run()

        self.assertEqual([vote.id for vote in bunch_update.call_args.args[0]], [votes[0].id, votes[1].id])
        cache.set.assert_called_once_with(CLAIM_BACK_CURSOR_CACHE_KEY, votes[1].id, None)


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class VoteClosedBeforeCreationTests(TestCase):
    balance_id = '00000000' + 'a' * 64
    voting_account = 'G' + 'V' * 55
    market_key = 'G' + 'M' * 55
    closed_at = '2021-12-06T18:20:00Z'

    def tearDown(self):
        cache.clear()
        super().tearDown()

    def _create_effects(self):
        asset = settings.VOTING_ASSETS[0]
        common = {
            'created_at': '2021-12-06T18:15:25Z',
            'asset': asset,
            'balance_id': self.balance_id,
            'amount': '5.0000000',
        }
        return [
            {**common, 'type': 'claimable_balance_created', 'account': self.voting_account},
            {**common, 'type': 'claimable_balance_claimant_created', 'account': self.market_key,
             'predicate': {'not': {'unconditional': True}}},
            {**common, 'type': 'claimable_balance_claimant_created', 'account': self.voting_account,
             'predicate': {'not': {'abs_before': '2022-06-06T18:15:25Z'}}},
        ]

    def _close_effects(self):
        return [
            {
                'type': 'claimable_balance_claimed',
                'account': self.voting_account,
                'balance_id': self.balance_id,
                'created_at': self.closed_at,
            },
        ]

    def _claimable_balance(self):
        claimable_balance = LoadNewClaimableBalancesTests._claimable_balance(1)
        claimable_balance['id'] = self.balance_id
        return claimable_balance

    def test_effects_vote_created_after_close_is_closed(self):
        task_parse_close_claimable_balance_effects.run(self._close_effects())
        task_parse_create_claimable_balance_effects.run(self._create_effects())

        vote = Vote.objects.get(balance_id=self.balance_id)
        self.assertEqual(vote.claimed_back_at, date_parse(self.closed_at))
        self.assertFalse(Vote.objects.filter_exist_at(timezone.now()).exists())

    def test_effects_vote_created_before_close_is_closed(self):
        task_parse_create_claimable_balance_effects.run(self._create_effects())
        task_parse_close_claimable_balance_effects.run(self._close_effects())

        vote = Vote.objects.get(balance_id=self.balance_id)
        self.assertEqual(vote.claimed_back_at, date_parse(self.closed_at))

    def test_effects_vote_without_close_stays_open(self):
        task_parse_create_claimable_balance_effects.run(self._create_effects())

        vote = Vote.objects.get(balance_id=self.balance_id)
        self.assertIsNone(vote.claimed_back_at)

    @patch('aqua_voting_tracker.voting.tasks.Server')
    @patch('aqua_voting_tracker.voting.tasks.load_all_records')
    def test_polled_vote_closed_while_loading_is_closed(self, load_all_records, _server):
        def records_closed_while_loading():
            yield self._claimable_balance()
            task_parse_close_claimable_balance_effects.run(self._close_effects())

        load_all_records.return_value = records_closed_while_loading()

        task_load_new_claimable_balances.run()

        vote = Vote.objects.get(balance_id=self.balance_id)
        self.assertEqual(vote.claimed_back_at, date_parse(self.closed_at))

    @patch('aqua_voting_tracker.voting.tasks.cache')
    def test_close_updates_vote_when_cache_write_fails(self, task_cache):
        task_parse_create_claimable_balance_effects.run(self._create_effects())
        task_cache.set.side_effect = RuntimeError('cache unavailable')

        with self.assertRaisesRegex(RuntimeError, 'cache unavailable'):
            task_parse_close_claimable_balance_effects.run(self._close_effects())

        vote = Vote.objects.get(balance_id=self.balance_id)
        self.assertEqual(vote.claimed_back_at, date_parse(self.closed_at))

    def test_repeated_create_closes_existing_vote_with_recorded_close(self):
        task_parse_create_claimable_balance_effects.run(self._create_effects())
        cache.set(CLOSED_BALANCE_CACHE_KEY.format(balance_id=self.balance_id), date_parse(self.closed_at))

        task_parse_create_claimable_balance_effects.run(self._create_effects())

        vote = Vote.objects.get(balance_id=self.balance_id)
        self.assertEqual(vote.claimed_back_at, date_parse(self.closed_at))


class EffectsStreamCloseTests(TestCase):
    balance_id = '00000000' + 'a' * 64

    @staticmethod
    def _stream():
        # The constructor registers Prometheus metrics, which can be registered only once per process.
        stream = EffectsStream.__new__(EffectsStream)
        stream.processed_close_claimable_balance_counter = MagicMock()
        stream.save_cursor = MagicMock()
        return stream

    @patch('aqua_voting_tracker.voting.loaders.effects.task_parse_close_claimable_balance_effects')
    def test_clawed_back_balance_is_closed(self, close_task):
        asset_code, asset_issuer = settings.VOTING_ASSETS[0].split(':')
        effects = [
            {
                'type': 'claimable_balance_clawed_back',
                'balance_id': self.balance_id,
                'created_at': '2021-12-06T18:20:00Z',
                'paging_token': '1-1',
            },
            {
                'type': 'account_credited',
                'account': asset_issuer,
                'asset_type': 'credit_alphanum12',
                'asset_code': asset_code,
                'asset_issuer': asset_issuer,
                'amount': '5.0000000',
                'created_at': '2021-12-06T18:20:00Z',
                'paging_token': '1-2',
            },
        ]

        self._stream().handle_operation_effects(effects)

        close_task.delay.assert_called_once_with(effects)

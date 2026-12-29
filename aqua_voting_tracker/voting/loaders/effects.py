import hashlib
import logging
from typing import List, Optional

from django.conf import settings
from django.core.cache import cache

from prometheus_client import Counter
from stellar_sdk import Asset

from aqua_voting_tracker.utils.stellar.asset import get_asset_string
from aqua_voting_tracker.utils.stellar.stream import BunchedByOperationsEffectsStreamWorker, PrometheusMetricsMixin
from aqua_voting_tracker.voting.models import VoteIngestion
from aqua_voting_tracker.voting.tasks import (
    task_parse_close_claimable_balance_effects,
    task_parse_create_claimable_balance_effects,
)


logger = logging.getLogger(__name__)


class EffectsStream(PrometheusMetricsMixin, BunchedByOperationsEffectsStreamWorker):
    horizon_url = settings.HORIZON_URL

    cursor_cache_key = 'aqua_voting_tracker.voting.EFFECTS_CURSOR'

    metrics_namespace = f'{settings.PROMETHEUS_METRICS_NAMESPACE}_effects_stream'

    claimable_balance_created = 'claimable_balance_created'
    claimable_balance_claimed = 'claimable_balance_claimed'
    claimable_balance_clawed_back = 'claimable_balance_clawed_back'
    account_credited = 'account_credited'

    def __init__(self, *args, **kwargs):
        super(EffectsStream, self).__init__(*args, **kwargs)

        self.processed_create_claimable_balance_counter = Counter(
            f'{self.metrics_namespace}_processed_create_claimable_balance',
            'Count of processed create claimable balance operations.',
        )
        self.processed_close_claimable_balance_counter = Counter(
            f'{self.metrics_namespace}_processed_close_claimable_balance',
            'Count of processed close claimable balance operations.',
        )

    last_timestamp = None

    @property
    def network_id(self):
        return hashlib.sha256(settings.STELLAR_PASSPHRASE.encode()).hexdigest()

    def load_cursor(self) -> Optional[str]:
        self.effects_bunch = []
        self.current_operation_id = None
        checkpoint = VoteIngestion.objects.filter(pk=self.network_id).first()
        self.last_timestamp = checkpoint.processed_at if checkpoint else None
        return checkpoint.cursor if checkpoint else cache.get(self.cursor_cache_key)

    def checkpoint(self, effect):
        # The first operation in a later ledger closes the preceding timestamp.
        # Replaying the remainder of this ledger on restart is idempotent.
        at = self.get_entry_created_at(effect)
        if self.last_timestamp == at:
            return
        if self.last_timestamp and at < self.last_timestamp:
            raise ValueError('Effects stream regressed')
        if self.last_timestamp is None:
            VoteIngestion.objects.create(network_id=self.network_id, started_at=at,
                                         processed_at=at, cursor=effect['paging_token'])
        elif not VoteIngestion.objects.filter(pk=self.network_id, processed_at=self.last_timestamp).update(
                processed_at=at, cursor=effect['paging_token']):
            raise RuntimeError('Vote ingestion checkpoint changed. Check for another consumer.')
        self.last_timestamp = at
        cache.set(self.cursor_cache_key, effect['paging_token'], None)

    def handle_operation_effects(self, operation_effects: List[dict]):
        effects_types = {effect['type'] for effect in operation_effects}
        if self.claimable_balance_created in effects_types:
            self.handle_create_claimable_balance(operation_effects)

        if effects_types.intersection({self.claimable_balance_claimed, self.claimable_balance_clawed_back}):
            self.handle_close_claimable_balance(operation_effects)

        self.checkpoint(operation_effects[-1])

    def handle_create_claimable_balance(self, operation_effects: List[dict]):
        claimable_balance_created_effect = next(effect for effect in operation_effects
                                                if effect['type'] == self.claimable_balance_created)
        if claimable_balance_created_effect['asset'] not in settings.VOTING_ASSETS:
            return

        task_parse_create_claimable_balance_effects.run(operation_effects)
        self.processed_create_claimable_balance_counter.inc()

    def handle_close_claimable_balance(self, operation_effects: List[dict]):
        # A clawback has no account credit. Match it by balance ID.
        account_credited_effect = next((effect for effect in operation_effects
                                        if effect['type'] == self.account_credited), None)
        if account_credited_effect is None:
            task_parse_close_claimable_balance_effects.run(operation_effects)
            self.processed_close_claimable_balance_counter.inc()
            return
        if account_credited_effect['asset_type'] == 'native':
            balance_asset = get_asset_string(Asset.native())
        else:
            balance_asset = get_asset_string(Asset(
                account_credited_effect['asset_code'],
                account_credited_effect['asset_issuer'],
            ))
        if balance_asset not in settings.VOTING_ASSETS:
            return

        task_parse_close_claimable_balance_effects.run(operation_effects)
        self.processed_close_claimable_balance_counter.inc()

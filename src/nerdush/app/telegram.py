"""Explicit stage-12 composition; no token lookup, live registration or startup."""

from dataclasses import dataclass
from pathlib import Path

from nerdush.contracts.base import canonical_json, digest, strict_json
from nerdush.contracts.input import TurnInput
from nerdush.contracts.lifecycle import TurnRequest
from nerdush.contracts.memory_runtime import SegmentBudget, dynamics
from nerdush.contracts.planning import PlanningAuthority
from nerdush.contracts.transport import TelegramPolicy
from nerdush.transport.telegram.delivery import TelegramDelivery
from nerdush.transport.telegram.runner import TelegramRunner
from nerdush.transport.telegram.service import TelegramTransport
from nerdush.transport.telegram.store import TelegramStore
from nerdush.transport.telegram.wire import BotAPI


class TelegramIntake:
    def __init__(self, *, memory, catalog_digest, authority, budgets):
        self.memory, self.catalog_digest, self.authority, self.budgets = memory, catalog_digest, authority, budgets

    async def current_authority(self, request):
        return PlanningAuthority.model_validate(await self.authority.current(
            request.input.scope, request.input.actor_id))

    async def prepare(self, message, scope):
        memory = await self.memory.load(scope)
        if dynamics(memory) is None or dynamics(memory).closed:
            raise ValueError("telegram_requires_open_canonical_memory")
        grant = PlanningAuthority.model_validate(await self.authority.current(scope, message.actor_id))
        budgets = tuple(SegmentBudget.model_validate(b) for b in await self.budgets.measure(message, memory))
        self._check_budgets(budgets, memory)
        above = tuple(b for b in budgets if b.measured_input_tokens >= b.input_budget_tokens * self.memory.policy.rollover_utilization)
        if above and dynamics(memory).next_sequence:
            memory = await self.memory.prepare_segment(above[0], operation_key="telegram-budget:" + message.request_key)
            recounted = tuple(SegmentBudget.model_validate(b) for b in await self.budgets.measure(message, memory))
            self._check_budgets(recounted, memory)
            if {(b.provider_id, b.model_id) for b in recounted} != {(b.provider_id, b.model_id) for b in budgets}:
                raise ValueError("admission_candidates_changed_during_rollover")
            budgets = recounted
        if budgets and all(b.measured_input_tokens > b.input_budget_tokens for b in budgets):
            raise ValueError("current_message_exceeds_all_candidate_budgets")
        turn = TurnInput(turn_id="telegram-turn:" + digest(message.request_key), request_key=message.request_key,
            scope=scope, actor_id=message.actor_id, channel="telegram", delivery_target=message.destination,
            received_at=message.received_at, user_text=message.user_text, language=message.language,
            quoted_context=message.quoted_context, memory_snapshot_digest=memory.fingerprint(), catalog_digest=self.catalog_digest)
        return TurnRequest(input=turn, authority=grant)

    def _check_budgets(self, budgets, memory):
        if len({(b.provider_id, b.model_id) for b in budgets}) != len(budgets):
            raise ValueError("duplicate_admission_budget_candidate")
        if any(b.scope != memory.scope or b.snapshot_digest != memory.fingerprint() for b in budgets):
            raise ValueError("admission_budget_snapshot_mismatch")


@dataclass(frozen=True)
class TelegramServices:
    transport: TelegramTransport
    delivery: TelegramDelivery
    runner: TelegramRunner


def telegram_policy(path: Path):
    return TelegramPolicy.model_validate_json(canonical_json(strict_json(path.read_text(encoding="utf-8"))))


def prepare_telegram(*, directory: Path, policy, memory, artifacts, lifecycle, catalog_digest,
                     authority, budgets, api=None, token=None, clock=None):
    if not directory.is_absolute():
        raise ValueError("telegram_directory_must_be_absolute")
    policy = TelegramPolicy.model_validate(policy)
    if (api is None) == (token is None):
        raise ValueError("supply_exactly_one_telegram_api_or_token")
    api = api if api is not None else BotAPI(token=token, policy=policy)
    options = {} if clock is None else {"clock": clock}
    store = TelegramStore(directory / "telegram.sqlite3", policy)
    intake = TelegramIntake(memory=memory, catalog_digest=catalog_digest, authority=authority, budgets=budgets)
    transport = TelegramTransport(store=store, memory=memory, intake=intake, lifecycle=lifecycle, api=api, policy=policy, **options)
    delivery = TelegramDelivery(memory=memory, artifacts=artifacts, api=api, policy=policy,
                                authorize=transport.delivery_allowed, **options)
    return TelegramServices(transport, delivery, TelegramRunner(transport=transport, delivery=delivery))

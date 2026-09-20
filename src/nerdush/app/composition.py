"""Explicit Stage 9 wiring. No provider discovery, environment reads or live I/O."""

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from nerdush.contracts.composition import CompositionPolicy
from nerdush.contracts.base import canonical_json, strict_json
from nerdush.evidence.material import MaterialLoader
from nerdush.models.answer import AnswerModels, ModelJournal
from nerdush.prompting.assembler import PromptAssembler
from nerdush.turn.composition import AnswerComposer
from nerdush.turn.validation import OutcomeValidator


@dataclass(frozen=True)
class AnswerServices:
    composer: AnswerComposer
    validator: OutcomeValidator
    models: AnswerModels


def composition_policy(path: Path) -> CompositionPolicy:
    return CompositionPolicy.model_validate_json(canonical_json(strict_json(path.read_text(encoding="utf-8"))))


def prepare_answers(catalog, *, artifacts, storage, providers,
                    policy: CompositionPolicy, clock=lambda: datetime.now(timezone.utc)):
    policy = CompositionPolicy.model_validate(policy)
    models = AnswerModels(policy, providers, ModelJournal(storage.child("models")))
    composer = AnswerComposer(policy=policy, catalog=catalog, artifacts=artifacts,
        loader=MaterialLoader(artifacts), assembler=PromptAssembler(policy), models=models)
    return AnswerServices(composer, OutcomeValidator(composer, clock=clock), models)

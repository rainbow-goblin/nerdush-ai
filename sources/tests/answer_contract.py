"""Build test answers with the configured schemas and production presentation path.

These helpers supply explicit dependencies for isolated tests. They do not own
answer models, formatting, pagination, or an alternative execution pipeline.
"""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import yaml

from nerdush.config import PresentationSettings, TelegramSettings
from nerdush.infrastructure_query.declaration import load_declaration
from nerdush.presentation.answer import render_answer as _render_answer
from nerdush.presentation.answer import render_problem_report as _render_problem_report
from nerdush.standards import load_standard

ROOT = Path(__file__).parents[1]


def interface(web_settings=None):
    """Load the same explicit YAML contract without credentials or a container."""
    config = yaml.safe_load((ROOT / "config.yml").read_text())
    defaults = deepcopy(config["agent"]["interface_defaults"])
    defaults["web_search"] = (
        web_settings.model_dump() if web_settings is not None else config["web_search"]
    )
    defaults["answer"]["presentation"]["delivery"] = config["telegram"]["delivery"]["default_table_delivery"]
    standard = load_standard(ROOT / config["agent"]["interface_standard_file"], defaults)
    declaration = load_declaration(ROOT / config["agent"]["e0_contract_file"], standard=standard)
    return standard, declaration


_STANDARD, _DECLARATION = interface()
_PRESENTATION = PresentationSettings.model_validate(
    yaml.safe_load((ROOT / "config.yml").read_text())["agent"]["e0"]["presentation"]
)
AnswerDraft = _STANDARD.answer_model
AnswerContent = _STANDARD.models["AnswerContent"]
AnswerBlock = _STANDARD.models["AnswerBlock"]
Column = _STANDARD.models["Column"]
Presentation = _STANDARD.models["Presentation"]


def render_answer(draft, service, *, scope, settings=None, language="en"):
    """Exercise the actual renderer with injected schemas and quantity policy."""
    settings = (settings or _PRESENTATION).model_copy(
        update={"quantity_units": _STANDARD.quantities}
    )
    return _render_answer(
        _STANDARD.normalize_answer(draft), service, scope=scope, settings=settings,
        language=language, declaration=_DECLARATION,
    )


def render_problem_report(result, *, settings, language):
    """Give command-rendering tests explicit presentation dependencies."""
    return _render_problem_report(
        result, settings=settings, language=language, declaration=_DECLARATION,
        presentation=yaml.safe_load((ROOT / "YAML/standards/actions.yml").read_text())["commands"]["live_crit"]["presentation"],
    )


async def deliver_answer(update, text, chunk_size=4000, *, table_page_rows=10):
    """Use the production delivery path without retaining a Telegram session."""
    from nerdush.telegram.handlers import _deliver_reply

    settings = TelegramSettings(
        reply_chunk_size=chunk_size, reply_table_page_rows=table_page_rows,
    )
    container = SimpleNamespace(settings=SimpleNamespace(telegram=settings))
    message_ids = []
    await _deliver_reply(
        update, context=None, container=container, text=text,
        delivered_message_ids=message_ids,
    )
    return tuple(message_ids)

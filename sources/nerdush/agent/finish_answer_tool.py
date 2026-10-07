"""Select retained evidence as a terminal answer, without retyping rows or another LLM call."""

import logging
from copy import deepcopy
from pathlib import Path

from langchain_core.tools import StructuredTool
from pydantic import ValidationError

from nerdush.prompts import load_prompt_file

from .presentation import AnswerDraft

logger = logging.getLogger(__name__)


def normalize_answer_payload(value: dict) -> dict:
    """Preserve useful content while removing undeclared or invalid optional declarations."""
    value = deepcopy(value)
    if "result_refs" in value and isinstance(value.get("presentation", {}), dict):
        value.setdefault("presentation", {}).setdefault("result_refs", value.pop("result_refs"))
    content = value.get("content")
    if isinstance(content, str):
        value["content"] = {"paragraphs": [content]}
    elif not isinstance(content, dict):
        value["content"] = {}
    for field in ("paragraphs", "caveats"):
        if isinstance(value["content"].get(field), str):
            value["content"][field] = [value["content"][field]]
    removed = []
    while True:
        try:
            draft = AnswerDraft.model_validate(value)
            if removed:
                logger.warning("FINISH_ARGUMENTS_NORMALIZED fields=%s", sorted(set(removed)))
            return draft.model_dump()
        except ValidationError as exc:
            changed = False
            # Revalidate after each removal: several errors can describe one
            # optional record, whose deletion shifts otherwise valid siblings.
            for error in exc.errors():
                path = error["loc"]
                if not path:
                    continue
                parent = value
                try:
                    for key in path[:-1]:
                        parent = parent[key]
                    key = path[-1]
                    if error["type"] == "missing":
                        # A broken optional fact/column/block must not discard useful siblings.
                        owner = value
                        for part in path:
                            if isinstance(owner, list):
                                owner.pop(part)
                                changed = True
                                break
                            owner = owner.get(part, {})
                    elif (isinstance(parent, dict) and key in parent) or (
                        isinstance(parent, list) and isinstance(key, int) and key < len(parent)
                    ):
                        parent.pop(key)
                        changed = True
                    if changed:
                        removed.append(".".join(map(str, path)))
                        break
                except (KeyError, IndexError, TypeError, AttributeError):
                    continue
            if not changed:
                raise


class FinishingTool(StructuredTool):
    """Advertise the strict contract, normalizing provider arguments before validation."""

    def _parse_input(self, tool_input, tool_call_id):
        """Prevent schema noise from terminating the turn with an internal error message."""
        if isinstance(tool_input, dict):
            tool_input = normalize_answer_payload(tool_input)
        return super()._parse_input(tool_input, tool_call_id)


def register_finish_answer_tool(prompt_file: str):
    """Tool arguments declare the view; normal conversational answers remain text."""

    async def finish_answer(content, presentation=None):
        draft = AnswerDraft(content=content, presentation=presentation or {})
        return draft.model_dump_json()

    return FinishingTool.from_function(
        name="finish_answer",
        coroutine=finish_answer,
        args_schema=AnswerDraft,
        return_direct=True,
        description=load_prompt_file(Path(__file__).resolve().parents[2] / prompt_file),
    )

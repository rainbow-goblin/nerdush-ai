"""Select retained evidence as a terminal answer, without retyping rows or another LLM call."""

from pathlib import Path

from langchain_core.tools import StructuredTool

from nerdush.prompts import load_prompt_file

from .presentation import AnswerDraft


def register_finish_answer_tool(prompt_file: str):
    """Tool arguments declare the view; normal conversational answers remain text."""

    async def finish_answer(content, presentation=None):
        draft = AnswerDraft(content=content, presentation=presentation or {})
        return draft.model_dump_json()

    return StructuredTool.from_function(
        name="finish_answer",
        coroutine=finish_answer,
        args_schema=AnswerDraft,
        return_direct=True,
        description=load_prompt_file(Path(__file__).resolve().parents[2] / prompt_file),
    )

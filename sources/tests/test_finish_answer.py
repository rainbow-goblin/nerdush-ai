"""Real model/tool graph and Telegram delivery, without provider API calls."""

import json

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from nerdush.agent.presentation import (
    AnswerContent,
    AnswerDraft,
    Presentation,
    render_answer,
)
from nerdush.presentation.delivery import RenderedAnswer
from nerdush.telegram.handlers import _deliver_reply
from nerdush.telegram.paging import PendingReply
from test_agent_service import ScriptedModel
from test_agent_service import runtime as runtime  # noqa: PLC0414
from test_telegram_paging import environment as telegram_environment


class FinishingModel(ScriptedModel):
    """Choose the original retained result, then finish through the terminal tool."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(list(messages))
        evidence = next(
            (
                message
                for message in reversed(messages)
                if isinstance(message, ToolMessage)
            ),
            None,
        )
        if evidence is None:
            message = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "query_topology",
                        "id": "query",
                        "args": {
                            "request": {
                                "query": "GET hosts\nColumns: name AS host, hardware.memory.usable_bytes AS ram\nOrderBy: name"
                            }
                        },
                    }
                ],
            )
        else:
            assert evidence.name != "finish_answer", (
                "terminal tool must avoid a third model call"
            )
            result = json.loads(evidence.content)
            message = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "finish_answer",
                        "id": "finish",
                        "args": {
                            "content": {"paragraphs": ["Selected inventory."]},
                            "presentation": {
                                "kind": "table",
                                "purpose": "list",
                                "delivery": "all",
                                "result_refs": [result["result_ref"]],
                            },
                        },
                    }
                ],
            )
        return ChatResult(generations=[ChatGeneration(message=message)])


@pytest.mark.parametrize("stream", [False, True])
async def test_terminal_answer_keeps_full_rows_after_source_release_and_avoids_extra_call(
    runtime, stream
):
    agent, _, sessions, service = runtime
    model = FinishingModel()
    agent.models.instance = model
    agent._agents.clear()
    answer = await agent.respond(
        "telegram:1:2:session",
        "List all RAM inventory",
        request_id="finish",
        progress_callback=(lambda event: None) if stream else None,
    )
    assert isinstance(answer, RenderedAnswer) and answer.delivery == "all"
    assert all(name in answer for name in ("alpha", "beta", "gamma"))
    assert len(model._seen) == 2
    assert not service.results and not service.active_scopes
    pending = PendingReply.parse(answer, chunk_size=4000, page_rows=1, width_chars=100)
    assert pending.total == 3 and pending.delivery == "all"
    assert sessions.append_turn.await_args.args[2] == answer


async def test_explicit_all_delivers_37_rows_without_repeating_page_question():
    message, update, context, container, runtime = telegram_environment()
    rows = [{"host": f"node-{i:02d}", "ip": f"192.0.2.{i}"} for i in range(37)]
    from types import SimpleNamespace

    service = SimpleNamespace(
        result=lambda *args, **kwargs: {"rows": rows, "query_complete": True}
    )
    answer = render_answer(
        AnswerDraft(
            content=AnswerContent(),
            presentation=Presentation(
                kind="table", purpose="list", delivery="all", result_refs=["selection"]
            ),
        ),
        service,
        scope="turn",
    )
    assert await _deliver_reply(
        update, context=context, container=container, text=answer
    )
    sent = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
    assert "node-36" in sent and "37" in sent
    assert (
        "Show all" not in sent and runtime.pending_reply("telegram:123:0:456") is None
    )


async def test_large_all_request_still_requires_delivery_choice():
    message, update, context, container, runtime = telegram_environment()
    text = "| Host | IP |\n|---|---|\n" + "\n".join(
        f"| node-{i} | 192.0.2.1 |" for i in range(1001)
    )
    answer = RenderedAnswer(text, delivery="all")
    assert not await _deliver_reply(
        update, context=context, container=container, text=answer
    )
    pending = runtime.pending_reply("telegram:123:0:456")
    assert pending.shown == 0 and pending.total == 1001
    assert "Found" in message.reply_text.await_args.args[0]

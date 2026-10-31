import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from redis.exceptions import ResponseError

from nerdush.agent.runtime_context import AgentRuntimeContext
from nerdush.agent.segment_tools import build_conversation_segment_tools
from nerdush.memory.session_records import SessionMessageRecord
from nerdush.memory.conversation_segments import (
    _schema_field_already_exists,
    ConversationEvent,
    SegmentSummarizer,
    SegmentSummary,
    _session_key,
    _text_search_filter,
    build_passport,
)
from nerdush.config import ConversationSegmentSettings
from nerdush.models.registry import ResolvedChatCandidate


# Set up the test scenario for records.
def _records() -> list[SessionMessageRecord]:
    return [
        SessionMessageRecord(
            id="m1", seq=81, role="user", content="Check /dev/da7", created_at=1_786_875_262
        ),
        SessionMessageRecord(
            id="m2", seq=82, role="assistant", content="It may be DEGRADED", created_at=1_786_877_225
        ),
    ]


# Regression case: session key is safe and deterministic.
def test_session_key_is_safe_and_deterministic() -> None:
    session_id = (
        "telegram:-1002297313639:0:392865341:"
        "4ea684de-a529-463b-b087-066934349c15"
    )

    first = _session_key(session_id)
    second = _session_key(session_id)

    assert first == second
    assert len(first) == 64
    assert all(char in "0123456789abcdef" for char in first)


# Regression case: duplicate schema field is an idempotent migration result.
def test_duplicate_schema_field_is_an_idempotent_migration_result() -> None:
    assert _schema_field_already_exists(
        ResponseError("Duplicate field in schema - session_key")
    )
    assert _schema_field_already_exists(ResponseError("Field already exists"))
    assert not _schema_field_already_exists(ResponseError("index unavailable"))


# Regression case: text search filter tokenizes numeric ids and uuid safely.
def test_text_search_filter_tokenizes_numeric_ids_and_uuid_safely() -> None:
    query = _text_search_filter(
        "telegram 392865341 e892cb46-2bfe-42fa-98bb-6e13d44dc105"
    )

    assert "392865341" not in query
    assert "e892cb46" in query
    assert "\\" not in query


# Regression case: passport id and hash are stable without resolution claims.
def test_passport_id_and_hash_are_stable_without_resolution_claims() -> None:
    kwargs = dict(
        records=_records(),
        tenant_id="telegram",
        user_id="42",
        session_id="sess-8f31",
        thread_id="telegram:1:0:42:sess-8f31",
        chunk_no=7,
        close_reason="context_budget",
        summary=SegmentSummary(
            title="ZFS latency",
            summary="The conversation discussed observed latency.",
            exact_literals=["/dev/da7", "DEGRADED"],
            open_questions=["Cause is not confirmed"],
        ),
        summary_origin="local_llm",
        archive_status="complete",
    )
    first = build_passport(**kwargs)
    second = build_passport(**kwargs)
    assert first.chunk_id == "sess-8f31:0007"
    assert first.content_hash == second.content_hash
    assert first.resolution_state == "unknown"
    assert first.started_at_epoch == 1_786_875_262
    assert first.transcript_ref.from_seq == 81


# Regression case: passport hash changes if raw transcript changes.
def test_passport_hash_changes_if_raw_transcript_changes() -> None:
    summary = SegmentSummary(title="t", summary="s")
    first = build_passport(
        records=_records(), tenant_id="t", user_id="u", session_id="s",
        thread_id="thread", chunk_no=1, close_reason="explicit_end",
        summary=summary, summary_origin="local_llm", archive_status="complete",
    )
    changed = _records()
    changed[-1].content = "different"
    second = build_passport(
        records=changed, tenant_id="t", user_id="u", session_id="s",
        thread_id="thread", chunk_no=1, close_reason="explicit_end",
        summary=summary, summary_origin="local_llm", archive_status="complete",
    )
    assert first.content_hash != second.content_hash


# Regression case: text search filter scopes all or terms to each field.
def test_text_search_filter_scopes_all_or_terms_to_each_field() -> None:
    query = _text_search_filter("ZFS latency")

    assert query == (
        "(@title:(ZFS|latency)|@summary:(ZFS|latency)|"
        "@topics_text:(ZFS|latency)|@entities_text:(ZFS|latency)|"
        "@exact_literals_text:(ZFS|latency))"
    )


# Regression case: text search filter uses match all for empty input.
def test_text_search_filter_uses_match_all_for_empty_input() -> None:
    assert _text_search_filter("?! 392865341") == ""


# Regression case: segment summary schema stays within llama grammar limit.
def test_segment_summary_schema_stays_within_llama_grammar_limit() -> None:
    summary_schema = SegmentSummary.model_json_schema()["properties"]["summary"]

    assert summary_schema["maxLength"] <= 2000


# Regression case: segment summarizer retries length limit with larger passport budget.
def test_segment_summarizer_retries_length_limit_with_larger_passport_budget() -> None:
    class LengthFinishReasonError(Exception):
        pass

    class FakeStructuredModel:
        # Initialize FakeStructuredModel from the supplied settings and collaborators.
        def __init__(self, max_tokens: int):
            self.max_tokens = max_tokens

        # Set up the test scenario for ainvoke.
        async def ainvoke(self, _prompt: str) -> SegmentSummary:
            if self.max_tokens == 8192:
                raise LengthFinishReasonError("length")
            return SegmentSummary(title="Recovered", summary="Complete passport")

    class FakeChatModel:
        # Initialize FakeChatModel from the supplied settings and collaborators.
        def __init__(self, max_tokens: int):
            self.max_tokens = max_tokens

        # Set up the test scenario for with structured output.
        def with_structured_output(self, _schema):
            return FakeStructuredModel(self.max_tokens)

    class FakeModels:
        # Initialize FakeModels from the supplied settings and collaborators.
        def __init__(self):
            self.token_limits: list[int] = []

        # Resolve chat candidates.
        def resolve_chat_candidates(self, *_args, **_kwargs):
            return [ResolvedChatCandidate("deepseek", "fireworks")]

        # Set up the test scenario for chat.
        def chat(self, *_args, options, **_kwargs):
            max_tokens = int(options["max_tokens"])
            self.token_limits.append(max_tokens)
            return FakeChatModel(max_tokens)

        # Set up the test scenario for connection.
        @staticmethod
        def connection(_name):
            return SimpleNamespace(driver="fireworks")

    models = FakeModels()
    settings = ConversationSegmentSettings()
    settings.segment_summary.summary_max_tokens = 8192
    settings.segment_summary.summary_retry_max_tokens = 16384
    summarizer = SegmentSummarizer(models, settings)

    summary, origin, status = asyncio.run(summarizer.summarize(_records()))

    assert models.token_limits == [8192, 16384]
    assert summary.title == "Recovered"
    assert origin == "fireworks_llm"
    assert status == "complete"


# Regression case: get tool hides cross user chunk even with known chunk id.
def test_get_tool_hides_cross_user_chunk_even_with_known_chunk_id() -> None:
    passport = build_passport(
        records=_records(), tenant_id="telegram", user_id="other-user",
        session_id="s", thread_id="thread", chunk_no=1,
        close_reason="explicit_end", summary=SegmentSummary(title="t", summary="s"),
        summary_origin="local_llm", archive_status="complete",
    )
    store = SimpleNamespace(
        get=AsyncMock(return_value=passport),
        transcript=AsyncMock(),
    )
    tool = next(
        item
        for item in build_conversation_segment_tools(store)
        if item.name == "get_conversation_segment"
    )
    runtime = SimpleNamespace(
        context=AgentRuntimeContext(
            tenant_id="telegram",
            user_id="42",
            session_id="s",
            thread_id="thread-42",
        )
    )

    result = asyncio.run(
        tool.coroutine(
            chunk_id="s:0001",
            context_before=0,
            context_after=0,
            runtime=runtime,
        )
    )

    assert result == "Conversation segment not found."
    store.transcript.assert_not_awaited()


def test_event_pages_keep_their_own_cursor_and_complete_source_references() -> None:
    passport = build_passport(records=_records(),tenant_id='telegram',user_id='42',
        session_id='s',thread_id='telegram:1:0:42:s',chunk_no=1,close_reason='explicit_end',
        summary=SegmentSummary(title='Events',summary='Three source-backed events.'),
        summary_origin='local_llm',archive_status='complete')
    passport.events = [ConversationEvent(event_id=f'e{i}',kind='claim',text='large claim '*1000,
        source='user',message_refs=[{'message_id':'m1','seq':81,'role':'user','content_hash':'source-hash'}])
        for i in range(3)]
    store = SimpleNamespace(get=AsyncMock(return_value=passport))
    read = build_conversation_segment_tools(store)[1].coroutine
    runtime = SimpleNamespace(context=AgentRuntimeContext('telegram','42','s','telegram:1:0:42:s'))

    async def pages():
        cursor,seen = None,[]
        while True:
            response=json.loads(await read(chunk_id=passport.chunk_id,view='events',cursor=cursor,
                                            max_tokens=1000,runtime=runtime))
            assert 'error' not in response,response
            assert response['topology_reference_coverage']['complete'] is True
            for event in response['events']:
                assert event['message_refs'][0]['message_id']=='m1'
                assert event['text_in_source_messages'] is True
                seen.append(event['event_id'])
            if response['complete']:
                assert response['next_cursor'] is None
                break
            assert response['next_cursor'] and response['next_cursor']!=cursor
            cursor=response['next_cursor']
        return seen

    assert asyncio.run(pages())==['e0','e1','e2']

import asyncio

import pytest

from nerdush.telegram.runtime import TelegramRuntime


def test_exception_inside_track_request_propagates() -> None:
    async def exercise() -> None:
        runtime = TelegramRuntime()
        conversation_id = "telegram:1:0:2"
        with pytest.raises(RuntimeError, match="boom"):
            async with runtime.track_request(conversation_id, operation="agent_response"):
                raise RuntimeError("boom")

    asyncio.run(exercise())


def test_exception_still_propagates_if_the_tracking_entry_is_already_gone() -> None:
    # Simulates the race this guards against: another concurrent request for
    # the same conversation finished first and, finding the shared dict
    # empty, already popped the whole conversation_id entry before this
    # request's own cleanup runs. A `return` inside `finally` would silently
    # swallow the exception below instead of letting it propagate.
    async def exercise() -> None:
        runtime = TelegramRuntime()
        conversation_id = "telegram:1:0:2"
        with pytest.raises(RuntimeError, match="boom"):
            async with runtime.track_request(conversation_id, operation="agent_response"):
                del runtime._active_requests[conversation_id]
                raise RuntimeError("boom")

    asyncio.run(exercise())


def test_cleanup_is_a_harmless_no_op_when_the_entry_is_already_gone() -> None:
    async def exercise() -> None:
        runtime = TelegramRuntime()
        conversation_id = "telegram:1:0:2"
        async with runtime.track_request(conversation_id, operation="agent_response"):
            del runtime._active_requests[conversation_id]
        # No exception on exit, and no crash from the finally block trying to
        # clean up an entry that is already gone.
        assert runtime.active_requests(conversation_id) == ()

    asyncio.run(exercise())


def test_request_tracking_exposes_state_and_cleans_up() -> None:
    async def exercise() -> None:
        runtime = TelegramRuntime()
        conversation_id = "telegram:1:0:2"

        async with runtime.track_request(
            conversation_id,
            operation="agent_response",
        ) as request:
            tracked = runtime.active_requests(conversation_id)
            assert tracked == (request,)
            assert tracked[0].state == "queued"
            assert tracked[0].request_id
            assert tracked[0].started_at > 0
            assert tracked[0].started_at_iso.endswith("+00:00")

            request.state = "running"
            assert runtime.active_requests(conversation_id)[0].state == "running"

        assert runtime.active_requests(conversation_id) == ()

    asyncio.run(exercise())


def test_conversation_lock_serializes_stateful_work_only() -> None:
    async def exercise() -> None:
        runtime = TelegramRuntime()
        conversation_id = "telegram:1:0:2"
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        second_entered = asyncio.Event()

        async def first() -> None:
            async with runtime.conversation_lock(conversation_id):
                first_entered.set()
                await release_first.wait()

        async def second() -> None:
            await first_entered.wait()
            async with runtime.conversation_lock(conversation_id):
                second_entered.set()

        first_task = asyncio.create_task(first())
        second_task = asyncio.create_task(second())
        await first_entered.wait()
        await asyncio.sleep(0)
        assert not second_entered.is_set()

        release_first.set()
        await asyncio.gather(first_task, second_task)
        assert second_entered.is_set()

    asyncio.run(exercise())


def test_forward_buffer_flushes_in_order_without_request_tracking() -> None:
    runtime = TelegramRuntime()
    conversation_id = "telegram:1:0:2"

    assert runtime.active_requests(conversation_id) == ()
    assert runtime.add_pending_forward(conversation_id, "forward-1") == 1
    assert runtime.add_pending_forward(conversation_id, "forward-2") == 2

    items = runtime.take_pending_forwards(conversation_id)
    assert [item.text for item in items] == ["forward-1", "forward-2"]
    assert runtime.take_pending_forwards(conversation_id) == ()


def test_stale_forward_buffer_is_expired() -> None:
    runtime = TelegramRuntime()
    conversation_id = "telegram:1:0:2"
    runtime.add_pending_forward(conversation_id, "old")
    runtime._pending_forwards[conversation_id][0].received_at = 0

    assert runtime.expire_pending_forwards() == 1
    assert runtime.take_pending_forwards(conversation_id) == ()

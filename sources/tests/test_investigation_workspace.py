import asyncio
import json

from nerdush.memory.investigations import InvestigationWorkspaceRepository


class _Redis:
    # Initialize _Redis from the supplied settings and collaborators.
    def __init__(self) -> None:
        self.values = {}
        self.ttls = {}

    # Retrieve the requested value.
    async def get(self, key):
        return self.values.get(key)

    # Set the requested value.
    async def set(self, key, value, ex=None):
        self.values[key] = value
        self.ttls[key] = ex
        return True


# Regression case: workspace survives context passes without storing raw payloads.
def test_workspace_survives_context_passes_without_storing_raw_payloads() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> None:
        redis = _Redis()
        repository = InvestigationWorkspaceRepository(redis, ttl_seconds=7_200)
        workspace = await repository.start_or_continue(
            "telegram:private-user",
            request_type="root_cause_analysis",
            objective="Find a remote packet-loss dependency",
            original_request="Why is the service slow?",
            entities=["app-api"],
            symptoms=["latency"],
            assumptions=[],
        )
        assert "private-user" not in workspace.thread_ref

        updated = await repository.record_context_pass(
            "telegram:private-user",
            evidence_manifest=[
                {
                    "evidence_id": "E1",
                    "payload_hash": "abc",
                    "payload_tokens": 900,
                }
            ],
            loaded_refs=["request:E1:part:1"],
            pending_refs=["request:E1:part:2"],
            evidence_tokens=900,
            window_tokens=131_072,
        )
        assert updated is not None
        assert updated.context_passes[0].pending_refs == ["request:E1:part:2"]
        stored = next(iter(redis.values.values()))
        assert "raw packet capture" not in stored
        assert json.loads(stored)["schema"] == "investigation-workspace/v1"
        assert next(iter(redis.ttls.values())) == 7_200

    asyncio.run(scenario())


# Regression case: a followup turn continues the active workspace.
def test_a_followup_turn_continues_the_active_workspace() -> None:
    # Set up the test scenario for scenario.
    async def scenario() -> None:
        repository = InvestigationWorkspaceRepository(_Redis())
        first = await repository.start_or_continue(
            "thread",
            request_type="incident_investigation",
            objective="Investigate latency",
            original_request="Service is slow",
            entities=["app"],
            symptoms=["latency"],
            assumptions=[],
        )
        second = await repository.start_or_continue(
            "thread",
            request_type="network_diagnostics",
            objective="Check the remote path",
            original_request="Look at sw-01 too",
            entities=["sw-01"],
            symptoms=["packet loss"],
            assumptions=[],
        )
        assert second.investigation_id == first.investigation_id
        assert second.entities == ["app", "sw-01"]
        assert second.symptoms == ["latency", "packet loss"]

    asyncio.run(scenario())

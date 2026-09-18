"""Real UD service -> planner -> DSL -> graph, with schema-declared identities."""

from unittest import IsolatedAsyncioTestCase
from pydantic import Field

from nerdush.capabilities.registration import SchemaBinding
from nerdush.contracts.base import FrozenValue, Identifier, JsonObject
from nerdush.contracts.intent import ActionRequest
from nerdush.contracts.policy import OutputPolicy
from nerdush.contracts.understanding import AdaptiveMeaning, EntityAlias, EntitySnapshot
from nerdush.nlp.catalog import compile_catalog
from nerdush.turn.understanding import UnderstandingService
from tests.engines.fixtures import fixture, rebuild
from tests.engines.test_lifecycle import graph, lifecycle
from tests.understanding.fixtures import AdaptiveSpy, FakeParser, settings


class HostIdArgs(FrozenValue):
    target: Identifier = Field(json_schema_extra={
        "x-nerdush-slot": {"kind": "asset_ref", "entity_type": "host"},
        "x-nerdush-bind": {"source": "target_id"}})


def harness(text, *, adaptive=None, bind_id=True):
    h = fixture("action")
    if bind_id:
        schemas = tuple(SchemaBinding(s.schema_ref, HostIdArgs) if s.schema_ref == "monitoring.args/v1" else s
                        for s in h.f.registration.schemas)
        rebuild(h, schemas=schemas)
    parser = FakeParser()
    parser.languages = tuple(h.catalog.manifest.policy.required_languages)
    compiled = compile_catalog(h.catalog.manifest, parser)
    parser.calls.clear()
    config = settings()
    config = config.model_copy(update={"languages": tuple(v for v in config.languages if v.language in parser.languages)})
    snapshot = EntitySnapshot(scope=h.turn.scope, revision="engine-test",
        aliases=tuple(EntityAlias(alias=t.canonical_name, target=t) for t in h.f.f.targets))
    h.turn = h.turn.model_copy(update={"user_text": text})
    life = lifecycle(h)
    life.understanding = UnderstandingService(h.catalog.manifest, compiled, parser, config,
        lambda _: snapshot, h.catalog.validate_payload, adaptive=adaptive)
    return h, life, parser


class UnderstandingEngineTests(IsolatedAsyncioTestCase):
    async def test_ud_action_target_id_reaches_tool_with_one_parse(self):
        h, life, parser = harness("Show A")
        state = await graph(life).run(life.request)
        self.assertEqual((state.status, state.problem), ("completed", None))
        self.assertEqual(state.plan.engine, "action")
        self.assertEqual(state.understanding.intent.source, "ud")
        self.assertEqual(state.plan.steps[0].arguments.unpack()["target"], "host:A")
        self.assertEqual(h.tools.calls[0].invocation.arguments.unpack()["target"], "host:A")
        self.assertTrue(state.execution.context.live.complete)
        self.assertEqual(len(parser.calls), 1)

    async def test_canonical_name_ud_recipe_still_executes_unchanged(self):
        h, life, parser = harness("Show A", bind_id=False)
        state = await graph(life).run(life.request)
        self.assertEqual(state.plan.engine, "action")
        self.assertEqual(state.execution.status, "completed")
        self.assertEqual(h.tools.calls[0].invocation.arguments.unpack()["target"], "A")
        self.assertEqual(len(parser.calls), 1)

    async def test_adaptive_action_obeys_same_exact_identity_form_as_ud(self):
        for value, valid in (("host:A", True), ("A", False), ("host:unknown", False)):
            meaning = AdaptiveMeaning(status="resolved", kind="action", objective="Host status", confidence=1.0,
                target_ids=("host:A",), output=OutputPolicy(language="en"), actions=(ActionRequest(
                    action_id="monitoring.host_status", arguments=JsonObject.from_value("monitoring.args/v1", {"target": value})),))
            adaptive = AdaptiveSpy(meaning)
            h, life, parser = harness("Status A", adaptive=adaptive)
            state = await graph(life).run(life.request)
            with self.subTest(value=value):
                self.assertEqual(state.status, "completed")
                self.assertEqual(state.plan.engine, "action" if valid else "clarification")
                self.assertEqual(len(h.tools.calls), int(valid))
                self.assertEqual(len(adaptive.calls), 1)
                self.assertEqual(len(parser.calls), 1)

from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from nerdush.contracts.base import FrozenValue, JsonObject
from nerdush.contracts.composition import (AnswerDocument, AnswerTable, SemanticReview, SourceSelection,
                                         TableColumn, TableOutputBinding)
from nerdush.contracts.engines import ArtifactWrite
from nerdush.contracts.lifecycle import CompositionRequest
from nerdush.contracts.policy import OutputPolicy
from nerdush.capabilities.registration import SchemaBinding
from tests.acquisition.fixtures import wire as acquisition_wire
from tests.composition.fixtures import composed, fixture, validation_request, wire
from tests.engines.fixtures import rebuild, replan


class Row(FrozenValue):
    host: str
    status: str


class Rows(FrozenValue):
    rows: tuple[Row, ...]


class OutputTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    async def table_fixture(self, sizes=(180, 148)):
        h = await fixture(self.temp.name)
        schemas = (*h.f.registration.schemas, SchemaBinding("fixture.rows/v1", Rows))
        rebuild(h, schemas=schemas)
        h.intent = h.intent.model_copy(update={"output": OutputPolicy(shape="table", language="en", columns=("host", "status"))})
        replan(h)
        acquisition_wire(h, self.temp.name)
        columns = (TableColumn(name="host", pointer="/host"), TableColumn(name="status", pointer="/status"))
        h.answer_policy = h.answer_policy.model_copy(update={"table_outputs": (
            TableOutputBinding(schema_ref="fixture.rows/v1", rows_pointer="/rows", columns=columns),)})
        wire(h, self.temp.name)
        result = (await h.runtime.execute_round(h.request)).result
        # Supply two full retained datasets as additional raw artifacts of the
        # corresponding controlled source steps. This isolates answer projection
        # from acquisition (whose pagination/merger contracts have separate gates).
        references = []
        steps = []
        for n, (step, count) in enumerate(zip(result.steps, sizes)):
            value = JsonObject.from_value("fixture.rows/v1", {"rows": [
                {"host": f"host-{n}-{i}", "status": "up|ok\nready"} for i in range(count)]})
            ref = await h.services.artifacts.retain(ArtifactWrite(scope=h.plan.scope, operation_key="rows:" + str(n),
                data_type="tool_raw", payload=value))
            references.append(ref)
            steps.append(step.model_copy(update={"raw_refs": (*step.raw_refs, ref)}))
        result = result.model_copy(update={"steps": tuple(steps)})
        references = list(dict.fromkeys(references))
        request = CompositionRequest(input=h.turn, plan=h.plan, execution=result, attempt=0,
            operation_key="table:compose", model_remaining=h.request.model_remaining)
        def table(value, _):
            if isinstance(value, SemanticReview): return value
            return value.model_copy(update={"prose": "", "citations": (*value.citations, *(r.artifact_id for r in references)),
                "table": AnswerTable(sources=tuple(SourceSelection(artifact_id=r.artifact_id, pointer="/rows") for r in references),
                                     columns=columns)})
        h.provider.hook = table
        return h, request, references, columns

    async def test_all_328_rows_from_both_sources_are_rendered_without_caps(self):
        h, request, refs, _ = await self.table_fixture()
        response = await h.answers.composer.compose(request)
        validation = validation_request(request, response.draft, calls=1)
        result = await h.answers.validator.validate(validation)
        self.assertEqual(result.verdict.status, "accepted")
        self.assertEqual(response.draft.text.count("| host-"), 328)
        self.assertIn("host-1-147", response.draft.text)
        self.assertIn("up\\|ok<br>ready", response.draft.text)
        self.assertEqual(len((await h.services.artifacts.read(h.plan.scope, refs[0])).unpack()["rows"]), 180)
        prompt = h.provider.calls[0][0]
        self.assertIn("host-1-147", prompt.canonical_json())

    async def test_empty_table_still_has_requested_columns(self):
        h, request, _, _ = await self.table_fixture((0, 0))
        response = await h.answers.composer.compose(request)
        self.assertIn("| host | status |", response.draft.text)
        result = await h.answers.validator.validate(validation_request(request, response.draft, calls=1))
        self.assertEqual(result.verdict.status, "accepted")

    async def test_model_cannot_drop_a_dataset_or_select_partial_nested_array(self):
        for variant in ("source", "pointer", "column", "prose_only"):
            with self.subTest(variant=variant), TemporaryDirectory() as directory:
                old = self.temp
                self.temp = type("Directory", (), {"name": directory})()
                h, request, _, _ = await self.table_fixture()
                self.temp = old
                hook = h.provider.hook
                def alter(value, prompt):
                    doc = hook(value, prompt)
                    table = doc.table
                    if variant == "source": table = table.model_copy(update={"sources": table.sources[:1]})
                    if variant == "pointer": table = table.model_copy(update={"sources": (
                        table.sources[0].model_copy(update={"pointer": "/rows/0"}), *table.sources[1:])})
                    if variant == "column": table = table.model_copy(update={"columns": (
                        TableColumn(name="host", pointer="/status"), table.columns[1])})
                    if variant == "prose_only": table = None
                    return doc.model_copy(update={"table": table, "prose": "Incomplete table"})
                h.provider.hook = alter
                response = await h.answers.composer.compose(request)
                result = await h.answers.validator.validate(validation_request(request, response.draft, calls=1))
                self.assertEqual(result.verdict.status, "repair_required")
                self.assertEqual(len(h.provider.calls), 1)

    async def test_structured_answer_is_validated_against_catalog_schema(self):
        h = await fixture(self.temp.name)
        replan(h, intent=h.intent.model_copy(update={"output": OutputPolicy(shape="structured", language="en",
                                                                          schema_ref="monitoring.status/v1")}))
        execution = (await h.runtime.execute_round(h.request)).result
        selected = next(r for r in execution.steps[0].raw_refs if r.data_type == "tool_raw")
        request = CompositionRequest(input=h.turn, plan=h.plan, execution=execution, attempt=0,
            operation_key="structured:compose", model_remaining=h.request.model_remaining)
        h.provider.hook = lambda value, _: value if isinstance(value, SemanticReview) else value.model_copy(update={
            "prose": "", "citations": (*value.citations, selected.artifact_id),
            "structured": SourceSelection(artifact_id=selected.artifact_id)})
        response = await h.answers.composer.compose(request)
        result = await h.answers.validator.validate(validation_request(request, response.draft, calls=1))
        self.assertEqual(result.verdict.status, "accepted")
        self.assertEqual(response.draft.text, (await h.services.artifacts.read(h.plan.scope, selected)).encoded)
        self.assertEqual(len(response.draft.evidence_refs), 3)

    async def test_no_model_calls_on_required_evidence_failure_and_all_gaps_disclosed(self):
        h = await fixture(self.temp.name)
        def fail(request, page):
            return page.model_copy(update={"facts": ()})
        h.source.hook = fail
        request, response, validation = await composed(h)
        result = await h.answers.validator.validate(validation)
        self.assertEqual(response.draft.outcome, "failure")
        self.assertEqual(result.verdict.status, "accepted")
        for missing in request.execution.context.live.missing_required_ids:
            self.assertIn(missing, response.draft.text)
        self.assertFalse(h.provider.calls)

    async def test_localized_deterministic_failure_is_available_for_every_ud_language(self):
        for language in ("en", "es", "he", "pt", "ru"):
            with self.subTest(language=language), TemporaryDirectory() as directory:
                h = await fixture(directory)
                replan(h, intent=h.intent.model_copy(update={"output": OutputPolicy(language=language)}))
                h.answer_policy = h.answer_policy.model_copy(update={"profiles": ()})
                wire(h, directory)
                _, response, validation = await composed(h)
                result = await h.answers.validator.validate(validation)
                self.assertEqual(result.verdict.status, "accepted")
                locale = next(l for l in h.answer_policy.locales if l.language == language)
                self.assertEqual(response.draft.text, locale.failure)
                self.assertEqual(response.draft.language, language)

    async def test_denied_plan_reports_denial_instead_of_asking_for_clarification(self):
        h = await fixture(self.temp.name)
        replan(h, authority=h.authority.model_copy(update={"permission_ids": ()}))
        self.assertEqual(h.plan.decision, "denied")
        _, response, validation = await composed(h)
        result = await h.answers.validator.validate(validation)
        locale = next(l for l in h.answer_policy.locales if l.language == "en")
        self.assertEqual(result.verdict.status, "accepted")
        self.assertIn(locale.denied, response.draft.text)
        self.assertNotIn(locale.clarification, response.draft.text)
        self.assertFalse(h.provider.calls or h.source.calls)

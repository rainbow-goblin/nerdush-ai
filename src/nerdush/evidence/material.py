"""Read the complete retained provenance closure without collecting again."""

from nerdush.contracts.acquisition import CollectionReceipt, EvidenceIndex, EvidenceProjection
from nerdush.contracts.composition import AnswerMaterial, MaterialItem
from nerdush.contracts.engines import ActionReceipt
from nerdush.contracts.invariants import check_execution


def evidence_roots(execution):
    roots = [(r, "live_evidence") for step in execution.steps for r in step.raw_refs]
    roots += [(o.raw, "live_evidence") for o in execution.context.live.observations if o.raw]
    roots += [(i.reference, "knowledge") for i in execution.context.knowledge.items]
    roots += [(r, "memory") for r in execution.context.memory.retrieved_segments]
    roots += [(r, "memory") for t in execution.context.memory.turns for r in t.attachment_refs]
    roots += [(s.reference, "style") for s in execution.context.style]
    return tuple(dict.fromkeys(roots))


class MaterialLoader:
    def __init__(self, artifacts):
        self.artifacts = artifacts

    async def load(self, plan, execution):
        check_execution(plan, execution)
        entries, payloads = {}, {}

        async def visit(ref, kind, root, ancestors):
            if ref.scope != plan.scope:
                raise ValueError("material_scope_mismatch")
            if ref.artifact_id in ancestors:
                raise ValueError("material_reference_cycle")
            key = (ref.artifact_id, kind)
            if key in entries:
                existing = entries[key]
                if existing.reference != ref:
                    raise ValueError("material_reference_conflict")
                entries[key] = existing.model_copy(update={"roots": tuple(dict.fromkeys((*existing.roots, root)))})
                return
            payload = payloads.get(ref)
            if payload is None:
                payload = await self.artifacts.read(plan.scope, ref)
                payloads[ref] = payload
            entries[key] = MaterialItem(reference=ref, kind=kind, roots=(root,), payload=payload)
            if kind not in {"live_evidence", "action"}:
                return  # Historical receipts cannot acquire current-plan authority.
            children = ()
            if payload.schema_ref == "nerdush.collection-receipt/v1":
                receipt = CollectionReceipt.model_validate_json(payload.encoded)
                if receipt.scope != plan.scope:
                    raise ValueError("collection_scope_mismatch")
                children = receipt.pages
            elif payload.schema_ref == "nerdush.evidence-index/v1":
                index = EvidenceIndex.model_validate_json(payload.encoded)
                children = (index.collection, *index.projections, *((index.output,) if index.output else ()))
            elif payload.schema_ref == "nerdush.evidence-projection/v1":
                projection = EvidenceProjection.model_validate_json(payload.encoded)
                req = next((r for r in plan.evidence if r.requirement_id == projection.requirement_id), None)
                if req is None or req.key != projection.key or projection.scope != plan.scope:
                    raise ValueError("projection_requirement_mismatch")
                children = projection.raw_refs
            elif payload.schema_ref == "nerdush.action-receipt/v1":
                receipt = ActionReceipt.model_validate_json(payload.encoded)
                step = next((s for s in plan.steps if s.step_id == receipt.step_id), None)
                if (receipt.turn_id != plan.turn_id or receipt.plan_digest != plan.fingerprint()
                        or step is None or step.binding_id != receipt.action_id or receipt.scope != plan.scope):
                    raise ValueError("action_receipt_binding_mismatch")
                children = tuple(dict.fromkeys((*((receipt.output_ref,) if receipt.output_ref else ()),
                    *(r for s in receipt.records for r in (*s.raw_refs, *((s.output_ref,) if s.output_ref else ()))))))
            for child in children:
                await visit(child, kind, root, ancestors | {ref.artifact_id})

        for ref, kind in evidence_roots(execution):
            await visit(ref, kind, ref, set())
        return AnswerMaterial(scope=plan.scope, execution_digest=execution.fingerprint(), items=tuple(entries.values()))

    async def stable_catalog(self, memory):
        if memory.stable_catalog is None:
            return ""
        return (await self.artifacts.read(memory.scope, memory.stable_catalog)).encoded


def model_material(material):
    """Omit duplicate wrapper/page envelopes when their complete typed output exists.

    Full projections and complete tool outputs remain; no rows, targets, fields or
    strings are capped. Source pages without a merged output remain available.
    """
    excluded = {"nerdush.evidence-index/v1", "nerdush.collection-receipt/v1", "nerdush.action-receipt/v1",
                "nerdush.composition-receipt/v1", "nerdush.answer-validation-audit/v1"}
    covered_pages = set()
    by_id = {i.reference.artifact_id: i for i in material.items}
    for item in material.items:
        if item.kind in {"live_evidence", "action"} and item.payload.schema_ref == "nerdush.evidence-index/v1":
            index = EvidenceIndex.model_validate_json(item.payload.encoded)
            if index.output is not None:
                collection = by_id[index.collection.artifact_id]
                receipt = CollectionReceipt.model_validate_json(collection.payload.encoded)
                covered_pages.update(r.artifact_id for r in receipt.pages)
    return tuple(i for i in material.items if i.payload.schema_ref not in excluded
                 and i.reference.artifact_id not in covered_pages)

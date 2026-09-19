"""Recheck current grants at the effect boundary, including cache/journal reads."""

from nerdush.contracts.engine_checks import EngineViolation, check_round
from nerdush.contracts.invariants import check_tool_call
from nerdush.contracts.planning import PlanningAuthority
from nerdush.contracts.target_bindings import bound_targets


class AuthorityGuard:
    def __init__(self, catalog, authority, clock):
        self.catalog, self.authority, self.clock = catalog, authority, clock

    async def current(self, execution):
        """Return the validated current snapshot for document-level ACL checks too."""
        now, plan = self.clock(), execution.plan
        check_round(execution, self.catalog.fingerprint, now)
        grant = PlanningAuthority.model_validate(await self.authority.current(plan.scope, plan.actor_id))
        now = self.clock()
        check_round(execution, self.catalog.fingerprint, now)
        if (grant.scope, grant.actor_id, grant.catalog_digest) != (plan.scope, plan.actor_id, plan.catalog_digest):
            raise EngineViolation("current_authority_binding_changed")
        if not grant.valid_from <= now < grant.expires_at or plan.engine not in grant.engines:
            raise EngineViolation("current_authority_expired_or_denied")
        if plan.requested_consultation and plan.requested_consultation not in grant.consultation_levels:
            raise EngineViolation("current_consultation_not_authorized")
        return grant

    async def check(self, execution, category, identifier, target_ids):
        plan = execution.plan
        grant = await self.current(execution)
        names = {"tools": "tool_id", "rag_collections": "collection_id"}
        owner = next((r.capability_id for r in self.catalog.manifest.resources if
                      any(getattr(v, names[category]) == identifier for v in getattr(r, category))), None)
        if owner not in plan.capability_ids or owner not in grant.capability_ids:
            raise EngineViolation("current_capability_not_authorized")
        permitted = {t.target_id: t for t in grant.targets}
        expected = {t.target_id: t for t in plan.targets}
        if any(t not in expected or permitted.get(t) != expected[t] for t in target_ids):
            raise EngineViolation("current_target_not_authorized")
        resource = self.catalog.lookup(category, identifier)
        required = set(resource.permission_ids)
        if category == "rag_collections":
            # Shared handler/schema owners are also part of planning authority.
            dependencies = (("handlers", "handler_id", resource.handler_id),
                            ("schemas", "schema_ref", resource.input_schema),
                            ("schemas", "schema_ref", resource.output_schema))
            for field, key, value in dependencies:
                dependency_owner = next(r.capability_id for r in self.catalog.manifest.resources
                    if any(getattr(v, key) == value for v in getattr(r, field)))
                if dependency_owner not in plan.capability_ids or dependency_owner not in grant.capability_ids:
                    raise EngineViolation("current_retrieval_dependency_not_authorized")
        if category == "tools":
            seen = set()
            def include(tool):
                if tool.tool_id in seen:
                    return
                seen.add(tool.tool_id)
                child_owner = next(r.capability_id for r in self.catalog.manifest.resources
                                   if any(t.tool_id == tool.tool_id for t in r.tools))
                if child_owner not in plan.capability_ids or child_owner not in grant.capability_ids:
                    raise EngineViolation("current_internal_capability_not_authorized")
                required.update(tool.permission_ids)
                for child in tool.internal_tools:
                    if child not in plan.permitted_tools:
                        raise EngineViolation("internal_tool_not_authorized")
                    include(self.catalog.lookup("tools", child))
            include(resource)
            if (resource.effect == "mutate") != (identifier in plan.mutating_tools):
                raise EngineViolation("tool_effect_changed")
            if resource.effect == "mutate" and not grant.allow_mutations:
                raise EngineViolation("current_mutation_not_authorized")
        if not required <= set(grant.permission_ids):
            raise EngineViolation("current_permission_revoked")
        return resource

    async def tool(self, request):
        check_tool_call(request.execution.plan, request.invocation)
        tool = await self.check(request.execution, "tools", request.invocation.tool_id, request.target_ids)
        if request.invocation.arguments.schema_ref != tool.input_schema:
            raise EngineViolation("tool_argument_schema_changed")
        self.catalog.validate_payload(request.invocation.arguments)
        properties = self.catalog.lookup("schemas", tool.input_schema).document.unpack().get("properties", {})
        values = request.invocation.arguments.unpack()
        selected = tuple(t for t in request.execution.plan.targets if t.target_id in request.target_ids)
        for name, spec in properties.items():
            if name not in values:
                continue
            matches = bound_targets(spec, values[name], selected)
            if matches is not None and len(matches) != 1:
                raise EngineViolation("tool_argument_target_changed")
        return tool

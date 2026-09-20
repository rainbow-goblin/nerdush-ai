"""Read-only catalog projection for planning; it exposes no handler lookup."""

from nerdush.contracts.planning import ArgumentBinding, PlanningPolicy
from nerdush.contracts.understanding import SlotSemantics


class PlanningConfigurationError(ValueError):
    pass


class Metadata:
    def __init__(self, manifest):
        categories = {"schemas": "schema_ref", "tools": "tool_id", "actions": "action_id",
                      "data_paths": "path_id", "collectors": "collector_id", "functions": "function_id",
                      "freshness": "policy_id", "rag_collections": "collection_id",
                      "permissions": "permission_id", "handlers": "handler_id"}
        self.capabilities = {r.capability_id: r for r in manifest.resources}
        self.values, self.owners = {}, {}
        for category, key in categories.items():
            self.values[category], self.owners[category] = {}, {}
            for owner in manifest.resources:
                for resource in getattr(owner, category):
                    identifier = getattr(resource, key)
                    if identifier in self.values[category]:
                        raise PlanningConfigurationError("duplicate catalog resource")
                    self.values[category][identifier] = resource
                    self.owners[category][identifier] = owner.capability_id

    def get(self, category, identifier):
        try:
            return self.values[category][identifier]
        except KeyError:
            raise PlanningConfigurationError(f"unknown {category}/{identifier}") from None

    def schema(self, identifier):
        return self.get("schemas", identifier).document.unpack()

    def closure(self, category, identifier, active=()):
        """Full nested tool/action permission and capability closure, no invocation."""
        key = (category, identifier)
        if key in active:
            raise PlanningConfigurationError("cyclic execution metadata")
        value = self.get(category, identifier)
        owners = {self.owners[category][identifier]}
        tools, permissions = set(), set()
        if category == "tools":
            tools.add(identifier)
            permissions.update(value.permission_ids)
            children = [("tools", child) for child in value.internal_tools]
        elif category == "collectors":
            children = [("tools", value.tool_id)]
        elif category == "actions":
            kinds = {"tool": "tools", "collector": "collectors", "action": "actions",
                     "function": "functions", "reducer": "functions", "renderer": "functions"}
            children = [(kinds[s.kind], s.binding_id) for s in value.steps]
        elif category == "rag_collections":
            permissions.update(value.permission_ids)
            children = []
        else:
            children = []
        # Dependencies may contribute schemas and handlers from another
        # capability. Preserve that ownership even when its tool is not a
        # top-level step (for example, an action's nested renderer).
        for field in ("input_schema", "output_schema"):
            schema_ref = getattr(value, field, None)
            if schema_ref is not None:
                children.append(("schemas", schema_ref))
        handler_id = getattr(value, "handler_id", None)
        if handler_id is not None and category != "handlers":
            children.append(("handlers", handler_id))
        for child in children:
            child_owners, child_tools, child_permissions = self.closure(*child, active=(*active, key))
            owners.update(child_owners)
            tools.update(child_tools)
            permissions.update(child_permissions)
        return owners, tools, permissions

    def validate_policy(self, policy: PlanningPolicy):
        for schema_ref in self.values["schemas"]:
            for field in self.schema(schema_ref).get("properties", {}).values():
                for annotation, model in (("x-nerdush-bind", ArgumentBinding), ("x-nerdush-slot", SlotSemantics)):
                    if annotation in field:
                        try:
                            model.model_validate(field[annotation], strict=True)
                        except ValueError as exc:
                            raise PlanningConfigurationError(f"invalid {annotation} in {schema_ref}") from exc
        for rule in policy.baselines:
            for path_id in rule.data_paths:
                path = self.get("data_paths", path_id)
                owner = self.capabilities[self.owners["data_paths"][path_id]]
                if path.scope != rule.target_kind or not set(rule.engines) <= set(owner.engines):
                    raise PlanningConfigurationError("baseline scope/engine differs from its catalog declaration")
        for preference in policy.collector_preferences:
            self.get("data_paths", preference.data_path)
            for collector_id in preference.collector_ids:
                if preference.data_path not in self.get("collectors", collector_id).data_paths:
                    raise PlanningConfigurationError("preferred collector does not provide requested path")
        for engine in policy.engines:
            for tool_id in engine.model.allowed_tools:
                tool = self.get("tools", tool_id)
                if not tool.model_visible or engine.engine not in tool.model_engines:
                    raise PlanningConfigurationError("model tool surface conflicts with catalog visibility")
            for source_id in engine.knowledge.sources:
                source = self.get("rag_collections", source_id)
                if engine.knowledge.mode == "required" and source.authority == "style_only":
                    raise PlanningConfigurationError("style-only retrieval cannot be required knowledge")

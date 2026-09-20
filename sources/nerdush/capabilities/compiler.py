"""Validate the entire explicit catalog before publishing any executable binding."""

from __future__ import annotations

from string import Formatter

from nerdush.contracts.base import JsonObject
from nerdush.contracts.catalog_resources import CapabilityResources, CatalogBuildPolicy
from nerdush.contracts.runtime_catalog import RuntimeCatalogManifest, planning_snapshot

from .registration import CapabilityRegistration, discover

# Every category has one global ID namespace and exactly one declaring owner.
RESOURCE_IDS = {
    "schemas": "schema_ref", "handlers": "handler_id", "permissions": "permission_id",
    "retries": "policy_id", "freshness": "policy_id", "tools": "tool_id",
    "data_types": "type_id", "data_paths": "path_id", "collectors": "collector_id",
    "functions": "function_id", "actions": "action_id", "datasets": "dataset_id",
    "rag_collections": "collection_id",
}


class CatalogError(ValueError):
    def __init__(self, code: str, location: str, message: str):
        self.code, self.location = code, location
        super().__init__(f"{code} [{location}]: {message}")


def _fail(code, location, message):
    raise CatalogError(code, location, message)


def _acyclic(graph, location):
    active, done = set(), set()

    def visit(node, path):
        if node in active:
            _fail("dependency_cycle", location, " -> ".join((*path, node)))
        if node in done:
            return
        active.add(node)
        for child in sorted(graph[node]):
            visit(child, (*path, node))
        active.remove(node)
        done.add(node)

    for node in sorted(graph):
        visit(node, ())


def _normalize(resources: CapabilityResources) -> CapabilityResources:
    update = {name: tuple(sorted(getattr(resources, name), key=lambda v: getattr(v, key)))
              for name, key in RESOURCE_IDS.items()}
    update.update(engines=tuple(sorted(resources.engines)), requires=tuple(sorted(resources.requires)))
    return resources.model_copy(update=update)


def compile_manifest(registrations: tuple[CapabilityRegistration, ...],
                     policy: CatalogBuildPolicy) -> RuntimeCatalogManifest:
    """No handlers run, no model parses, no external I/O and no partial output."""
    registrations = discover(registrations)
    resources = tuple(_normalize(r.declaration()) for r in registrations)
    owners = {r.capability_id: r for r in resources}
    indexes = {category: {} for category in RESOURCE_IDS}
    bindings = {b.schema_ref: b for registration in registrations for b in registration.schemas}
    for owner in resources:
        missing = set(owner.requires) - owners.keys()
        if missing:
            _fail("missing_capability", owner.capability_id, ", ".join(sorted(missing)))
        for category, field in RESOURCE_IDS.items():
            for value in getattr(owner, category):
                name = getattr(value, field)
                if name in indexes[category]:
                    _fail("duplicate_id", f"{category}/{name}", "resource already has an owner")
                indexes[category][name] = (owner.capability_id, value)
    _acyclic({r.capability_id: r.requires for r in resources}, "capabilities")

    def get(owner, category, name):
        item = indexes[category].get(name)
        if item is None:
            _fail("missing_reference", f"{owner}:{category}/{name}", "not registered")
        declared_by, value = item
        if declared_by != owner and declared_by not in owners[owner].requires:
            _fail("undeclared_dependency", f"{owner}:{category}/{name}", f"requires capability {declared_by}")
        return value

    def schema(owner, name):
        return get(owner, "schemas", name).document.unpack()

    def handler(owner, resource, kind):
        spec = get(owner, "handlers", resource.handler_id)
        schema(owner, resource.input_schema)
        schema(owner, resource.output_schema)
        if (spec.kind, spec.input_schema, spec.output_schema) != (kind, resource.input_schema, resource.output_schema):
            _fail("handler_signature", resource.handler_id, "kind or schema mismatch")

    for owner in resources:
        cid = owner.capability_id
        for h in owner.handlers:
            schema(cid, h.input_schema)
            schema(cid, h.output_schema)
        for value in owner.data_types:
            schema(cid, value.schema_ref)
        for tool in owner.tools:
            handler(cid, tool, "tool")
            retry = get(cid, "retries", tool.retry_policy_id)
            permissions = [get(cid, "permissions", p) for p in tool.permission_ids]
            mutates = any(p.effect == "mutate" for p in permissions)
            if mutates != (tool.effect == "mutate"):
                _fail("permission_effect", tool.tool_id, "tool effect disagrees with its permissions")
            if retry.max_attempts > 1 and not tool.idempotent:
                _fail("unsafe_retry", tool.tool_id, "non-idempotent tool cannot automatically retry")
            if not set(tool.model_engines) <= set(owner.engines):
                _fail("model_visibility", tool.tool_id, "surface includes an engine outside its capability")
            for child in tool.internal_tools:
                dependency = get(cid, "tools", child)
                if not set(dependency.permission_ids) <= set(tool.permission_ids):
                    _fail("permission_escalation", tool.tool_id, "internal tool permissions exceed parent")
                if dependency.effect == "mutate" and tool.effect != "mutate":
                    _fail("hidden_mutation", tool.tool_id, "read-only tool wraps a mutation")
        for collector in owner.collectors:
            tool = get(cid, "tools", collector.tool_id)
            if tool.model_visible or tool.effect != "read":
                _fail("collector_visibility", collector.collector_id, "collector tools must be hidden and read-only")
            for path_id in collector.data_paths:
                get(cid, "data_paths", path_id)
        for path in owner.data_paths:
            get(cid, "data_types", path.type_id)
            get(cid, "freshness", path.freshness_policy_id)
            if not any(path.path_id in c.data_paths for _, c in indexes["collectors"].values()):
                _fail("missing_provider", path.path_id, "no registered collector provides this path")
        for function in owner.functions:
            handler(cid, function, "function")
        for collection in owner.rag_collections:
            handler(cid, collection, "retrieval")
            get(cid, "freshness", collection.freshness_policy_id)
            get(cid, "retries", collection.retry_policy_id)
            if any(get(cid, "permissions", p).effect != "read" for p in collection.permission_ids):
                _fail("rag_permission", collection.collection_id, "retrieval must be read-only")

    _acyclic({name: value.internal_tools for name, (_, value) in indexes["tools"].items()}, "tools")

    def step_schemas(owner, step):
        if step.kind == "collector":
            collector = get(owner, "collectors", step.binding_id)
            tool_owner = indexes["collectors"][step.binding_id][0]
            value = get(tool_owner, "tools", collector.tool_id)
        elif step.kind in {"function", "reducer", "renderer"}:
            value = get(owner, "functions", step.binding_id)
            if value.kind != step.kind:
                _fail("function_kind", step.binding_id, "action operation has the wrong function kind")
        else:
            value = get(owner, "tools" if step.kind == "tool" else "actions", step.binding_id)
        return value.input_schema, value.output_schema

    for cid, action in indexes["actions"].values():
        if "action" not in owners[cid].engines:
            _fail("action_engine", action.action_id, "owning capability does not support action execution")
        input_schema = schema(cid, action.input_schema)
        schema(cid, action.output_schema)
        for path in action.data_paths:
            get(cid, "data_paths", path)
        outputs = {}
        for step in action.steps:
            input_ref, output_ref = step_schemas(cid, step)
            target_schema = schema(cid, input_ref)
            supplied = {a.argument for a in step.arguments}
            properties = target_schema.get("properties", {})
            if not set(target_schema.get("required", ())) <= supplied or not supplied <= properties.keys():
                _fail("action_arguments", f"{action.action_id}/{step.step_id}", "missing required or unknown arguments")
            for arg in step.arguments:
                if arg.source == "slot" and arg.slot not in input_schema.get("properties", {}):
                    _fail("missing_slot", action.action_id, str(arg.slot))
                if arg.source == "step" and arg.step_id not in outputs:
                    _fail("missing_step", action.action_id, str(arg.step_id))
                if arg.source == "slot" and not _has_path(input_schema, (arg.slot,) + arg.path):
                    _fail("argument_path", action.action_id, str(arg.path))
                if arg.source == "step" and not _has_path(schema(cid, outputs[arg.step_id]), arg.path):
                    _fail("argument_path", action.action_id, str(arg.path))
            if all(arg.source == "literal" for arg in step.arguments):
                from_values = {a.argument: strict_literal(a.literal_json) for a in step.arguments}
                try:
                    bindings[input_ref].validate(JsonObject.from_value(input_ref, from_values))
                except ValueError as exc:
                    _fail("action_literal", f"{action.action_id}/{step.step_id}", str(exc))
            outputs[step.step_id] = output_ref
        if outputs[action.result_step] != action.output_schema:
            _fail("action_output", action.action_id, "result schema differs from declared output")

    _acyclic({name: tuple(s.binding_id for s in a.steps if s.kind == "action")
              for name, (_, a) in indexes["actions"].items()}, "actions")
    _validate_datasets(resources, policy, indexes, get, schema)
    referenced_handlers = {v.handler_id for r in resources for category in (r.tools, r.functions, r.rag_collections) for v in category}
    orphan = indexes["handlers"].keys() - referenced_handlers
    if orphan:
        _fail("orphan_handler", "handlers", ", ".join(sorted(orphan)))
    return RuntimeCatalogManifest(policy=policy, resources=resources, summary=planning_snapshot(resources, policy))


def _has_path(document, path):
    """Check addressability in generated schemas, not runtime value availability."""
    def walk(node, remaining, seen):
        if not isinstance(node, dict):
            return node is True and not remaining
        reference = node.get("$ref")
        if reference is not None:
            if not reference.startswith("#/") or reference in seen:
                return False
            target = document
            for part in reference[2:].split("/"):
                target = target.get(part.replace("~1", "/").replace("~0", "~"), {})
            return walk(target, remaining, seen | {reference})
        if not remaining:
            return True
        for union in ("anyOf", "oneOf"):
            if union in node:
                return any(walk(branch, remaining, seen) for branch in node[union])
        key, *tail = remaining
        if isinstance(key, str) and key in node.get("properties", {}):
            return walk(node["properties"][key], tail, set())
        if isinstance(key, int) and node.get("type") == "array":
            prefix = node.get("prefixItems", ())
            child = prefix[key] if key < len(prefix) else node.get("items", False)
            if "maxItems" in node and key >= node["maxItems"]:
                return False
            return walk(child, tail, set())
        return False
    return walk(document, path, set())


def strict_literal(text):
    # ActionArgument already validates the scalar/container JSON. Reuse the
    # canonical JSON object adapter to avoid a second permissive parser.
    return JsonObject(schema_ref="literal/v1", encoded='{"value":' + text + '}').unpack()["value"]


def _validate_datasets(resources, policy, indexes, get, schema):
    groups, action_languages, phrases = {}, {}, {}
    for owner in resources:
        for data in owner.datasets:
            cid = owner.capability_id
            if data.language not in policy.required_languages:
                _fail("unsupported_language", data.dataset_id, data.language)
            for path in data.data_paths:
                get(cid, "data_paths", path)
            slots = set()
            required = set()
            if data.kind == "action":
                action = get(cid, "actions", data.action_id)
                if not action.nlp_enabled:
                    _fail("nlp_disabled_action", data.dataset_id, action.action_id)
                definition = schema(cid, action.input_schema)
                slots = set(definition.get("properties", {}))
                required = set(definition.get("required", ()))
                key = (data.action_id, data.language)
                if key in action_languages:
                    _fail("duplicate_action_dataset", data.dataset_id, str(key))
                action_languages[key] = data.dataset_id
            elif data.slot_schema is not None:
                definition = schema(cid, data.slot_schema)
                slots = set(definition.get("properties", {}))
                required = set(definition.get("required", ()))
            group = groups.setdefault(data.group_id, {})
            if data.language in group:
                _fail("duplicate_dataset_language", data.group_id, data.language)
            group[data.language] = data
            for phrase in data.phrases:
                try:
                    tokens = tuple(Formatter().parse(phrase))
                except ValueError:
                    _fail("invalid_placeholder", data.dataset_id, phrase)
                fields = set()
                for _, field, fmt, conversion in tokens:
                    if field is not None:
                        if not field.isidentifier() or fmt or conversion:
                            _fail("invalid_placeholder", data.dataset_id, phrase)
                        fields.add(field)
                if not fields <= slots or not required <= fields:
                    _fail("dataset_slots", data.dataset_id, "unknown or missing required placeholders")
                if data.kind == "action":
                    key = (data.language, phrase)
                    if key in phrases and phrases[key] != data.action_id:
                        _fail("ambiguous_phrase", data.dataset_id, "identical phrase targets different actions")
                    phrases[key] = data.action_id
    for group_id, group in groups.items():
        if set(group) != set(policy.required_languages):
            _fail("missing_language", group_id, ", ".join(sorted(set(policy.required_languages) - group.keys())))
        signatures = {(v.kind, v.action_id, v.slot_schema, tuple(sorted(v.data_paths))) for v in group.values()}
        if len(signatures) != 1:
            _fail("dataset_outputs", group_id, "translations disagree on action/evidence outputs")
    for action_id, (_, action) in indexes["actions"].items():
        if action.nlp_enabled:
            missing = [lang for lang in policy.required_languages if (action_id, lang) not in action_languages]
            if missing:
                _fail("missing_language", action_id, ", ".join(missing))

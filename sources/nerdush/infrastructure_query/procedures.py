"""Executable CALL signatures shared by validation and model discovery."""

ROW = "row"

# The public YIELD binding is a retained row for every procedure. Discovery
# rows contain a catalog field; catalog is not a separate YIELD binding.
PROCEDURES = {
    "topology.resolveIdentity": {"arguments": ["selector", "options?"], "min_arguments": 1, "max_arguments": 2,
        "options": ["kind", "namespace", "scope"],
        "row_arguments": True,
        "row_fields": {"status": "str", "generation": "str", "error": "str", "candidates": "list[unknown]",
            "reference": "str", "entity_kind": "str", "identity": "unknown", "record_path": "str",
            "record_key": "unknown", "stability": "str", "canonical_name": "str"},
        "description": "Resolve an exact infra.entityRef(node) or typed kind/namespace/scope locators in the pinned graph. Omitted namespace uses the canonical Host reference postings for kind Host and name for other kinds; explicit namespaces and scopes remain exact. Accepts row expressions; use WITH infra.entityRef(node) AS ref CALL topology.resolveIdentity(ref) YIELD row. Fields other than status depend on the outcome. Does not acquire sources or grant a connection target."},
    "topology.schema": {"arguments": ["type_or_types?"], "min_arguments": 0, "max_arguments": 1, "catalog": True,
        "description": "Every declared field, virtual key and relationship for the requested types."},
    "topology.catalog": {"arguments": [], "min_arguments": 0, "max_arguments": 0, "catalog": True,
        "description": "Complete graph and installed source catalogue."},
    "infrastructure.schema": {"arguments": ["collection"], "min_arguments": 1, "max_arguments": 1, "catalog": True,
        "description": "Source-specific fields for a collection."},
    "infrastructure.collection": {"arguments": ["collection", "options?"], "min_arguments": 1, "max_arguments": 2,
        "options": ["freshness", "host", "hosts", "time_range", "columns", "selector", "table"],
        "description": "Complete source selection with declared collection options."},
    "infrastructure.ipRegistration": {"arguments": ["public_ip"], "min_arguments": 1, "max_arguments": 1,
        "description": "RDAP registration of one public IP, queried from the authoritative registry."},
    "infrastructure.networkProbe": {"arguments": ["target", "operation", "options?"], "min_arguments": 2, "max_arguments": 3,
        "options": ["port", "count"],
        "description": "From monitoring, check one explicitly configured public endpoint using ping, mtr, tracepath, "
                       "http (HTTPS), or nmap (only its configured TCP ports)."},
    "infrastructure.problems": {"arguments": ["options?"], "min_arguments": 0, "max_arguments": 1,
        "options": ["severity", "actionable", "host"],
        "description": "Current monitoring problems."},
    "infrastructure.metricSchema": {"arguments": [], "min_arguments": 0, "max_arguments": 0, "catalog": True,
        "description": "Numeric metrics, source bindings and time windows."},
    "infrastructure.capabilities": {"arguments": [], "min_arguments": 0, "max_arguments": 0, "catalog": True,
        "description": "Types, functions, installed collections and acquisition options."},
    "infrastructure.guide": {"arguments": ["topic?"], "min_arguments": 0, "max_arguments": 1, "catalog": True,
        "description": "Configured query recipes; no source I/O."},
    "infrastructure.functions": {"arguments": [], "min_arguments": 0, "max_arguments": 0, "catalog": True,
        "description": "Every executable function and aggregate."},
    "infrastructure.metrics": {"arguments": ["metric_ids", "options?"], "min_arguments": 1, "max_arguments": 2,
        "options": ["hosts", "freshness", "result_refs"],
        "description": "Numeric metrics per requested host/component."},
    "topology.result": {"arguments": ["result_ref", "options?"], "min_arguments": 1, "max_arguments": 2,
        "options": ["record_view", "details", "metadata"],
        "description": "Complete retained selection in this scope; no acquisition. Options: record_view, details, or metadata for row.metadata projections."},
}


def outputs(kind="unknown"):
    """Bind exactly the same YIELD name during planning and materialization."""
    return {ROW: kind}


def document():
    """Publish the actual YIELD shape rather than an assumed generic value."""
    return {name: {**spec, "yields": outputs("record"),
                   **({"row_fields": {"catalog": "record"}} if spec.get("catalog") else {})}
            for name, spec in PROCEDURES.items()}


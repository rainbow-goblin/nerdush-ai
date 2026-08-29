# Stage 4 — Shadow semantic routing

**Release:** `0.7.51`  
**Status:** enabled in shadow mode only

## Scope

This release adds a `shadow_route` node between `load_context` and the legacy
`prefetch` node. It computes a typed `RouteDecision` but does not select a
graph branch, force tools, change evidence requirements, or alter delegation.
`plan_response` remains the only owner of the active legacy execution path.

## Canonical Path Map

[`routing/path-map.v1.yml`](../routing/path-map.v1.yml) is the versioned source
of truth. The Redis HNSW index is a disposable projection, keyed by Path Map
version and embedding identity. On demand it is created, updated when a record
hash changes, and removes obsolete records.

The initial map contains four paths:

- `conversation`
- `tools`
- `infra_evidence`
- `explicit_escalation`

Explicit `E2`, `E3`, and `E4` requests are deterministic hard overrides. They
remain observable even if the optional Redis/vector path is unavailable.

## Privacy and failure policy

The embedding query contains only the current request and a bounded tail of
canonical Human/AI conversation messages. It never includes dynamic prompts,
ToolMessages, evidence payloads, L2/L3 retrieval, or secrets.

`ORCHESTRATION_BASELINE.routing` and `SHADOW_ROUTE` contain only the typed
decision: identifiers, scores, profiles, policy, status, and reason. They do
not include the query text or evidence contents. Router errors become the
controlled `unavailable` status and never fail a user request.

## Acceptance checks

For each request, `ORCHESTRATION_BASELINE` contains one `routing` object and
node timings contain `node.shadow_route`. Confirm that normal dialogue,
read-only infrastructure requests, and explicit E2/E3/E4 requests still use
the existing response path. Compare the shadow decision distribution before
activating routing in a later release.

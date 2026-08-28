# LangGraph orchestration — Stage 2 State/Evidence Contract

**Release:** `0.7.48`

**Base release:** `0.7.47`

**Baseline schema:** `3`

**Orchestration profile:** `state_evidence_contract_v1`

## Purpose

Stage 2 separates durable conversation state from request-local orchestration
state and live evidence. It fixes stale dynamic context and raw tool payloads
being retained by LangGraph checkpoints. Routing, model order, prompts, tool
availability, delegation policy, persistence API, and retry behavior are not
changed.

## State contract

| Category | Examples | Checkpointed |
|---|---|---|
| Canonical transcript | Human turns, final assistant answers, safe evidence references | Yes |
| Conversation context | Durable conversation control fields | Yes |
| Request envelope | Request/thread IDs, user text, receive timestamp | No |
| Graph control | Plan, prepared messages, delegation flags, final answer | No |
| Dynamic context | Prefetch, retrieval, catalog, request-local prompt tail | No |
| Live evidence | Raw payloads, full tool arguments, request cache | No |
| Evidence manifest | Provenance, freshness, status, hash, visibility | No; a safe reference is attached to the final answer |

Request-local LangGraph fields use `UntrackedValue`, whose channel value is
available to downstream nodes during the request but is never serialized by the
checkpointer.

## Canonical transcript

The durable L1 transcript contains only:

1. user messages;
2. final assistant messages;
3. bounded evidence-reference metadata on the corresponding assistant answer.

Dynamic `SystemMessage` tails, AI tool-call messages, raw `ToolMessage` payloads,
credentials, and full tool arguments are excluded. When an older checkpoint is
loaded, these legacy message types are removed while the Human/AI dialogue is
preserved.

## Evidence record

Each request-local evidence record contains:

- request-local `evidence_id` and globally correlatable `evidence_ref`;
- source and tool;
- allowlisted operational argument projection and resolved target;
- collection and freshness timestamps;
- `ok` or `error` status;
- SHA-256 payload hash, not the payload;
- call origin and model visibility.

Raw payloads remain in the request-scoped tool runtime only. The scope ends when
the request completes; configured live freshness is an upper bound while the
request is active.

## Observability

`ORCHESTRATION_BASELINE` schema `3` adds bounded evidence provenance,
freshness, status, origin, visibility, and payload hashes. It deliberately omits
targets, normalized arguments, payloads, prompts, user text, credentials, and
provider error messages.

## Compatibility and cache invariants

- The linear six-node graph is unchanged.
- Model candidates and fallback order are unchanged.
- Tool execution and request-local reuse are unchanged.
- Explicit E2/E3/E4 behavior is unchanged.
- Session persistence still writes the same user/final-answer turn.
- Static prompt and frozen catalog placement are unchanged.
- Removing historical dynamic/tool payload messages makes the durable transcript
  append-oriented and prevents stale suffixes from destabilizing later prefixes.

The only behavioral correction is that stale dynamic context and raw live
evidence are no longer available to later requests through the checkpoint.

## Acceptance criteria

1. A real LangGraph checkpoint contains only `messages` and `context`.
2. Its messages are canonical Human/final-AI turns only.
3. Raw payloads, full arguments, user text, and graph-control fields are absent.
4. Evidence references contain provenance, freshness, status, hash, origin, and visibility.
5. A second turn cannot reuse the previous request's tool runtime or dynamic tail.
6. Legacy contaminated checkpoints are sanitized on their next load.
7. Stage 0 golden scenarios and Stage 1 node sequence remain green.

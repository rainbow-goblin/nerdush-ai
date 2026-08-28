# LangGraph orchestration — Stage 1 decomposition

**Release:** `0.7.47`

**Base release:** `0.7.46`

**Baseline schema:** `2`

**Orchestration profile:** `decomposed_linear_v1`

## Purpose

Stage 1 splits the monolithic response preparation path into linear, observable
LangGraph nodes. It deliberately does not introduce conditional routing or alter
model, tool, evidence, delegation, prompt, persistence, or retry policy.

The graph is now:

```text
START
  -> load_context
  -> prefetch
  -> plan_response
  -> prepare_prompt
  -> respond
  -> persist
  -> END
```

## Node boundaries

| Node | Existing responsibility made explicit | Side effects introduced |
|---|---|---|
| `plan_response` | Resolve configured candidate order, explicit delegation policy, output limit, and base model options | None |
| `prepare_prompt` | Build request-local dynamic context and run the existing segment/context-budget preparation | None |
| `respond` | Preserve the existing model/tool loop, provider fallback, delegation enforcement, final canonical answer, and prefix logging | None beyond the pre-existing behavior |

`load_context`, `prefetch`, and `persist` retain their previous implementations.
The model fallback loop remains inside `respond`; moving fallback to an isolated
model-call pipeline belongs to a later stage.

## Observability contract

Every outer graph node records:

- node name;
- `success` or `failed` outcome;
- exception class for a failed node;
- aggregate node duration under `timings_ms["node.<name>"]`.

The bounded node sequence is included in the existing
`ORCHESTRATION_BASELINE` event. It contains no user text, prompt content, tool
arguments, evidence payload, credentials, or provider error message.

## Compatibility invariants

- The same configured model candidates are attempted in the same order.
- The same prompt and context-budget inputs reach the model call.
- The same tool-agent loop and tools remain available.
- Explicit E2/E3/E4 and mandatory live-evidence behavior are unchanged.
- Fallback and hidden-reasoning rejection remain candidate-local.
- The canonical answer and persistence path are unchanged.
- No semantic or conditional route is active.

Request-local planning fields are cleared by `persist`. Stage 2 will replace the
transitional dictionary fields with the full State/Evidence Contract and verify
checkpoint freshness semantics.

## Acceptance criteria

1. The graph contains the documented linear node sequence and no conditional edge.
2. All Stage 0 golden scenarios remain green.
3. Every successful request reports all six node outcomes and timings.
4. A failed node reports its exact phase without exposing exception content.
5. Model/tool call counts, final answers, evidence behavior, and persistence remain route-equivalent to Stage 0.

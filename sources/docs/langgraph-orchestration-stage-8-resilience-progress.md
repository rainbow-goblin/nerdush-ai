# LangGraph orchestration — Stage 8 resilience and progress streaming

## Baseline and numbering

Stage 8 starts from `0.7.58` / commit
`2f4deb745ee47722ec852dab1f75d499db90c63b`, after the durable
persistence/outbox work shipped as Stage 7.

The original target-state document called resilience/progress “Stage 7” and
combined validation with persistence in Stage 6. Delivery split those concerns:
validation remained Stage 6, persistence/outbox became Stage 7, and the original
resilience/progress scope therefore becomes Stage 8. Future HITL moves to Stage 9
and remains deferred until immediately before the first state-changing tool.

## Invariants

- Evidence profiles, Path Map records, model profiles, prompts, tools, and routing
  semantics do not change in this stage without a separate decision.
- Credentials and raw sensitive payloads never enter progress events or telemetry.
- Redis data is neither deleted nor rewritten as part of rollout or rollback.
- Token output and internal reasoning are not streamed.
- Retry is allowed only for explicitly classified transient failures and only
  after the affected operation's idempotency has been verified.
- A provider fallback must not repeat completed evidence or tool work.
- Persistence cancellation semantics must be proven before a request deadline can
  interrupt the persistence boundary.

## Increment plan

### Stage 8.1 — structured progress foundation

Implement a bounded `nerdush.progress.v1` event contract and emit it through the
LangGraph `custom` stream alongside `updates`. The Telegram adapter consumes only
the structured phase, coalesces events, rate-limits edits, and updates the same
private draft or user-scoped group ephemeral message.

Supported phases:

```text
queued
loading_context
routing
resolving_target
collecting_evidence
delegating
generating_response
validating
persisting
completed
```

The event envelope contains only schema, request ID, phase, status, timestamp,
bounded node name, and bounded operational detail. Telegram renders only
allow-listed `started` phases; exception names remain telemetry-only.

Acceptance criteria:

- callers without a progress callback retain the existing `ainvoke` path;
- progress-enabled callers drain `updates/custom` and return the same canonical
  final answer after the graph, including persistence, completes;
- no token or reasoning chunks reach Telegram;
- repeated phases are coalesced and visual edits respect a configurable minimum
  interval;
- activity/progress failure never fails the underlying request;
- private and group progress reuse one ephemeral visual object;
- CI covers event validation, LangGraph v1/v2 stream shapes, final-answer recovery,
  coalescing, private drafts, and group ephemeral edits.

Rollback is a Python-only revert and restart. Existing configuration remains
valid because new settings have defaults.

### Stage 8.2 — deadline hierarchy

Add a monotonic request budget and explicit node/provider/tool limits. Child
timeouts are capped by the remaining request budget. Lock/semaphore wait is
measured separately. Persistence receives a specifically reviewed boundary so a
timeout cannot create an ambiguous canonical-turn result.

Required failure outcomes include `request_deadline_exceeded` and a safe,
non-provider-specific user response. No timeout value is selected without
production latency measurements.

### Stage 8.3 — allow-listed transient retries

Create typed failure classification and bounded backoff for verified idempotent
operations only:

- transient Redis connection failure for read or idempotent persistence;
- Check_MK transport timeout;
- SSH/NETCONF connection-setup failure;
- provider rate limit or transient availability failure within the deadline.

Do not automatically retry validation/authorization/context-budget errors, full
agent nodes, whole delegations, programming defects, or non-idempotent actions.
Tests must prove completed tool/evidence calls are not duplicated.

### Stage 8.4 — measured concurrency refinement

Use recorded request, lock, semaphore, provider, Check_MK, SSH/NETCONF, and
delegation timings to decide whether separate resource budgets are justified.
Retain the per-thread lock and avoid double throttling existing tool-level
semaphores. Clean up unused thread locks only after lifecycle tests.

## Stage 8 exit criteria

- Long requests have bounded execution with explicit failure outcomes.
- Users see rate-limited phase progress before the final answer.
- Retry attempts and reasons are observable and cannot duplicate side effects.
- One request ID correlates progress, graph nodes, models, tools, evidence,
  validation, persistence, and final delivery.
- Total latency and first user-visible progress latency are measurable.
- Full regression, exact CI suite, production smoke tests, and rollback procedure
  pass without changing evidence profiles.

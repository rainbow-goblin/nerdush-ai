# LangGraph orchestration — Stage 8 resilience and progress streaming

## Baseline and numbering

Stage 8 starts from `0.7.58` / commit
`2f4deb745ee47722ec852dab1f75d499db90c63b`, after the durable
persistence/outbox work shipped as Stage 7.

The original target-state document called resilience/progress “Stage 7” and
combined validation with persistence in Stage 6. Delivery split those concerns:
validation remained Stage 6, persistence/outbox became Stage 7, and the original
resilience scope therefore becomes Stage 8, with the initial structured progress
foundation delivered in the same control point. Stage 9 completes streaming over
real inner tool/delegation phases. Future HITL moves to Stage 10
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

## Integrated delivery scope

Stages 8.1–8.4 are delivered as one `0.7.59` change set and one release gate.
The numbered sections remain design boundaries and test groupings; they are not
separate releases.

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
non-provider-specific user response. Conservative upper bounds are configuration
defaults; production measurements may tune them without changing code.

The request deadline includes thread-lock and global request-slot waits. Each
non-persistence node receives the smaller of its configured timeout and remaining
request budget. Once canonical persistence begins, it is not cancelled or retried:
an unknown Redis transaction result cannot be safely replayed because canonical
turn append is not idempotent. Slow persistence emits an overrun event instead.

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

The implementation retries only typed provider transport/availability failures,
safe read-only orchestration nodes, and explicitly named read-only evidence tools.
`consult_model`, validation, repair, full agent execution and canonical persistence
are excluded. A visible cache/evidence completion suppresses another tool attempt.

### Stage 8.4 — measured concurrency refinement

Use recorded request, lock, semaphore, provider, Check_MK, SSH/NETCONF, and
delegation timings to decide whether separate resource budgets are justified.
Retain the per-thread lock and avoid double throttling existing tool-level
semaphores. Clean up unused thread locks only after lifecycle tests.

No speculative resource-specific semaphore is introduced. The existing per-thread
and global request limits remain in force, wait times stay separate from execution
times, and idle per-thread locks are reclaimed after their last holder/waiter.

## Release checkpoint

The release gate requires:

- compilation and the exact targeted lint matrix;
- the complete repository test suite, not the earlier selected CI subset;
- tests for provider retry, strict failure classification, deadline propagation,
  persistence non-cancellation, completion-aware tool retry suppression and lock
  reclamation;
- green GitHub CI on the final branch head;
- one merge/release only after the integrated gate passes.

Production rollout remains a separate operational verification because GitHub CI
cannot measure real Check_MK, SSH/NETCONF, provider or Redis latency. That smoke
test may tune configuration values but does not constitute another development
substage.

## Stage 8 exit criteria

- Long requests have bounded execution with explicit failure outcomes.
- Users see rate-limited phase progress before the final answer.
- Retry attempts and reasons are observable and cannot duplicate side effects.
- One request ID correlates progress, graph nodes, models, tools, evidence,
  validation, persistence, and final delivery.
- Total latency and first user-visible progress latency are measurable.
- Full regression, exact CI suite, production smoke tests, and rollback procedure
  pass without changing evidence profiles.

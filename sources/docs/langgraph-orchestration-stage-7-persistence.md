# LangGraph orchestration Stage 7: persistence and background L2/L3

Release: `0.7.58`

## Scope

Stage 7 changes persistence mechanics without changing routing, evidence profiles,
delegation, model selection, prompts, or the final-answer contract introduced in
Stage 6.

The critical path is now:

1. validate the final answer;
2. atomically append the canonical Human/AI turn;
3. persist runtime conversation context and LLM counters;
4. register bounded derived-memory jobs in a Redis Stream outbox;
5. return the answer.

The outbox worker performs conservative L2 profile refresh, tool-experience
completion, and conversation-segment summary/embedding outside the response path.
The Stage 7 L2 updater records bounded navigation/session references and
content-free execution provenance. Its durable fact/constraint/decision lists
remain empty until a dedicated provenance-aware synthesis profile is activated;
live telemetry is never promoted to a long-term fact by guesswork.

## Durable boundaries

- L1 transcript remains an ordered Redis list and is append-only.
- A canonical LangGraph checkpoint appends only the new Human/AI pair.
- `REMOVE_ALL_MESSAGES` is used only to repair legacy checkpoint content or to
  intentionally start a new cache chain at segment rollover.
- Segment rollover atomically freezes an exact transcript sequence range and
  enqueues its archive job before the prompt moves to the overlap window.
- Outbox payloads contain references and bounded tool names/arguments. They do
  not contain raw evidence, provider messages, prompts, credentials, or the
  canonical user/assistant transcript.

## Recovery and idempotency

- Redis consumer groups keep unacknowledged jobs across process restarts.
- Pending jobs are reclaimed after `reclaim_idle_seconds`.
- A deterministic `job_id` and completion marker prevent repeated derived
  writes after a worker crash.
- Segment passports retain their existing immutable content-hash check.
- After `max_attempts`, a failed job moves to the dead-letter stream instead of
  blocking the response or being retried forever.

Keys:

- `nerdush:persistence:outbox`
- `nerdush:persistence:outbox:dead`
- `nerdush:persistence:outbox:attempts`
- `nerdush:persistence:outbox:done:*`

## Operational checks

The worker logs `Persistence outbox completed stats=...` only when it claims
jobs. A healthy deployment should show completed jobs and no growing dead-letter
stream. Existing Redis indexes and conversation records are not rebuilt or
deleted by this release.

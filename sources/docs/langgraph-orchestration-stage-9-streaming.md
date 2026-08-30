# Nerdush AI — Stage 9 streaming

**Version:** 0.7.60  
**Scope:** structured user-visible progress for real graph and inner tool execution

Stage 9 completes the structured progress surface introduced with the Stage 8
resilience foundation. The progress stream is operational metadata, not model
token output and not a reasoning trace.

## Contract

`nerdush.progress.v2` adds bounded `current` and `total` counters. Events remain
content-free: request text, tool arguments, targets, evidence payloads, prompts,
model reasoning and credentials are never included.

The Telegram adapter can render:

```text
⏳ Queued
🧭 Selecting route
🔎 Collecting evidence · source 2
🧠 Consulting specialist model · E3
✍️ Preparing response
✅ Validating response
💾 Saving conversation
```

Tool execution publishes progress at the actual `TOOL_START`/`TOOL_END`
boundaries. `consult_model` publishes the allow-listed delegation level only.
When the last active inner tool finishes, the surface returns to response
generation. Parallel tool calls share request-local counters.

## Telegram delivery

- Private chats update one native draft.
- Groups update one requester-scoped ephemeral message.
- Updates are coalesced and rate-limited.
- Fast phases may be skipped rather than producing edit spam.
- The canonical final answer remains one ordinary Telegram reply.
- Token streaming and hidden reasoning are not exposed.

## Safety invariants

- Progress failures never fail the user request.
- No state-changing behavior is added.
- Evidence profiles, routing policy and persistence semantics are unchanged.
- Credentials and raw evidence are absent from progress events and logs.
- Stage 10 HITL is delivered separately in version 0.7.61. No existing
  read-only tool is reclassified as state-changing.

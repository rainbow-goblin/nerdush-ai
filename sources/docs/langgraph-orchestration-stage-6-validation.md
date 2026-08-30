# Stage 6: final-result validation

`validate_result` is a deterministic outer-graph node between final generation
and persistence.  It validates only request-local final output and never
invokes a tool, refreshes evidence, or restarts the tool-agent loop.

Current checks cover:

- non-empty final text and no exposed hidden reasoning;
- a dominant Hebrew response to a clearly Russian request, which addresses the
  observed production language regression without guessing between Latin-script
  languages;
- closed tool-call envelopes;
- complete, model-visible, fresh mandatory Check_MK evidence for active
  infrastructure and explicit escalation routes;
- a successful delegated envelope whose level matches the requested E2/E3/E4
  hard override.

Route-specific evidence and delegation checks apply only when the router marks
the decision as `selected`. For `no_match`, the closest candidate remains
diagnostic telemetry and the legacy fallback answer is not subject to that
candidate's evidence contract.

A hard validation failure enters the existing controlled `fail_closed` node
and persists only its safe operational explanation. Malformed evidence
freshness is treated as stale rather than raising from validation.

Hidden reasoning and language mismatch are repairable.  `repair_final` has one
attempt, receives only the user request and draft text, and uses plain-chat
mode without tools or evidence.  The repaired text returns to `validate_result`.
An unsuccessful repair fails closed; it cannot repeat agent execution.

The request baseline schema is version 6 and includes the validation outcome,
error class, repairability, and repair-attempt count. This release does not
change transcript persistence or introduce the L2/L3 outbox; those remain a
separate Stage 6 change after this validation boundary is accepted.

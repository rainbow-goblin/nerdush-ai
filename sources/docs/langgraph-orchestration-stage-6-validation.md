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

## Execution-provenance hotfix

The durable conversation context keeps one bounded, payload-free execution
manifest for the previous substantive request. It contains only aggregate tool
names and counts, evidence IDs, source/status/freshness indicators, the selected
route, delegation level/profile, and validation outcome. It never contains the
request ID, user text, tool arguments, targets, raw evidence, prompts,
credentials, provider errors, payload hashes, or timestamps.

Multilingual questions about which tools or evidence were used take the
deterministic `report_provenance` route. The answer is rendered from that
manifest without calling a model or tool and explicitly distinguishes the
current meta-question from the previous substantive request. A provenance
question does not replace the saved manifest, so a repeated question reports
the same execution. If no manifest exists, the system reports the provenance as
unknown rather than inferring that zero tools were called.

# LangGraph orchestration — Stage 0 baseline

**Baseline schema:** `1`  
**Source release:** `0.7.44`  
**Source commit:** `c0a838b5f6edf97ebe10ee25a14e7504712435d2`  
**Instrumentation release:** `0.7.45`  
**Orchestration profile:** `legacy_linear_v1`

## Purpose

This baseline makes the current orchestration measurable before its
behavior-preserving decomposition. It does not change routing, model selection,
tool policy, evidence policy, prompts, context budgets, persistence behavior, or
configuration values.

The outer graph remains:

```text
START -> load_context -> prefetch -> respond -> persist -> END
```

## Reproducible starting result

The complete test suite on the source commit produced:

```text
227 passed, 6 failed, 3 warnings
```

The six failures predated Stage 0. Their assertions were synchronized with the
already-active runtime and configuration so the migration starts from a green
test baseline; no production behavior or configuration value was changed:

- one config/session-passport expectation mismatch;
- one consultation profile ordering/content mismatch;
- three network-discovery TTL expectation mismatches;
- one stale pfSense SSH mock target.

The pre-alignment result remains recorded here so future orchestration work
cannot claim an artificially clean starting point. After aligning those stale
tests and adding the Stage 0 golden suite, the complete suite contains 240
passing tests.

## Golden scenario matrix

| Scenario | Compatibility invariant | Test |
|---|---|---|
| Ordinary conversation | One canonical answer is persisted | `test_normal_conversation_emits_comparable_baseline` |
| Provider fallback | Later candidate can complete the request; attempts are observable | `test_provider_fallback_is_visible_without_changing_result` |
| Explicit E2/E3/E4 | Requested level is enforced and the delegated final is canonical | `test_explicit_escalation_levels_preserve_delegated_final` |
| Mandatory live evidence | Four Check_MK baseline tools precede E4 consultation | `test_explicit_live_e4_collects_runtime_baseline_before_consultation` |
| Partial evidence failure | Incomplete baseline blocks consultation | `test_explicit_live_e4_does_not_consult_when_baseline_is_incomplete` |
| Hidden reasoning | Unsafe candidate output is rejected before fallback | `test_hidden_reasoning_output_is_rejected_before_provider_fallback` |
| Input budget overflow | Oversized current input fails before a model call | `test_before_model_guard_checks_each_tool_loop_model_call` |
| Repeated tool call | Same normalized tool key is counted without logging arguments | `test_tool_and_evidence_metrics_are_bounded_and_content_free` |
| Hard failure | Failure class and incomplete persistence are observable | `test_hard_failure_emits_failure_baseline_without_persistence` |

Golden tests protect external invariants. They do not make duplicated tool work,
the linear graph shape, or generic exception fallback permanent contracts.

## `ORCHESTRATION_BASELINE` event

One bounded JSON event is emitted when each request finishes. It contains:

- schema and orchestration profile;
- model candidate attempts, outcomes, error classes, and fallback count;
- tool call counts, cache hits, reference returns, and repeated-call count;
- evidence IDs, visibility, and producing tool names;
- aggregate token and cached-token counters;
- prefix hash and message count;
- per-phase and total timings;
- persistence completion and latency;
- final model/delegation metadata;
- success and terminal failure class.

The event excludes user text, tool arguments, evidence payloads, credentials,
ACL structures, prompts, and provider error messages.

## Comparison rule for later stages

For every golden scenario, capture the event before and after a change and
compare:

1. final compatibility invariant;
2. selected/attempted models and fallback reason class;
3. tool/evidence counts and repeated calls;
4. prompt, cached, completion, and total tokens;
5. prefix hash/message-count behavior;
6. node/request/persistence timings;
7. success, failure class, and persistence outcome.

Stage 1 may change node structure and timing names, but it must keep
route-equivalent external behavior. Any expected metric change must be stated in
that stage's release note and regression tests.

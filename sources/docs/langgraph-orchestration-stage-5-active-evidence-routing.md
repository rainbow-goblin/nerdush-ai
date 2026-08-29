# Stage 5 — Active evidence and delegation routing

**Release:** `0.7.52`  
**Orchestration profile:** `active_evidence_routing_v1`

## Scope

The Stage 4 Path Map now controls the outer graph. `conversation` bypasses
tool-experience prefetch; `tools` keeps the existing tool-agent path;
`infra_evidence` and explicit `E2`/`E3`/`E4` first pass through deterministic
target resolution and the same-target Check_MK evidence baseline.

```text
load_context → route_request
  conversation → plan_response
  tools/legacy → prefetch → plan_response
  infra_evidence → resolve_target → collect_evidence → tool agent
  explicit E2/E3/E4 → resolve_target → collect_evidence → delegate
```

The router remains semantic: regex is used only to obtain a host candidate and
to honour the explicit E-level hard override. A candidate is not trusted until
`get_host_context` confirms the exact Check_MK host.

## Evidence contract

The baseline for a verified host is collected concurrently where possible:

- `get_host_context` (also target verification);
- `get_problem_services`;
- `get_recent_state_changes`;
- `get_downtime_problems`.

Every required entry must be visible, successful and fresh. An unavailable or
failed source remains visible in the evidence manifest as a gap; it cannot be
counted as successful evidence. The existing request-local evidence store keeps
payloads out of checkpoints. Only a bounded, same-target live-evidence suffix
is assembled immediately before the ordinary infra model call.

## Controlled outcomes

An unknown target, unavailable resolver, or incomplete baseline goes through
`fail_closed` and does not call the primary model. Explicit escalation goes to
`delegate` only after the baseline is complete; there is no preliminary primary
turn and no empty consultation. A delegation failure retains the canonical
controlled `insufficient_evidence_for_delegation` outcome.

## Verification

- E2/E3/E4 runs target resolution and all mandatory evidence before consultation;
- a partial evidence failure blocks both consultation and primary inference;
- infra responses receive a bounded verified-evidence suffix;
- selected conversation does not run tool prefetch;
- router unavailable/ambiguous/no-match keeps the legacy path;
- no raw evidence, query text, or payload appears in baseline routing telemetry.

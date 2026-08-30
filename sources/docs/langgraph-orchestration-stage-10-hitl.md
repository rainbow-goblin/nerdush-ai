# Nerdush AI — Stage 10 human-in-the-loop authorization

**Version:** 0.7.61  
**Scope:** fail-closed authorization gateway for future state-changing tools

Stage 10 adds a dedicated durable LangGraph action subgraph. It does not expose
or register a state-changing infrastructure tool. Existing diagnostic, evidence,
discovery and consultation tools retain their current behavior.

## Execution contract

Every future state-changing action must be a code-registered `ActionDefinition`.
The model cannot invent an action name, parameters, permission scope, validator
or executor. Registration declares:

- canonical action name and user-visible title;
- risk level;
- allow-listed scalar parameters;
- code-level validator;
- idempotent executor accepting an idempotency key;
- whether fresh evidence is mandatory.

The gateway rejects unregistered actions and users absent from the independent
`agent.hitl.allowed_user_ids` allow-list. The default allow-list is empty, so a
deployment cannot accidentally enable write access.

## Interrupt and resume

1. Runtime validates action registration, user permission, parameters, target
   policy and evidence freshness.
2. A bounded proposal and append-only audit event are stored in Redis.
3. A dedicated LangGraph subgraph calls `interrupt` before execution.
4. Telegram exposes `/action_status`, `/action_approve` and `/action_reject`.
5. Resume verifies the confirming Telegram user ID and chat against the proposal.
6. Permission, validator and evidence freshness are checked again.
7. Approval is atomically claimed and the executor receives its stable
   idempotency key. Execution is never retried by the gateway.
8. Completion or controlled failure is persisted and appended to the audit log.

Reject, expiry, stale evidence, identity mismatch, chat mismatch, missing action
registration and permission denial all fail closed before the executor boundary.

## Stored data

Proposal records contain bounded operational metadata only. Parameters must be
allow-listed JSON scalars; arbitrary objects and nested secret-bearing payloads
are rejected. Credentials, prompts, raw evidence and model reasoning are not
accepted by the contract. Audit events are append-only status transitions with
actor ID, timestamp and bounded result code.

New Redis keys use isolated namespaces:

```text
nerdush:hitl:proposal:v1:<proposal-id>
nerdush:hitl:audit:v1:<proposal-id>
```

Existing Redis keys are neither modified nor deleted. Retention applies only to
new Stage 10 records.

## Activation boundary

Stage 10 ships the control plane but registers no production executor. Adding a
first write-tool requires a separate reviewed change that supplies its action
definition, object/action permission policy, fresh evidence contract, reversible
operational procedure and idempotent executor. Until then, the gateway remains
available but cannot perform state changes.

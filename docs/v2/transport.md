# Nerdush AI V2 — Telegram transport

Status: Stage 12 component implementation on `v2-rebuild`. The application is
not deployed. Live domain/provider registration is Stage 13; cutover is Stage 14.

## Ownership and construction

`transport/telegram` owns wire normalization, channel authorization, the inbox,
session controls, advisory activity, polling and outbound delivery. It calls the
one `TurnLifecycle` through typed requests. It does not choose tools, interpret
natural language, assemble prompts or implement another graph. `app/telegram.py`
constructs the owners explicitly. The shared storage adapter uses the pinned redis-py dependency.

| Module | Responsibility |
|---|---|
| `contracts/transport.py` | Three new immutable wire roots: policy, normalized message, admission. |
| `contracts/transport_ports.py` | Intake, candidate budget, lifecycle and memory injection interfaces. |
| `transport/telegram/intake.py` | Human-message authorization, exact text, untrusted quotes, command syntax and topic addressing. |
| `transport/telegram/store.py` | Redis inbox, update/message deduplication, session identities, admission barriers, polling cursor and control notices. |
| `transport/telegram/service.py` | Session commands, typed lifecycle dispatch, receipt recovery and guarded approval/rejection. |
| `transport/telegram/wire.py` | Explicit HTTPS Bot API adapter, plain-text splitting, document upload and acknowledgement checks. |
| `transport/telegram/delivery.py` | Receipt-bound part planning and ordered, fenced outbox delivery. |
| `transport/telegram/runner.py` | Explicit polling and worker loop, with a fenced Redis polling lease. |
| `app/telegram.py` | Composition, current grant lookup and measured pre-intake rollover. |
| `memory/{service,store}.py` | Durable send-boundary fencing, ordered claims and confirmed-failure requeue. |

`prepare_telegram(storage=redis_backend, policy=..., memory=..., artifacts=...,
lifecycle=..., catalog_digest=..., authority=..., budgets=..., api=...)` returns
`TelegramServices(transport, delivery, runner)`. Supply exactly one of an injected
API or an explicit token. The token is neither read from the environment nor
persisted, logged or included in contracts. Its bot ID must match the configured
identity. The bundled policy is intentionally unconfigured and denies all users.

Call `runner.poll_once()` and `runner.work_once()` explicitly, or own the lifetime
of `runner.run(stop_event)`. Construction starts no worker, registers no commands
with Telegram and changes no webhook. An expiring Redis lease protects concurrent
pollers; the cursor transaction verifies the lease token so an expired poller cannot
advance it or release its successor's lease. Redis transactions protect admission.
The polling lease expires; durable inbox and outbox records do not.

## Intake and authorization

Only original human `message` updates are supported. Edits, callbacks, channel,
business, guest and ephemeral messages do not enter the lifecycle. Sender-chat
messages and bot senders are rejected. A user must be explicitly allowed. Private
messages are then accepted; groups additionally require an allowed chat or an
explicit `allow_any_group=true` policy. Empty chat lists do not implicitly authorize
all groups. Access is checked again after queueing and before delivery.

Conversation identity includes tenant, bot, chat, forum topic, actor and session.
Different actors in one group do not share L1 or approval authority. A durable
message key contains bot/chat/message ID; update ID is separately checked. Repeated
identical updates reuse the admission. Changed payload under either identity fails
closed. Command suffixes must name this bot. Natural-language text is kept exact.

Reply text and forwarded text are `QuotedContent` with `untrusted_data` trust.
Forwarded instructions cannot become commands. Document/photo metadata is retained
as untrusted attachment context with an explicit `not_extracted` marker. This
checkpoint does **not** download incoming files, extract document text, perform OCR,
or claim to have read a picture. Material without the sender's own question receives
a request for instructions. Media-content processing needs the later registered
provider/input adapters. Language hints normalize to ru/en/he/es/pt; they do not
introduce another NLP router.

Polling saves every accepted message before advancing the durable offset. A lost
cursor write causes deduplicated replay. Unsupported/unauthorized updates create no
conversation work. Invalid/conflicting batches stop without advancing the cursor;
they require investigation rather than silent loss. Polling has no webhook mode.

## Admission, history and recovery

Redis atomically claims a pending message and binds its session before graph work.
Messages in a conversation are admitted in arrival order. Another worker cannot
execute the same request or another ordinary turn in its active conversation.
Different conversations may be processed by separate workers. The supplied loop
itself processes queued work sequentially and applies backpressure.

The application opens canonical memory, loads the current grant and asks the injected
budget port to measure every eligible candidate against the exact snapshot. An empty
budget list is only appropriate for an explicitly model-free application. Above the
memory utilization threshold, it calls the Stage 10 rollover API before creating
`TurnInput`, then remeasures the same candidate set. All budgets bind the actual
snapshot. There is no character/token heuristic, history cap or rollover during a
running turn. Actual provider serializers/counters are a Stage 13 integration gate.
Final composition retains its existing per-candidate preflight.

The complete `TurnRequest` is durable before `lifecycle.run`. Transport stores the
typed result, and a completed state must match a canonical memory receipt. It sends
only the committed answer through the memory outbox. Commands, progress, approval
prompts, failed attempts and transport notices do not enter canonical history.

Before dispatch or redelivery, `committed(scope, request_key)` is checked. A matching
commit resolves a lost graph/commit acknowledgement without rerunning understanding,
tools or models. Running and unknown admissions have no automatic expiry/reclaim.
Cancellation or an uncertain effect leaves an explicit barrier. The application can
call `recover_committed` to resolve a proven commit. Unproven effects need operator
reconciliation; a timeout alone is not proof that nothing happened.

The Stage 6 checkpointer is still ephemeral. A paused approval survives in the inbox
as a status/plan, but it cannot be resumed after its graph checkpoint disappears.
Transport marks that situation unknown and never reconstructs/reexecutes the plan.
Durable graph checkpoint integration and an operator recovery workflow remain part
of live application readiness, not a claim of exactly-once external effects here.

## Commands and approval

| Command | Behavior |
|---|---|
| `/start` | Lists available transport commands. |
| `/chat_new`, `/new` | Closes/archives the current session and selects a new identity. |
| `/chat_end`, `/end` | Closes/archives the session. The next ordinary message opens a new one. |
| `/chat_status`, `/status` | Reports session, pending/unknown work and delivery status. |
| `/chat_list`, `/sessions` | Lists only this actor/chat/topic's sessions. |
| `/action_status` | Shows paused plans and their exact challenges. |
| `/action_approve <challenge>` | Resumes the exact currently authorized paused plan. |
| `/action_reject <challenge>` | Cancels the actor's paused plan without executing it. |

Read-only controls and approval/rejection can pass a waiting-approval barrier; an
unknown barrier permits status/help only. Session-changing commands cannot race an
active or uncertain turn. Controls have a separate durable notice queue. A timed-out
notice is unknown; subsequent parts of that notice are withheld. No failed notice
can abort a canonical turn.

Approval text identifies exact action bindings, arguments, targets and plan digest.
Only a full matching challenge is accepted. Actor, topic/session, original request,
plan, current grant, grant expiry and approval TTL are checked before the graph's own
resume checks. The original grant must still match; it is not silently renewed.
The tools retain their own current authorization/idempotency checks. Consumed or
missing interruptions cannot be replayed. Rejecting one's own paused plan remains
possible after its approval/authority expires, since rejection grants no execution.

Raw `/tool`, `/tool_run`, `/run_tool` commands never invoke tools. Removed legacy
commands are not resurrected. Live domain/system-profile commands are not registered
in this component stage and return an explicit unavailable-command notice. Their
domain wiring/behavioral parity is Stage 13 work, not an alternate transport router.

## Delivery and activity

Official protocol references: [getUpdates](https://core.telegram.org/bots/api#getupdates),
[sendMessage](https://core.telegram.org/bots/api#sendmessage),
[sendDocument](https://core.telegram.org/bots/api#senddocument), and
[ResponseParameters](https://core.telegram.org/bots/api#responseparameters).
The adapter sends JSON or multipart HTTPS requests to the fixed Bot API host. It
does not follow redirects or automatically retry sends. A success must identify a
positive message ID in the expected chat/topic. Rate-limit rejection retains
`retry_after`; ambiguous network/5xx/malformed responses remain unknown.

Text is plain, with link previews disabled. Splitting conservatively uses at most
4096 UTF-16 units and preserves every character, including whitespace and emoji.
There is no maximum part count. Attachments are full scoped, integrity-checked
retained JSON artifacts uploaded as documents; a later domain exporter may add
other formats. Telegram's 50 MB document limit is a preflight error, never truncation.

Parts have stable IDs/content fingerprints. Every send writes an unknown state and
increments its attempt count **before** entering the network. The memory transaction
checks the job's fencing token, lease and exact previous state. Only that attempt's
acknowledgement can finish it. A cancelled HTTP thread may still complete remotely;
its durable unknown part is therefore not requeued automatically.

Delivery jobs are claimed in canonical turn sequence and cannot overtake an earlier
running, failed or unknown answer in that session. Parts are sent in order. Confirmed
failure can be explicitly requeued after `retry_after`; acknowledged parts are never
resent, and untouched later parts remain pending. Reconciliation of unknown to sent
or confirmed failed does not increase attempts. The existing memory CAS interface
is the operator seam; no unverifiable automated Telegram history lookup is supplied.
Delivery never modifies canonical text, receipt, sequence or archives.

Typing is content-free, advisory and bounded by a short timeout. Its failures do not
affect the graph. No token, raw user text, prompt or remote error description is
written to diagnostic logs by this transport.

## Stage boundary

Tests use actual V2 graph/planner/engines/acquisition/composition/memory with controlled
Telegram and provider IO, plus direct HTTP serialization tests. No real Telegram
message was sent. This stage does not register production domains/providers, migrate
Redis, change credentials, alter V1/Docker, merge `main` or deploy a bot.

Stop after the Stage 12 report and wait for explicit permission for Stage 13.

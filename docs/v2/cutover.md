# Stage 14 — commissioning and clean cutover

Operator update: the production upgrade must retain `/opt/nerdush`, the existing
code checkout, `/opt/nerdush/nlp/stanza`, `/opt/nerdush/nlp/compiled`, and the
`nerdush-ai` service/container name. `/opt/nerdush-v2` is only temporary preparation.
Use [the in-place upgrade instructions](in-place-upgrade.md) for that deployment.
The procedure below is historical and superseded: its paths, SQLite backend and
service names are not the current production deployment contract. Use the linked
in-place procedure and [Redis storage correction](redis-storage.md) instead.

Status: the deployment candidate is prepared. Live acceptance has not been performed;
V1 has not been removed and production has not been switched.

The Stage-13 source is `5da53b7`; its closing report is `7d82f76`. The exact Stage-14
candidate and its CI results are recorded in [the stage report](stage-14-report.md).
Use that tested commit, not a moving branch name, for the image and operator policies.

## 1. Prepare an isolated candidate

Keep the existing V1 checkout, image, service configuration, credentials, Redis and
state. Record its actual deployed SHA, local modifications and image ID on the server.
No production snapshot or deployed SHA can be inferred from GitHub alone.
Create an isolated checkout of the tested Stage-14 commit, for example under
`/opt/nerdush-v2/code`; do not switch the checkout bind-mounted by the running V1.

From the candidate repository root, build an immutable local image tag:

```sh
export NERDUSH_V2_COMMIT="$(git rev-parse HEAD)"
export NERDUSH_V2_IMAGE="nerdush-ai:v2-${NERDUSH_V2_COMMIT}"
docker build --file Dockerfile.v2 --tag "$NERDUSH_V2_IMAGE" .
```

`Dockerfile.v2` contains only V2 sources, policies and tools. It uses the same root
execution identity as the existing image, an exec-form Python entry point and SIGTERM.
Dependencies include the existing pinned graph/NLP/network sets and
[ansible-core 2.19.13](https://pypi.org/project/ansible-core/2.19.13/) for SSH askpass.
The base image and transitive dependencies are not a reproducible digest lock; retain
the actual built image ID/digest with acceptance evidence. The root Dockerfile remains
the V1 baseline until the final removal gate.

Create distinct candidate directories; never point V2 state at a V1 data directory:

```sh
export NERDUSH_V2_OPERATOR_DIR=/opt/nerdush-v2/operator
export NERDUSH_V2_POLICY_DIR=/opt/nerdush-v2/policy
export NERDUSH_V2_MODEL_DIR=/opt/nerdush-v2/stanza
export NERDUSH_V2_STATE_DIR=/opt/nerdush-v2/state
install -d -m 700 "$NERDUSH_V2_OPERATOR_DIR" "$NERDUSH_V2_POLICY_DIR" \
  "$NERDUSH_V2_MODEL_DIR" "$NERDUSH_V2_STATE_DIR"
cp -a config/v2/. "$NERDUSH_V2_POLICY_DIR/"
```

For an existing candidate, review changes before updating its policy copy; never
overwrite an operator configuration during a restart. Provision the models once:

```sh
docker run --rm --entrypoint python3 \
  --mount "type=bind,src=$NERDUSH_V2_MODEL_DIR,dst=/models" \
  "$NERDUSH_V2_IMAGE" scripts/prepare_v2_nlp_models.py --model-dir /models
```

Do not modify the current V1 Stanza directory. Existing compatible models may instead
be copied into the candidate directory, then validated by `check` below.

## 2. Configure real identities, access and mounts

Populate these private files from the operator's current configuration:

| File | Required content |
|---|---|
| `operator/application.json` | Start from `deploy/v2/application.example.json`; every path is a container path. |
| `operator/telegram.json` | Copy `config/v2/telegram.json`; set the actual tenant, bot ID/username, allowed users/chats and language. Empty user ACL is refused. |
| `operator/inventory.json` | Explicit tenant and canonical Checkmk asset names. Include platform, IP, SSH user and mounted identity files for authenticated diagnostics; see [integration](integration.md). |
| `operator/runtime.env` | Existing values under the environment names declared by the application/provider policies. Never commit this file or print Compose's expanded configuration. |

The application example uses `NERDUSH_TELEGRAM_BOT_TOKEN`; provider names and credential
environment names come from `policy/providers.json`. SNMP is enabled only with
`NERDUSH_SNMP_COMMUNITY`. Password-based assets name their own `password_env` variables.
Keep the configured E2/E3/E4 order, limits and provider options. This preparation does
not infer new credentials, hosts or privileges from old conversations.

Keep private keys and known-hosts files in an existing protected host directory and
add a read-only Compose override mount, or place copies under the private operator
directory and refer to `/etc/nerdush-v2/...`. Preserve the originals. An SSH agent
requires its own socket mount and `SSH_AUTH_SOCK`. Verify actual access as the same
container user before accepting diagnostics.

Set `NERDUSH_V2_LIVE_DIR` to the host directory that contains the real Livestatus
socket named `live`. The Compose target is `/run/checkmk/live`. Mounting its directory
allows socket replacement after Checkmk restart; a read-only bind still permits
protocol connections. Do not use a guessed socket path.

`deploy/v2/compose.yaml` uses host networking for the local Ollama loopback endpoint
and existing diagnostics. It declares no V1 service, no Redis service and no host ports.
Its mounts must already exist (`create_host_path: false`). Restart is initially `no`
so a failed candidate does not continuously compete for the bot's polling token.

## 3. Commission before stopping V1

These two commands may run while V1 is active. They neither send Telegram messages
nor consume updates, and they do not open/create application state:

```sh
docker compose -p nerdush-v2 -f deploy/v2/compose.yaml run --rm --no-deps \
  nerdush-v2 preflight --config /etc/nerdush-v2/application.json
docker compose -p nerdush-v2 -f deploy/v2/compose.yaml run --rm --no-deps \
  nerdush-v2 verify-connections --config /etc/nerdush-v2/application.json
```

Both commands exit nonzero on failed checks and emit sanitized JSON. `preflight`
checks policy parsing, credentials' presence/format, binaries, dependency metadata,
provisioning markers, dedicated writable state and configured SSH identity files.
It does not load model tensors or prove protocol/host access. `verify-connections`
reads the full Checkmk hosts/services catalogue, checks all configured hosts against
that authority, and calls Telegram's [getMe and getWebhookInfo](https://core.telegram.org/bots/api#getme).
It requires the exact configured bot identity and no active webhook. It does not
delete a webhook, call `getUpdates`, send, invoke a model or assert deployment acceptance.

Next validate real application construction in the isolated V2 state directory:

```sh
docker compose -p nerdush-v2 -f deploy/v2/compose.yaml run --rm --no-deps \
  nerdush-v2 check --config /etc/nerdush-v2/application.json
```

`check` creates V2 SQLite stores and compiles all five Stanza languages; it performs
no live source/model/Telegram calls. It requires exclusive ownership even when another
V2 process is already running. A second `check` validates restart using the retained
cache. Never use this expensive stateful command as a periodic Docker health check.

## 4. Controlled live acceptance

Stop V1 through its existing deployment mechanism and confirm its poller has exited.
Keep its image/configuration/data for rollback. Only then start the candidate:

```sh
docker compose -p nerdush-v2 -f deploy/v2/compose.yaml up -d --no-deps nerdush-v2
docker compose -p nerdush-v2 -f deploy/v2/compose.yaml logs --tail 100 nerdush-v2
```

`run` performs recovery, then polls and delivers through the single graph. Do not run
V1 and V2 simultaneously with the same token. `application.lock` protects processes
sharing the V2 state directory; it cannot fence an independent V1 poller or another
machine with a different directory. No historical messages are automatically imported.
Review pending Telegram updates before the maintenance window; the Bot API queue is
shared and consumed offsets cannot be rolled back by restoring an image.

Record actual timestamps, candidate SHA/image digest, request/receipt IDs and outcome
for each acceptance row. Do not paste credentials or raw private payloads into reports.

| Acceptance | Required observation |
|---|---|
| Access and identity | An allowed user's requests work; a denied user/chat gets no infrastructure evidence. Private and group/topic scopes remain isolated. |
| Five languages | Use reviewed monitoring/host phrases from `config/v2/infra-nlp.json` in RU/EN/HE/ES/PT. Confirm the intended action and response language. |
| Deterministic evidence | `/live_summary`, `/live_host <canonical-host>`, `/live_crit`; compare counters and full service rows with the contemporaneous Checkmk results. |
| Diagnostics | Explicit Linux/ZFS/log, Junos, pfSense and SNMP reads for representative configured assets. Confirm source dates, target identity and complete output or a clear unavailable result. |
| Models | Real conversation and investigation; explicit E2/E3/E4 requests. Check structured responses, configured candidate order, actual usage and failure reporting. No automatic costed model probe is included in `preflight`. |
| Continuity | Multi-turn host follow-up, `/chat_new`, `/chat_end`, restart and recovery. Verify retained transcript, no repeated evidence call for committed work and no duplicate delivery. |
| Inventory/topology | Explicit refresh if required; verify canonical identities, dated snapshots and causal edges against actual sources. Discovery stays off unless explicitly configured. |

Live acceptance remains incomplete if any required row is unavailable or unverified.
The software CI and the connection report cannot replace this evidence.

These exact monitoring-summary phrases are present in the reviewed dataset:

| Language | Live request |
|---|---|
| RU | `Покажи статус` |
| EN | `Show a brief monitoring summary` |
| HE | `הצג סיכום קצר של הניטור` |
| ES | `Muestra un resumen de la monitorización` |
| PT | `Mostre um resumo do monitoramento` |

## 5. Rollback and final removal gate

On a failed acceptance, stop V2 through this Compose project and confirm its poller
has exited; then restart the preserved V1 service through the existing mechanism:

```sh
docker compose -p nerdush-v2 -f deploy/v2/compose.yaml stop nerdush-v2
```

Keep V2 state and reports for investigation. Do not delete databases/journals, use
`down -v`, flush Redis, clear the Telegram queue or repeat uncertain requests to hide
a failure. V2 requests already consumed from Telegram and V2 conversations are not
automatically present in V1 after rollback; preserve both histories.

After successful live acceptance, record its evidence and the accepted SHA/image,
then perform the final code cutover: replace the root packaging/entry point with the
accepted V2 image path, update deployment and release CI, retire V1 code/tests and
obsolete patches, verify no V2 import depends on them, and rerun the full gates before
merging to `main`. Preserve operator secrets, inventory, history and rollback artifacts.
Only at this point may the stage be reported as fully completed. The candidate
does not automatically merge, deploy, erase V1, change Redis or migrate user history.

# Nerdush AI

Version 1.0.41 adds `query_topology2`, a unified read-only Static/Live graph query
tool with a complete semantic field catalogue, explicit joins/aggregates and
exact result continuation. See [the topology2 query contract](sources/topology2/README.md#unified-graph-query-tool-1041).

Nerdush AI is a multilingual, Telegram-first infrastructure operations assistant.
It combines deterministic request routing, a LangGraph conversation path, retained
infrastructure facts, live monitoring, and guarded read-only collectors. Its primary
data sources are Redis, Check_MK/Livestatus, SNMP or NETCONF, and finally SSH, in a
configurable priority order.

The application is designed to answer operational questions from evidence rather
than conversation memory. Expensive collectors remain available as fallbacks; source
priority changes their order, not their visibility.

At startup the application assembles complete host cards from retained Redis
hardware and Check_MK snapshots into a resident dictionary. The planner and
retained-fact tools read this dictionary first. A scheduled reconciliation
checks the topology generation and card revision; changed snapshots are
replaced as one unit. External live checks are requested only for gaps or
freshness requirements. Automatic planning applies a shared per-host budget to
direct SNMP, NETCONF, and SSH probes. Concurrent Linux checks for one host are
batched over one read-only OpenSSH connection. The intervals and source order are set in
`sources/config.yml` under `topology` and `agent.context_broker`.

Storage capacity needs an explicit scope: block device, pool, named mount, or
all filesystems itemized. An unqualified filesystem capacity question prompts
for clarification; the application does not assume `/` or sum local mounts.

## Main capabilities

- English, Russian, Hebrew, Spanish, and Portuguese request handling.
- Deterministic Action DSL routes for reviewed operational workflows.
- LangGraph-based conversational orchestration for non-deterministic requests.
- Redis-backed sessions, semantic understand cache, topology, retained facts, and
  turn receipts for future human-feedback attribution.
- Check_MK/Livestatus monitoring data and scheduled or manual infrastructure
  discovery.
- Bounded read-only SNMP, NETCONF, Linux, pfSense, network-probe, and topology tools.
- A versioned semantic field catalog that separates field meaning from collection
  strategy.

## Repository layout

| Path | Purpose |
|---|---|
| `sources/bot.py` | Application entry point |
| `sources/config.yml` | Main reviewed configuration |
| `sources/semantic-fields.yml` | Authoritative semantic field contract |
| `sources/nerdush/` | Application packages and administrative CLIs |
| `sources/routing/nlp/` | Action DSL definitions and multilingual datasets |
| `sources/scripts/` | Operator, audit, migration, and benchmark commands |
| `sources/tests/` | Test suite |
| `sources/docs/` | Architecture and operations documentation |

## Standard deployment assumptions

The operator documentation uses this production layout:

| Item | Path or name |
|---|---|
| Compose directory | `/opt/nerdush` |
| Host Git checkout | `/opt/nerdush/bot/code` |
| Checkout inside the container | `/opt/nerdush/bot/code` |
| Application sources inside the container | `/opt/nerdush/bot/code/sources` |
| Application container | `nerdush-ai` |

`paths.base_dir` in `sources/config.yml` owns the deployment root. Runtime and
mounted paths beneath it are written as relative paths and resolved once during
configuration loading. Absolute overrides remain valid. Source-tree paths remain
relative to `config.yml`, while external mounts such as Check_MK data and `/proc`
log sinks remain explicit absolute paths.

Secrets belong in environment variables, mounted secret files, or Ansible Vault.
Do not commit Telegram tokens, API keys, passwords, production evidence, or raw
discovery output.

The minimum environment template is `sources/.env.example`. Production also needs
the Redis service, the configured Check_MK Livestatus socket, and the mounts declared
by the deployment environment.

## Infrastructure evidence sources

`agent.context_broker.collector_sources` in `sources/config.yml` controls
which source classes may provide evidence during a bot request. Set a class to
`false` to prevent its collector from running. The classes are `cache`
(resident snapshots and request-local tool reuse), `redis` (inventory and
topology collector reads), `checkmk`, `snmp_netconf`, `ssh`,
`network_discovery`, `network_probe`, and `web_search`. pfSense configuration
retrieval uses SCP and is controlled by `ssh`. All classes are enabled by
default.

For **cache only**, leave `cache: true` and set the other seven classes to
`false`. For **cache and Redis**, leave `cache: true` and `redis: true`
and set the other six classes to `false`. Missing evidence is reported as a
gap; disabling a source never turns missing facts into a negative finding.

Resident graph and host-card snapshots continue their scheduled refresh from
Redis when `cache` is enabled, even with the `redis` collector disabled.
Redis also remains available for sessions, checkpoints, and other runtime state.
The semantic understanding cache has its own `semantic_cache.enabled` setting.

## Service operations

Run these commands on the application server.

```bash
# Container state and resource usage
docker ps --filter name=nerdush-ai
docker stats --no-stream nerdush-ai

# Application version
docker exec nerdush-ai python3 -c \
  'import nerdush; print(nerdush.__version__)'

# Follow logs
docker logs --tail 200 -f nerdush-ai

# Restart after a source/configuration deployment
cd /opt/nerdush
docker compose restart nerdush-ai

# Rebuild after Dockerfile or requirements changes
cd /opt/nerdush
docker compose build nerdush-ai
docker compose up -d nerdush-ai
```

## Manual discovery

Discovery is intentionally an administrator operation and is not exposed as an
ordinary LLM tool. Only one run may be active at a time.

```bash
# Full background discovery; returns a run_id immediately
docker exec nerdush-ai python3 -m nerdush.discovery run --mode full

# Fast discovery without Ansible facts
docker exec nerdush-ai python3 -m nerdush.discovery run --mode quick

# Bypass valid fping/nmap caches
docker exec nerdush-ai python3 -m nerdush.discovery run --mode full --force

# Run in the foreground and print complete output
docker exec -it nerdush-ai python3 -m nerdush.discovery run --mode full --wait
```

Inspect progress, normalized results, raw records, and changes:

```bash
docker exec nerdush-ai python3 -m nerdush.discovery status
docker exec nerdush-ai python3 -m nerdush.discovery status --run-id RUN_ID
docker exec nerdush-ai python3 -m nerdush.discovery results --run-id latest
docker exec nerdush-ai python3 -m nerdush.discovery errors --run-id latest
docker exec nerdush-ai python3 -m nerdush.discovery hosts
docker exec nerdush-ai python3 -m nerdush.discovery hosts --unaccounted
docker exec nerdush-ai python3 -m nerdush.discovery host node3
docker exec nerdush-ai python3 -m nerdush.discovery diff --previous
docker exec nerdush-ai python3 -m nerdush.discovery hosts --raw
docker exec nerdush-ai python3 -m nerdush.discovery host node3 --raw
docker logs -f nerdush-ai | grep DISCOVERY
```

Build or inspect the generated Ansible inventory:

```bash
docker exec nerdush-ai python3 -m nerdush.discovery inventory-build
docker exec nerdush-ai python3 -m nerdush.discovery inventory-build --force
docker exec nerdush-ai ansible-inventory \
  -i /opt/nerdush/ansible-hosts --graph
docker exec nerdush-ai ansible-inventory \
  -i /opt/nerdush/ansible-hosts --host node3
```

Previewing discovery cleanup is read-only. The second command deletes only the
generated discovery/topology namespaces listed by the preview; it requires an
explicit acknowledgement.

```bash
docker exec nerdush-ai python3 -m nerdush.discovery cleanup
docker exec nerdush-ai python3 -m nerdush.discovery cleanup --apply --yes
```

See [network discovery and topology](sources/docs/network-discovery-topology.md) for
the source contracts, safety boundaries, retention rules, and manual Ansible usage.

## Semantic field catalog

`sources/semantic-fields.yml` is the authoritative semantic contract. It defines
canonical field IDs, aliases, types, units, coverage rules, and bindings to source
tiers. `CollectorRegistry` uses those bindings to plan collection. The understand
stage sees the semantic vocabulary but does not choose tools or data sources.

Collector replies remain complete in the request-local evidence registry. The
model sees separate views containing requested fields and dimensions (or the
explicit diagnostic section when that section itself was requested);
context packing, paging, and delegation cannot read raw collector references.
For a generic filesystem-capacity request, the view excludes remote/pseudo
mounts and reports a local total only when independent allocation can be
proved. An exact mount request can include remote mounts without folding them
into a generic local total.

Collector bindings also declare their target shape:

- `target_mode: batch` sends a bounded host set in one collector call;
- `target_mode: global` runs a source-wide query and attributes returned rows to
  the requested hosts;
- `merge_arguments` combines compatible field projections into one call.

At runtime, collection proceeds as strict configured waves (`redis`, `checkmk`,
`snmp_netconf`, then `ssh` by default). A lower-priority wave receives only the
host/field pairs that higher-priority payloads did not actually cover. This keeps
all fallback sources available without starting expensive fan-out speculatively.

Run catalog commands inside the production container because the census needs the
deployed Redis data, Check_MK socket, configuration, and host passports:

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 -m nerdush.semantic_catalog validate
'

docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 -m nerdush.semantic_catalog explain disk_space
'

docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 -m nerdush.semantic_catalog census
'

# Dry run: shows deterministic matches and unmapped candidates, changes nothing.
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 -m nerdush.semantic_catalog bootstrap
'
```

The census follows the configured source order. It reads retained Redis facts and
Check_MK data, then inspects SNMP/NETCONF and SSH capabilities already present in
host passports. It does not start an implicit fleet-wide SSH or network collection.

### Generate on the server, commit from a workstation

The production server does not need Git push access. Generate a candidate outside
the server checkout, copy it to the workstation, review it, and commit there.

On the server:

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 -m nerdush.semantic_catalog bootstrap \
    --write --output /opt/nerdush/semantic-fields.generated.yml
'
```

On the workstation, from the repository root:

```bash
scp root@monitoring:/opt/nerdush/semantic-fields.generated.yml \
  /tmp/semantic-fields.generated.yml

cp /tmp/semantic-fields.generated.yml sources/semantic-fields.yml
PYTHONPATH=sources python3 -m pytest -q sources/tests/test_semantic_catalog.py
git diff -- sources/semantic-fields.yml
git add sources/semantic-fields.yml
git commit -m "catalog: update discovered semantic field bindings"
git push origin main
```

Review `unmapped_candidates` manually. The bootstrap command deliberately does not
invent semantic definitions for unknown paths. Matching uses reviewed full-path
patterns, not ambiguous final keys such as `address`, `model`, or `name`. Physical
and virtual NIC facts remain interface-scoped; storage-device and chassis-component
facts do not become host-level attributes. To retain the full census in the configured
Redis runtime database, add `--write-raw-redis` together with `--write`.

Use `init` only when a configured catalog path does not yet exist:

```bash
cd /opt/nerdush/bot/code/sources
python3 -m nerdush.semantic_catalog init --output /tmp/semantic-fields.yml
```

### What belongs in Git

Commit these files:

- `sources/nerdush/semantic_catalog.py`: executable catalog contract and tooling.
- `sources/semantic-fields.yml`: reviewed, reproducible baseline used at startup.
- `sources/config.yml`: the catalog path and source-priority configuration.

Do not commit these artifacts:

- `semantic-fields.yml.bak-*` bootstrap backups; `.gitignore` excludes them.
- census JSON or the raw census stored under the configured Redis key;
- production host values, credentials, raw evidence, or temporary exported files.

Do not add `sources/semantic-fields.yml` itself to `.gitignore`. The catalog SHA is
part of understand-cache versioning and turn receipts, so silently maintaining a
different catalog on each server would make deployments and feedback attribution
non-reproducible. Treat bootstrap output as a proposed source change: review it,
commit the intended contract, and deploy that commit normally.

## Local tool CLI

The operator-only CLI exposes the exact configured runtime registry. It is not a
Telegram command and it cannot execute tools marked non-runnable.

```bash
# List every configured tool
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py list
'

# Inspect one tool's description and JSON argument schema
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py describe get_problem_services
'

# Invoke a read-only tool with validated arguments
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py run get_problem_services \
    --args "{\"host\":\"node3\",\"limit\":20}"
'
```

Use `--json` with `list` or `describe`, `--compact` with `run`, and `--args -` to
read complex JSON from standard input. See [the tool CLI guide](sources/docs/tool-cli.md).

## Topology exports and audits

```bash
# Canonical JSON
docker exec nerdush-ai python3 -m nerdush.topology export \
  --format json --output /tmp/topology.json

# Human-readable views
docker exec nerdush-ai python3 -m nerdush.topology export \
  --format svg --view network --output /tmp/topology-network.svg
docker exec nerdush-ai python3 -m nerdush.topology export \
  --format svg --host node3 --depth 2 --output /tmp/topology-node3.svg

# Compare compact and lossless LLM context sizes
docker exec nerdush-ai python3 -m nerdush.topology context-audit \
  --output /tmp/topology-context-audit.json

# Copy an artifact to the server filesystem
docker cp nerdush-ai:/tmp/topology-network.svg ./topology-network.svg
```

## NLP maintenance

Normal startup validates the Stanza model cache and compiles the deterministic
routing catalog. These commands run the same checks manually:

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/prepare_nlp_models.py --config config.yml
'

docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/compile_nlp_routing.py --config config.yml
'
```

Add `--force` only when deliberately repairing the model cache or rebuilding the
compiled catalog. Generated NLP files live in the configured persistent runtime
directory and do not belong in Git.

## Configuration and collection audits

Run from `sources/` inside the container:

```bash
python3 scripts/audit_config.py --config config.yml
python3 scripts/audit_collection_paths.py
```

The collection-path audit is offline by default. Live mode is read-only but may
contact devices, so it requires explicit host names:

```bash
python3 scripts/audit_collection_paths.py --live --host node3
python3 scripts/audit_collection_paths.py --live --host ex4550-01 \
  --selector junos.diagnostics.interface_optics=xe-0/0/1
```

Use each command's built-in help to see the current contract:

```bash
python3 -m nerdush.discovery --help
python3 -m nerdush.semantic_catalog --help
python3 -m nerdush.topology --help
python3 scripts/nerdush_tool.py --help
python3 scripts/audit_collection_paths.py --help
```

## Redis maintenance commands

The following commands are exceptional maintenance, not routine discovery. Run the
preview/read-only form first and read the command help before applying changes.

```bash
# Preview obsolete collection state; --apply performs bounded deletion
python3 scripts/cleanup_legacy_collection_redis.py --config config.yml

# Rebuild incident vectors from canonical DB 3 records
python3 scripts/reindex_incidents.py --config config.yml

# Destructive: resets only Nerdush-owned vector DB state and requires confirmation
python3 scripts/reset_vector_store.py --config config.yml --confirm
```

Do not run Redis maintenance merely to refresh discovery or the semantic catalog.
Each script validates its configured database scope; preserve that separation.

## Tests and static checks

From the repository root:

```bash
PYTHONPATH=sources python3 -m pytest -q sources/tests
python3 -m ruff check sources
python3 -m compileall -q sources/nerdush sources/scripts
```

For a semantic-catalog-only change, the focused check is:

```bash
PYTHONPATH=sources python3 -m pytest -q sources/tests/test_semantic_catalog.py
```

## Further documentation

- [Operator documentation index](sources/docs/README.md)
- [Operations and deployment](sources/docs/operations.md)
- [Architecture and context model](sources/docs/architecture.md)
- [Network discovery and topology](sources/docs/network-discovery-topology.md)
- [Deterministic multilingual routing](sources/docs/nlp-routing.md)
- [Conversation segment memory](sources/docs/conversation-segment-memory.md)
- [Evidence projection](sources/docs/evidence-projection-v1.md)
- [Host passports and live evidence](sources/docs/host-passport-live-evidence.md)

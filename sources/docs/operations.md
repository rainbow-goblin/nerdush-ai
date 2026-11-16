# Operations and deployment

## Deploy an approved GitHub commit

Run the deployment script on the operator workstation. It updates the local and
remote `main` checkouts, verifies that the remote source tree is clean, and restarts
the service when `restart` is selected.

```bash
/home/andrey/workspace/scripts/one_touch_deploy_from_github.sh \
  /home/andrey/workspace \
  "Describe the deployed change" \
  restart
```

The script intentionally pulls `origin/main` only. A later plain `git pull` can
announce newly discovered remote feature branches while still reporting `Already up
to date`; this does not mean that a newer `main` commit was skipped.

Before deployment, the remote tree must be clean:

```bash
ssh root@monitoring 'cd /opt/nerdush/bot/code && git status --short'
```

Generated NLP files must not make this checkout dirty. They belong to
`/opt/nerdush/nlp/compiled/` inside the container. If an older installation still
modifies `sources/routing/nlp/compiled/`, inspect it before changing or deleting
anything; deploy the runtime-artifact configuration instead of using a destructive
Git command.

## Restart versus image rebuild

A restart uses the current image and bind-mounted source code:

```bash
cd /opt/nerdush
docker compose restart nerdush-ai
```

Restarting alone cannot install a Python package. When requirements change,
the existing Dockerfile installs them during an operator-authorized image build;
Compose's existing `build` configuration can then recreate the application
service with the updated image. Installing a dependency into the running
container is only a temporary restart-only alternative; recreation from an old
image loses it. See [Kubernetes dependency preparation](kubernetes.md#dependencies-and-restart)
for both routes. Disabling `topology.collectors.kubernetes` needs only an updated
configuration and a restart; it does not require rebuilding an image.
Dockerfile changes require a separately authorized image build; ordinary source
updates do not require one.

There is one authoritative dependency file: `sources/requirements.txt`. Do not add a
second requirements file under container configuration.

## Startup checks

Follow the service logs after a restart:

```bash
docker logs --tail 200 -f nerdush-ai
```

For a healthy NLP startup, look for the preparation and compilation success events:

```bash
docker logs --tail 500 nerdush-ai | grep -E \
  'STANZA_MODEL_CACHE_(HIT|READY)|NLP_COMPILED_CATALOG_CACHE_(HIT|MISS|READY)|NLP_ACTION_CATALOG_READY|ERROR|FAILED'
```

Check the generated catalogue and report from inside the container:

```bash
docker exec nerdush-ai sh -lc '
  ls -lh /opt/nerdush/nlp/compiled/
  python3 -m json.tool /opt/nerdush/nlp/compiled/compilation-report.v5.json | head -80
'
```

`/opt/nerdush/nlp/compiled/` and `/opt/nerdush/nlp/stanza/` are persistent,
versioned cache layers. The compiled manifest validates source, compiler,
configuration, model fingerprint and artifact digests before reuse. Bind-mount
their common parent:

```yaml
volumes:
  - /opt/nerdush/nlp:/opt/nerdush/nlp
```

Create both host directories before deployment:

```bash
mkdir -p /opt/nerdush/nlp/stanza /opt/nerdush/nlp/compiled
```
Startup downloads the configured model set only when its versioned manifest is
absent or no longer matches. It compiles the action catalog only when the compiled
manifest does not match. Use `scripts/prepare_nlp_models.py --force` for model repair
and `scripts/compile_nlp_routing.py --config config.yml --force` for an explicit
catalog rebuild.

## Run the compiler manually

Manual compilation validates datasets and actions without waiting for a deployment.
It writes the same configured runtime files as startup:

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/compile_nlp_routing.py --config config.yml
'
```

If you change routing files while the process is already running, restart the service
after a successful manual compile so it rebuilds its in-memory matchers. The normal
restart also compiles automatically, so a manual compile is primarily a quick
validation and diagnostics step.

## Verify Checkmk/Livestatus connectivity

The following read-only test asks the configured Livestatus socket for aggregate
counts. It does not invoke an LLM or Telegram.

```bash
docker exec -i nerdush-ai python3 - <<'PY'
import asyncio
import sys

sys.path.insert(0, "/opt/nerdush/bot/code/sources")
from nerdush.checkmk.client import LivestatusClient

async def main():
    client = LivestatusClient("/var/run/live")
    print("hosts:", await client.stats("hosts", {
        "up": "state = 0", "down": "state = 1",
        "unreachable": "state = 2", "pending": "state = 3",
    }))
    print("services:", await client.stats("services", {
        "ok": "state = 0", "warn": "state = 1",
        "crit": "state = 2", "unknown": "state = 3",
    }))

asyncio.run(main())
PY
```

If this succeeds but the action response is wrong, test the relevant local tool and
inspect the action result reference and renderer input. In particular, a tool output
can be an envelope such as `{ "source_tool": ..., "result": ... }`; a renderer must
use the nested `result` when that is the data contract.

## Routine diagnostics

```bash
# Container state and resource use
docker ps --filter name=nerdush-ai
docker stats --no-stream nerdush-ai

# Version from the source mounted in the container
docker exec nerdush-ai python3 -c \
  'import sys; sys.path.insert(0, "/opt/nerdush/bot/code/sources"); import nerdush; print(nerdush.__version__)'

# The complete local tool catalogue
docker exec -it nerdush-ai sh -lc \
  'cd /opt/nerdush/bot/code/sources && python3 scripts/nerdush_tool.py list'
```

## Semantic field catalog

`config.yml` explicitly includes `YAML/semantic-fields.yml`. Validate it before a
restart and inspect how a user-facing name resolves without loading the bot:

```bash
cd /opt/nerdush/bot/code/sources
python3 -m nerdush.semantic_catalog validate
python3 -m nerdush.semantic_catalog explain disk_space
```

Generate a read-only census in the configured priority order. The command reads
retained Redis facts, live Check_MK metadata, and the SNMP/NETCONF/SSH
capabilities declared by current host passports; it does not launch a hidden
fleet-wide SSH collection:

```bash
python3 -m nerdush.semantic_catalog census
python3 -m nerdush.semantic_catalog bootstrap
```

`bootstrap` is a dry run by default. Review `matched_fields` and
`unmapped_candidates`, then explicitly apply only deterministic path additions:

```bash
python3 -m nerdush.semantic_catalog bootstrap --write
```

The writer refuses to modify the catalog if the Redis census failed, validates
a temporary catalog, atomically replaces the configured file, and preserves the
previous file as `YAML/semantic-fields.yml.bak-<timestamp>`.
Add `--write-raw-redis` together with `--write` only when the full census should
also be retained at the configured `raw_catalog_key` in `redis.runtime_db`.

The preferred production workflow does not dirty the server checkout or require
Git push access on that server. Export a candidate in the container, copy it to
the operator workstation, review the diff, and commit from the workstation:

```bash
docker exec nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 -m nerdush.semantic_catalog bootstrap \
    --write --output /opt/nerdush/semantic-fields.generated.yml
'
```

Because `/opt/nerdush` is the persistent host-backed deployment root, the
workstation can copy `/opt/nerdush/semantic-fields.generated.yml` directly from
the server. `paths.base_dir` is the single configuration owner of this root;
runtime paths beneath it are relative in `config.yml` and resolved at load time.

The reviewed `sources/YAML/semantic-fields.yml` baseline belongs in Git. Census output,
temporary exports, and `YAML/semantic-fields.yml.bak-*` backups do not.

Use `grep` in minimal container images; `rg` is not installed by default:

```bash
docker exec nerdush-ai sh -lc \
  'grep -R -n -C 8 "monitoring_overview" /opt/nerdush/bot/code/sources'
```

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
`/data/nerdush/nlp-routing/` inside the container. If an older installation still
modifies `sources/routing/nlp/compiled/`, inspect it before changing or deleting
anything; deploy the runtime-artifact configuration instead of using a destructive
Git command.

## Restart versus image rebuild

A restart uses the current image and bind-mounted source code:

```bash
cd /opt/nerdush
docker compose restart nerdush-ai
```

Changing `sources/requirements.txt` or the Dockerfile
requires an image build. Restarting alone cannot install a Python package:

```bash
cd /opt/nerdush
docker compose build nerdush-ai
docker compose up -d nerdush-ai
```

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
  'STANZA_MODEL_CACHE_(HIT|READY)|NLP_LINGUISTIC_BACKENDS_READY|NLP_ACTION_CATALOG_COMPILED|ERROR|FAILED'
```

Check the generated catalogue and report from inside the container:

```bash
docker exec nerdush-ai sh -lc '
  ls -lh /data/nerdush/nlp-routing/
  python3 -m json.tool /data/nerdush/nlp-routing/compilation-report.v5.json | head -80
'
```

`/data/nerdush/nlp-routing/` is a container runtime path. Its persistence across a
container replacement depends on the compose volume definition; it is always safe to
recreate because startup compiles it again from the reviewed source datasets.

Stanza models are different: `/opt/nerdush/nlp/stanza/` is a persistent cache
and should be bind-mounted from the host. The compose service must include an
equivalent volume mapping:

```yaml
volumes:
  - /opt/nerdush/nlp/stanza:/opt/nerdush/nlp/stanza
```

Create the host directory before deployment:

```bash
mkdir -p /opt/nerdush/nlp/stanza
```

Startup downloads the configured model set only when its versioned manifest is
absent or no longer matches. Use `scripts/prepare_nlp_models.py --force` for an
explicit repair of a corrupt cache.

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

Use `grep` in minimal container images; `rg` is not installed by default:

```bash
docker exec nerdush-ai sh -lc \
  'grep -R -n -C 8 "monitoring_overview" /opt/nerdush/bot/code/sources'
```

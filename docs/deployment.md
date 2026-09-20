# Deployment

## Filesystem contract

The V2 deployment uses the existing production tree. It does not introduce an
`/opt/nerdush-v2` tree.

| Purpose | Path |
| --- | --- |
| Git checkout | `/opt/nerdush/bot/code` |
| Rendered Compose file | `/opt/nerdush/docker-compose.yml` |
| Unified application config | `/opt/nerdush/bot/code/sources/config.yml` |
| Stanza models | `/opt/nerdush/nlp/stanza` |
| Compiled NLP catalogue | `/opt/nerdush/nlp/compiled` |
| Writable application state | `/opt/nerdush/state` |
| Redis persistence | `/opt/redis-stack-data` |
| Ansible inventory | `/opt/nerdush/ansible-hosts` |
| Livestatus in container | `/var/run/live` |

The Compose project retains the service/container names `nerdush-ai`,
`redis-stack`, and `redis-config-init`, port 88 for the application, Redis ports
6379/8001, the whole-tree `/opt/nerdush` bind, and the Checkmk/NVDCT mounts.

## Ansible deployment contract

The production Compose template belongs to the external Ansible repository and
is not duplicated here. That template retains the existing variables
`nerdush_dir`, `nerdush_code_dir`, `nerdush_recipes_dir`, `redis_max_memory`,
`livestatus_socket_dir`, `omd_site`, `nvdct_data_dir`, `ollama_dir`,
`INSTALL_OLLAMA`, and `nerdush_build_context`, which resolves to the checkout
containing the root `Dockerfile`.

The existing `PYTHONPATH={{ nerdush_code_dir }}/sources` contract is retained. The
Supervisor program inside the image starts:

```text
/usr/local/bin/python3 -m nerdush.app run --config /opt/nerdush/bot/code/sources/config.yml
```

Bridge networking is retained so the configured Redis endpoint
`redis://redis-stack:6379` resolves by Compose service name. No Redis URL is
duplicated in the Compose environment.

## Image and update cycle

The root `Dockerfile` installs dependencies and copies only `container-files` and
requirements manifests. It does not copy `sources/nerdush`, `sources/config.yml`, models or
compiled NLP data.

Build the image after a dependency, base-image, system-package, Supervisor or
bootstrap change:

```sh
cd /opt/nerdush
docker compose build nerdush-ai
docker compose up -d
```

For an ordinary source or configuration update:

```sh
cd /opt/nerdush/bot/code
git pull --ff-only origin main
cd /opt/nerdush
docker compose restart nerdush-ai
```

Restarting reconstructs the process and reloads the complete `config.yml`.

## Preflight

The application provides a local configuration preflight and a read-only live
connection check:

```sh
cd /opt/nerdush/bot/code
PYTHONPATH=sources python3 -m nerdush.app preflight --config sources/config.yml
PYTHONPATH=sources python3 -m nerdush.app verify-connections --config sources/config.yml
```

The first command performs no network I/O. The second reads Redis, Checkmk and
Telegram identity/webhook state without modifying application data.

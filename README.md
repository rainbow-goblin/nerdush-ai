# Nerdush AI

`main` contains Nerdush AI V2. The former production implementation is preserved
in the `v1-legacy` branch.

The application keeps the existing production layout:

- repository: `/opt/nerdush/bot/code`;
- Compose project: `/opt/nerdush/docker-compose.yml`;
- Stanza models: `/opt/nerdush/nlp/stanza`;
- compiled NLP catalogue: `/opt/nerdush/nlp/compiled`;
- application state: `/opt/nerdush/state`;
- Redis Stack data: `/opt/redis-stack-data`;
- Checkmk Livestatus socket in the container: `/var/run/live`.

All runtime-configurable application values and their explicit defaults live in
[`sources/config.yml`](sources/config.yml). API keys and the Telegram token remain
environment variables whose names are declared in that file. The pre-existing
SNMP community stays in `config.yml` to preserve the production contract. The
process loads and validates the complete file on every container start.

The image contains the operating-system tools, Python dependencies, Supervisor
and bootstrap files. Source code, configuration, NLP models and compiled data
remain under `/opt/nerdush` and are bind-mounted by Compose. A normal code update
therefore needs `git pull --ff-only` followed by `docker compose restart nerdush-ai`;
the image is rebuilt only when dependencies, system packages or bootstrap files
change.

The production Compose template is owned and rendered by the external Ansible
repository; this application repository does not duplicate it.

## Development checks

Use Python 3.13 and a disposable Redis Stack instance:

```sh
python3 -m pip install -r requirements-v2-runtime.txt
export NERDUSH_TEST_REDIS_URL=redis://127.0.0.1:6379
python3 scripts/check_architecture.py
PYTHONPATH=sources python3 -W error -m unittest discover -s tests -p 'test_*.py' -v
PYTHONPATH=sources python3 scripts/contract_schemas.py --check
python3 scripts/check_v2_parity.py
python3 -m compileall -q sources/nerdush scripts tests
```

See [deployment](docs/deployment.md), [configuration audit](docs/configuration-audit.md),
[architecture](docs/architecture.md), and [Redis storage](docs/redis-storage.md).

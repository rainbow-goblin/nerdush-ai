# Local tool CLI

The CLI is an operator-only interface for inspecting and testing the same configured
tool registry used by Nerdush. It is not exposed through Telegram.

Run it inside the application container:

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py list
'
```

Show the exact tool description supplied to the model and its JSON argument schema:

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py describe get_problem_services
'
```

Run a tool with a JSON object:

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py run get_problem_services \
    --args '''{"host":"node3","limit":20}'''
'
```

Use `--args @file.json` for a JSON file or `--args -` to read JSON from standard
input. `consult_model` is intentionally listed but not executable from this CLI,
because it is a model-delegation capability rather than an infrastructure tool.

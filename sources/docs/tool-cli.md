# Local tool CLI and renderers

## Operator-only interface

The CLI inspects and invokes the exact configured runtime tool registry inside the
application container. It is not exposed through Telegram. The \`/tool\`, \`/tool_run\`,
and \`/run_tool\` Telegram commands are deliberately denied.

Run all commands from the monitoring host:

\`\`\`bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py --help
'
\`\`\`

## Discover tools and their LLM contract

List every registered tool:

\`\`\`bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py list
'
\`\`\`

Use \`list --json\` for scripts. The output marks whether a tool is LLM-visible or
internal. View the exact description given to the LLM, plus the Pydantic JSON argument
schema, before running a tool:

\`\`\`bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py describe get_problem_services
'
\`\`\`

Add \`--json\` to \`describe\` for machine-readable output.

## Run tools

Arguments must be one JSON object and must match the schema reported by \`describe\`.

\`\`\`bash
# A tool with no arguments
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py run get_monitoring_summary --args "{}"
'

# A tool with arguments
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py run get_problem_services \
    --args "{\\"host\\":\\"node3\\",\\"limit\\":20}"
'
\`\`\`

For complex JSON, send it through standard input:

\`\`\`bash
docker exec -i nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py run get_problem_services --args -
' <<'JSON'
{"host":"node3","limit":20}
JSON
\`\`\`

\`--args @file.json\` reads a file and \`--compact\` prints compact JSON.
\`consult_model\` may be displayed but is intentionally non-runnable in the CLI: an
operator test must not accidentally create an external model call or cost.

## Renderers

A renderer is a deterministic final formatting step in an Action DSL action. It
receives explicit YAML arguments and makes no tool or model call.

| Renderer | Input | Output |
|---|---|---|
| \`monitoring_summary_table_v1\` | \`data.hosts\`, \`data.services\`, \`language\` | monitoring table |
| \`host_status_v1\` | host record with sections | host report |
| \`markdown_table_v1\` | \`columns\`, \`rows\` | Markdown table |
| \`json_pretty\` | \`data\` | pretty JSON |

Renderers run as part of their enclosing action. To validate a renderer, first run its
preceding tool with this CLI and inspect the JSON shape; then make the action's \`data\`
reference select that exact object. For a monitoring tool envelope such as
\`{"source_tool": "...", "result": {...}}\`, use:

\`\`\`yaml
data: $steps.collect.result
language: $context.language
\`\`\`

Using \`$steps.collect\` in that case passes the envelope rather than the monitoring
counts and can render a table full of zeroes. Renderer definitions are reviewed in Git
with the action YAML; there is no Telegram renderer command or arbitrary remote code
execution endpoint.


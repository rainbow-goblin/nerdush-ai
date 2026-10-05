# Local topology2 tool CLI — E0

The CLI uses the same E0 registry as the bot: one tool, `query_topology2`.
It is local/operator-only; Telegram direct tool execution remains disabled.

From the monitoring host, inspect the tool without collecting graph data:

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py list
'
```

`describe query_topology2` prints the full LLM-facing description and argument
schema. Add `--json` for machine-readable metadata.

All operation fields belong inside the required `request` argument. The description
and JSON schema include the configured preview `page_size` bound. Omit it normally;
an oversized positive preference is capped without re-executing SQL. The complete
selection is retained independently of preview paging, and `row_count` reports its
size. Put totals and exceptions in named `summaries` in the same plan.

After one-to-many joins count owners with `count(DISTINCT h.ref)`, not `count(*)`.
Check nonempty address maps with `coalesce(cardinality(i.addresses),0)>0`.
`checkmk_address` and inventoried interface addresses have different meanings;
return separate columns for a generic host/address list.

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py describe query_topology2
'
```

A local query initializes this process's topology2 graph once, then evaluates its
DuckDB SQL plan, including explicitly selected batch Live observations. It does not use the running bot's memory or any
legacy infrastructure repository. The CLI prints the complete bounded selection;
no model context window or model-authored rendering is involved.

```bash
docker exec -i nerdush-ai sh <<'SH'
cd /opt/nerdush/bot/code/sources
python3 scripts/nerdush_tool.py run query_topology2 --args '{"request":{"operation":"query","sql":"SELECT name AS host FROM hosts ORDER BY name"}}'
SH
```

`schema` does not initialize Static collection. `continue` and `read_result` are
request/process-local operations for the running model/tool cycle; references from
an earlier CLI process cannot be reused. SQL memory/thread, byte, Live-owner/batch and other graph
limits remain in `config.yml: agent.topology2_query`. Coverage and failures stay
explicit. See [E0 architecture](architecture.md) for model paging and presentation.

Hardware overviews should select CPU/model/count fields and SQL disk groups.
Whole nested records are summarized by default; `presentation.detail=full` renders
requested detailed inventories as labeled records, with large output delivered as a
file. Graph refs remain available for joins and collection, but appear in answers
only with `show_references=true`. Original SQL values and the resident graph remain
intact. Byte column declarations control GiB/GB/TB conversion or exact-byte output.
Display bounds are configured in `agent.e0.presentation`; Telegram grid width is
configured in `telegram.reply_table_width_chars`.

# Local topology2 tool CLI — E0

The CLI uses the same E0 registry as the bot: the Cypher tool, `query_infrastructure`, plus configured public web search.
It is local/operator-only; Telegram direct tool execution remains disabled.

From the monitoring host, inspect the tool without collecting graph data:

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py list
'
```

`describe query_infrastructure` prints the full LLM-facing description and argument
schema. Add `--json` for machine-readable metadata.

All operation fields belong inside the required `request` argument. The description
and JSON schema include the configured preview `page_size` bound. Omit it normally;
an oversized positive preference is capped without re-executing SQL. The complete
selection is retained independently of preview paging, and `row_count` reports its
size. Put totals and exceptions in named `summaries` in the same plan.

After one-to-many joins count owners with `count(DISTINCT h.ref)`, not `count(*)`.
Check nonempty address maps with `coalesce(cardinality(i.addresses),0)>0`.
`cardinality()` is for maps; use `len()` for DuckDB lists and arrays. For a
distinct ordered child aggregate, select distinct child columns in a CTE before
calling `list(... ORDER BY ...)`; do not combine an unrelated `ORDER BY` expression
with `list(DISTINCT ...)`.
`checkmk_address` and inventoried interface addresses have different meanings;
return separate columns for a generic host/address list.

```bash
docker exec -it nerdush-ai sh -lc '
  cd /opt/nerdush/bot/code/sources &&
  python3 scripts/nerdush_tool.py describe query_infrastructure
'
```

A local query initializes this process's topology2 graph and native DuckDB generation
once, performs the initial configured bulk Live refresh, then evaluates its SQL plan.
It does not use the running bot's memory or any
legacy infrastructure repository. The CLI prints the complete bounded selection;
no model context window or model-authored rendering is involved.

```bash
docker exec -i nerdush-ai sh <<'SH'
cd /opt/nerdush/bot/code/sources
python3 scripts/nerdush_tool.py run query_infrastructure --args '{"query":"MATCH (h:Host) RETURN h.name AS host ORDER BY host","parameters":{},"freshness":"snapshot"}'
SH
```

`schema` does not initialize Static collection. `continue` and `read_result` are
request/process-local operations for the running model/tool cycle; references from
an earlier CLI process cannot be reused. SQL memory/thread, byte, Live-owner/batch and other graph
limits remain in `config.yml: agent.topology2_query`. Coverage and failures stay
explicit. See [E0 architecture](architecture.md) for model paging and presentation.

Response purpose applies to all declared types: overview, list, comparison, diagnosis
or details. SQL computes overview groups, totals, exceptions and unknown counts over
the full scope; lists retain every requested matching entity. Overview/comparison/
diagnosis may set `presentation.include_rows=false` to display named SQL summaries
while retaining full selected rows. Lists/details always display rows; absent summaries
fall back to rows. The renderer preserves every displayed projected value, formats
deep structures as labeled records. Telegram shows a first block and serves next-N/all
from retained presentation content; CLI continues returning its complete result.
It never samples first-N objects or chooses which observation matters. Graph refs
appear only with `show_references=true`. Byte column metadata controls units or exact
byte output. Display precision is in `agent.e0.presentation`; Telegram grid width is
in `telegram.reply_table_width_chars`. Nested sampling settings have been removed.

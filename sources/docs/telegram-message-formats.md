# Telegram message appearance

The active display catalogues are separate UTF-8 YAML files:

| File | Responsibility | Selected by |
| --- | --- | --- |
| `YAML/presentation/telegram.yml` | Monitoring blockquotes, state icons, field order, durations, HTML wrappers, table/card/list/code templates, separators, paging controls, commands and persona menus | `telegram.formats_catalog_file` in `config.yml` |
| `YAML/presentation/answers.yml` | Semantic column captions and translations of data values | `agent.e0.presentation.catalog_file` |
| `YAML/presentation/progress.yml` | Progress row/counter/number templates, separators, stages, icons, translations and diagnostic field captions | `telegram.activity.progress_catalog_file` |

The model writes explanations through the shared structured answer schema. Infrastructure tables select retained results with `presentation.result_refs`; scalar numerical conclusions use `content.facts` references. The renderer resolves original values and supplies table/fact forms. Intermediate results are never automatically attached to an explanation. The delivery boundary also normalizes recognized legacy Markdown tables. Administrative wording, command help and persona labels live in the Telegram YAML catalogue. If Telegram rejects HTML, `TELEGRAM_FORMAT_FALLBACK` records the reason before plain-text fallback.

Delivery behaviour lives in `config.yml`, separately from this appearance catalogue:

```yaml
telegram:
  reply_table_page_rows: 10
  reply_table_width_chars: 32
  delivery:
    default_table_delivery: page
    auto_continue_all: true
    large_result_rows: 1000
    large_result_blocks: 50
    max_messages_per_batch: 8
    compact_table_columns: 4
    compact_table_cell_chars: 160
    compact_table_hide_empty_columns: true
    compact_table_common_prefix_min_chars: 6
```

The default shows the first configured page and Next / All buttons when rows remain.
The complete selection stays retained. Asking for all entities selects the entire
population but keeps paged delivery; requesting all rows or the entire table
authorizes full delivery. An explicit all request completes output
across cancellable batches when `auto_continue_all` is enabled; disabling it
requires another continuation between batches. The original request and this
operator policy determine delivery, independently of the model's proposed mode.
Selection size, model preview size and Telegram delivery size remain separate.

## Default adaptive layout

`table_rendering.coverage_detail: summary` emits concise localized coverage
notices, including missing and undetermined field counts from full retained
results. Set `full` to print detailed coverage metadata for diagnostics.
Classification captions and values are translated in `answers.yml`; source
values and host names remain unchanged. Standard coverage/freshness notices
are owned by the runtime rather than model-authored caveats.

`table_rendering.layout: auto` is the default and applies to bot-generated and model-authored Markdown tables.

- Problems use compact blockquote records: state circle, host, meaningful age and full-width Details. A separate Service field is omitted; `monitoring.include_service: true` can add its name inside Details if desired.
- Multiple OK checks use a neutral compact table. A repeated host is shown once above the group; repeated green icons and empty ages are omitted. Check names are kept here because they identify the measurements. One summary gives the number of OK checks displayed, without asserting whole-host/fleet health.
- One host reachability observation remains one short state record. The deterministic `host_status` action does not query or print CPU/RAM/disk/GPU inventory.
- Inventory grids must fit `telegram.reply_table_width_chars` in display cells; wider or multiline views use full-width records rather than separate column panels. Before choosing the layout, `compact_table_hide_empty_columns` omits columns whose values are all empty or the catalogue's missing-value marker, across the complete retained table. A notice names those unavailable fields; they remain accessible through Details. A table with no meaningful values retains its fields. Numeric zero and explicit unknown classifications are values, not empty cells.
- When needed to fit a grid, `compact_table_common_prefix_min_chars` permits a shared identifier namespace/path prefix to move above it. The prefix ends at a colon or path separator, is printed explicitly, and is exactly shared by all populated values. Full identifiers remain retained and accessible through Details. `0` disables prefix factoring. This applies to arbitrary scalar columns without entity-specific aliases, identifier rewriting or shortened headers. Prefix/empty-field decisions use all retained rows, so later pages do not reinterpret the same column.
- A wide initial view retains up to `compact_table_columns` meaningful fields in their selected order and bounds cells by `compact_table_cell_chars`. Details expands the latest shown page and future pages without changing row counts or invoking the model/source. A narrow view keeps all meaningful fields even if it exceeds the wide-table column limit. `grid_max_columns` controls the single-object transition in auto layout; `details_priority_weight` remains accepted for compatibility. Explicit recursive details remain field-by-field.
- `deduplicate_columns: true` merges declared equivalent fields only when their complete vectors agree. Source-backed tables compare raw values before formatting. With `contextual_constants: true`, repeated owners become headings and other known raw-equal properties become shared context; unknown values never establish a known constant. Identity and original component rows remain intact. Explicit comparisons and fixed-column requests retain their columns.
- `telegram.delivery.max_messages_per_batch: 8` in `config.yml` limits data messages per batch; a continuation notice may add one control message. Unsent content stays retained, including partially sent row fragments, without dropping or replaying already delivered fragments. An explicit All request can continue through multiple bounded batches.
- `telegram.delivery.large_result_blocks: 50` requires an initial delivery choice for long unstructured output. Text blocks cannot bypass the message cap by appearing alongside a table.
- `telegram.delivery.large_result_rows: 1000` classifies large retained tables for delivery notices. Tables still show their first page, including when above this threshold; if the message cap interrupts an atomic row batch before any rows are committed, controls offer First N / Print everything. `0` disables the classification. Continuations read retained rows without another model or data query.
- Mixed WARN/CRIT and OK results retain source order and exact next-N/all row counts. Literal user code fences are never interpreted as data tables.
- Comparisons and details preserve constant columns using `preserve_columns_purposes`; `preserved_columns_layout: grid` supplies the compatibility form for fixed layouts. `presentation.preserve_columns` preserves explicitly requested fields. Model-authored tables do not infer constant properties from rounded strings by default (`model_tables_contextual_constants: false`). Source-backed tables compare raw values.
- The model selects `delivery` from the user's request and the configured default. Complete delivery still obeys the configured cancellable message batches.

`answers.fact`, `answers.quantity` and `answers.quantity_exact` format scalar
observations. Decimal precision limits live in `agent.e0.presentation` in
`config.yml`; units and human-facing forms remain separate from the arithmetic.

`table_rendering.column_roles` contains five-language aliases for State, Host, Age, Details and Service, so a model-authored `State / Host / Service / Details` table follows the same policy as native monitoring output. Unknown header roles keep their values. `states.services` and `states.hosts` keep numeric host and service state meanings distinct.

`table_rendering.layout: grid` explicitly selects grids; `blockquote` explicitly selects full-width records. `healthy_column_order` controls the neutral OK table's column order. The default is Check, Age (when known), Details.

## Native tables and retained records

Telegram's `sendRichMessage` receives explicit native tables. `result_titles`
travel with their tables through paging and view switches, including selections
with identical headers and row counts. Owner columns use schema provenance when
available, with the configured column roles as the compatibility fallback.
Repeated owners are grouped without sorting or deduplicating source rows.

Context is factored before calculating width. Primary columns remain visible;
the shortest supplementary columns are added when they fit. Scalar list items
occupy separate lines, and width is measured over the longest explicit line.
Declare rate columns with `unit: mbit_per_second` and
`display_unit: compact_rate` for decimal 100M / 1G / 10G values. Byte conversions
remain separate and retained source quantities do not change.

Supplementary sections are named for the host/section/record and row number.
They omit repeated primary fields and columns with no populated values.
The generic navigation-info button is omitted; a declared useful `Column.tooltip`
still appears as an on-demand column hint.

Blocks renders each record as an explicit native block quotation with separate
paragraphs for its fields. Single-record supplementary fields are inlined;
grouped member records remain in named expandable sections. Native block and
text limits are both enforced. Table/Blocks replay the last committed range
without advancing the cursor or making another model/source request. Older API
servers receive the retained literal-table or formatted-record fallback.

## Monitoring

`monitoring.layout` accepts `blockquote` or `grid`. `monitoring.columns` defines the order of the four fields: `state`, `host`, `age`, `details`. Each must appear once. The internal Markdown table carries the service/check identity as metadata so healthy-check tables can name their rows. The delivery renderer omits it from problem records. `monitoring.state_marker` identifies the state column and is not a visible State label in a blockquote.

`monitoring.icons` maps semantic categories `ok`, `warn`, `crit`, `unknown` to display symbols. Numeric host state 1 is DOWN and uses `crit`; numeric service state 1 is WARN and uses `warn`. Source semantics are not changed by editing icons.

```yaml
monitoring:
  layout: blockquote
  columns: [state, host, age, details]
  state_marker: '●'
  include_service: false
  icons:
    ok: '🟢'
    warn: '🟡'
    crit: '🔴'
    unknown: '⚪'
```

The row title and detail lines are independent templates:

```yaml
templates:
  monitoring.title: '> {state} **{host}** · {age}'
  monitoring.detail_line: '> {text}'
  monitoring.service_details: '{service}: {output}'
```

Keep `>` in both blockquote templates. Details retain their full text and receive the available line width; they are split only when required by the Telegram message limit. The existing next-N/all controls retain row counts even when one row spans several messages.

`age.days`, `age.hours`, `age.minutes` control alert age. `elapsed.seconds`, `elapsed.minutes`, `elapsed.hours` control session/profiling durations. The renderer calculates numerical components; YAML owns their display.

## Other templates

| Prefix | Inputs / purpose |
| --- | --- |
| `paging.caption` | `rows_label`, `first`, `last`, `of_label`, `total` |
| `paging.panel_suffix` | `panels_label`, `panel`, `panels` |
| `paging.grid` | `caption`, `header`, `rows`; keep code fences around literal grid cells |
| `paging.notice` | `total_label`, `total`, `noun`, `shown_label`, `shown`, `remaining_label`, `remaining`, `question` |
| `paging.next_button` | `label`, `count` |
| `answers.field` / `answers.inline_field` | `label`, `value`; cards and nested detail fields |
| `answers.list_item` / `answers.step` | `text`; numbered steps also receive `number` |
| `answers.code` | `fence`, `language`, `text`; keep matching fences |
| `answers.table_row` | `cells`; keep Markdown table boundaries for row-aware pagination |
| `commands.hello` | `version`, `redis_status`, `commands` |
| `commands.status` | Session, request and token statistics; the supplied YAML lists every placeholder |

`labels` contains English, Russian, Hebrew, Spanish and Portuguese translations. `unknown_value` is the display of missing values; missing data never establishes that an object is absent.

Templates use Python-style named placeholders and numeric format specifications such as `{ratio:.1%}`. They do not execute code. Required placeholders and five-language translations are checked at startup; attribute/index lookup in placeholders is forbidden. Literal braces must be escaped as `{{` and `}}`.

## HTML and complete template ownership

All normal-path appearance is declared in YAML. `telegram.yml` owns `html.blockquote`, `html.heading`, `html.bold`, `html.italic`, `html.strike`, `html.code`, `html.code_block`, `html.link`, list/task wrappers and the horizontal rule. `html.*` placeholders receive escaped text or HTML already produced by the same adapter; the link URL is escaped independently. Raw model/evidence HTML is never treated as trusted markup.

```yaml
templates:
  html.blockquote: '<blockquote>{text}</blockquote>'
  html.bold: '<b>{text}</b>'
  html.code_block: '<pre><code>{text}</code></pre>'
  html.link: '<a href="{url}">{text}</a>'
  grid.cell: '{value}{padding}'
  grid.separator: '{line}'
  persona.selected: '✓ {label}'
separators:
  grid_cells: '  '
  grid_border: '-'
  grid_padding: ' '
```

`paging.grid` declares the complete visible table wrapper. Telegram grids are literal aligned text in a code block; changing `html.code_block` changes their final HTML wrapper. Border and cell separators are configurable without changing the width calculation. Keep code fences in Markdown grid templates and line/block separators as newlines when using row-aware table parsing. These delimiters are part of the intermediate table/code representation; choosing arbitrary delimiters can prevent it from being recognized as a table.

`templates.commands.*` contains all command wording and per-item templates, including legacy monitoring/discovery commands, profiling rows/reports, action proposals, usage and error messages. `tool_catalog` supplies the grouped `/tools` headings/descriptions. `command_menu` supplies BotCommand names/descriptions; it does not register new handlers. `labels.persona.*`, `persona.menu` and `persona.selected` own the role/style menu. Command/message templates use Markdown; only `html.*` contains raw HTML. Document captions and Telegram callback alerts are plain text.

`answers.compact_field`, `answers.repeated`, `answers.quantity`, `answers.path` and `answers.byte_column` control compact nested values and units. `separators.line`, `block`, `inline`, `items` and `list_indent` control display spacing. No renderer uses a mutable global policy: answer rendering, delivery, continuations, commands, activity and profiling receive the configured catalogue.

`progress.yml` owns `templates.row`, `counter`, `position`, `float`, `details_separator`, localized `duration` and `initial`. For example, change `row` to `'{status} {icon} **{label}** · {details}'` to make stage names bold. Progress is projected through the configured HTML adapter for private drafts and group ephemeral messages. The old `telegram.activity.group_ephemeral_text` field is retained only as a compatibility fallback when no initial text exists in the catalogue. Python progress templates are only fallback values for older/minimal catalogues.

## Loading and code boundary

Paths in `config.yml` are resolved relative to that file. The loaded Telegram catalogue is passed to both `PresentationSettings` and Telegram delivery, including retained continuations; catalogues are not set through mutable process-global policy.

`message_formats.py` loads and validates the catalogue. `agent/presentation.py` maps data into display fields. `telegram/paging.py` renders retained rows with the configured templates. `telegram/formatting.py` parses the accepted Markdown syntax and escapes untrusted content. Every generated HTML wrapper is selected from `templates.html.*`; Python contains no normal-path HTML appearance templates. Calculation, parsing, wrapping, pagination, access checks and transport retries remain code. If Telegram rejects custom HTML, delivery falls back to plain text through the bundled safe YAML projection.

Restart the bot after YAML changes using the existing manual deployment procedure. No image rebuild is needed.

## Interrupting delivery

`/chat_end`, `/chat_new` and a new non-paging question interrupt an active retained send, including a Telegram rate-limit sleep. Session commands signal interruption before acquiring the conversation lock; queued requests from the previous session are discarded. The current model result is withheld if a session change occurs while the model runs. An HTTP send already accepted by Telegram cannot be recalled. Pending delivery cursors remain process-local and are discarded on restart.


# Telegram message appearance

The active display catalogues are separate UTF-8 YAML files:

| File | Responsibility | Selected by |
| --- | --- | --- |
| `presentation/telegram.yml` | Monitoring blockquotes, state icons, field order, durations, table/card/list/code wrappers, paging controls, `/hello`, `/chat_status`, `/chat_new`, `/chat_end` | `telegram.formats_catalog_file` in `config.yml` |
| `presentation/answers.yml` | Semantic column captions and translations of data values | `agent.e0.presentation.catalog_file` |
| `presentation/progress.yml` | Progress stages, icons, translations and diagnostic field captions | `telegram.activity.progress_catalog_file` |

The model's prose remains content authored by the model. These catalogues describe the bot's presentation of that content and retained evidence. Legacy administrative commands retain their individual wording; their replies still pass through the shared table/paging transport where applicable.

## Monitoring

`monitoring.layout` accepts `blockquote` or `grid`. `monitoring.columns` defines the order of the four fields: `state`, `host`, `age`, `details`. Each must appear once. The internal Markdown table uses `monitoring.state_marker` to identify this layout; the marker is not a visible State label in a blockquote.

`monitoring.icons` maps semantic categories `ok`, `warn`, `crit`, `unknown` to display symbols. Numeric host state 1 is DOWN and uses `crit`; numeric service state 1 is WARN and uses `warn`. Source semantics are not changed by editing icons.

```yaml
monitoring:
  layout: blockquote
  columns: [state, host, age, details]
  state_marker: '●'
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

## Loading and code boundary

Paths in `config.yml` are resolved relative to that file. The loaded Telegram catalogue is passed to both `PresentationSettings` and Telegram delivery, including retained continuations; catalogues are not set through mutable process-global policy.

`message_formats.py` loads and validates the catalogue. `agent/presentation.py` maps data into display fields. `telegram/paging.py` renders retained rows with the configured templates. `telegram/formatting.py` remains the safe Markdown-to-Telegram-HTML transport adapter: escaping, accepted Markdown syntax and Telegram HTML tags are protocol mechanics, not external templates.

Restart the bot after YAML changes using the existing manual deployment procedure. No image rebuild is needed.

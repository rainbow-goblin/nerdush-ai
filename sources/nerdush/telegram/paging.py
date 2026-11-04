"""Retain presentation rows and deliver requested ranges without querying evidence again."""
from __future__ import annotations

import asyncio
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from os.path import commonprefix
from time import monotonic
from uuid import uuid4

from nerdush.message_formats import MessageFormats, default_message_formats
from nerdush.presentation.delivery import DeliveryPolicy, NestedTable

from .formatting import split_message
from .table_layout import (
    deduplicate_columns,
    render_adaptive_table,
    render_mobile_table,
)


def table_cells(line: str) -> list[str] | None:
    """Parse escaped pipes and preserve empty table cells."""
    line = line.strip()
    if not re.search(r"(?<!\\)\|", line):
        return None
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith(r"\|"):
        line = line[:-1]
    return [value.strip().replace(r"\|", "|") for value in re.split(r"(?<!\\)\|", line)]


def table_separator(line: str) -> bool:
    """Recognize a Markdown table separator without interpreting data rows."""
    cells = table_cells(line)
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def response_language(text: str) -> str:
    """Choose delivery labels from the rendered reply; no model call is needed."""
    if re.search(r"[а-яА-ЯёЁ]", text):
        return "ru"
    if re.search(r"[\u0590-\u05ff]", text):
        return "he"
    if re.search(r"\b(?:endereços|mostrados|servidores com|resumo|informações)\b", text, re.IGNORECASE):
        return "pt"
    if re.search(r"\b(?:direcciones|mostradas|servidores con|resumen|información)\b", text, re.IGNORECASE):
        return "es"
    return "en"


def labels(language: str, formats: MessageFormats | None = None) -> tuple[str, ...]:
    """Read all navigation labels from the external display catalogue."""
    formats = formats or default_message_formats()
    return tuple(formats.label("paging." + key, language) for key in
                 ("rows", "of", "total", "shown", "remaining", "next", "all", "question"))


def _display_width(value: str) -> int:
    """Measure the widest explicit line, including wide Unicode characters."""
    return max((sum(0 if unicodedata.combining(char) or unicodedata.category(char) == "Cf"
                    else 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1 for char in line)
                for line in value.replace("<br>", "\n").splitlines()), default=0)


def _compact_projection(headers, rows, formats, policy, width_chars, preserve_columns=False, compact_columns=None):
    """Measure a complete retained table before hiding fields or factoring identifiers."""
    all_columns = tuple(range(len(headers)))
    missing_values = {"", formats.unknown_value, *formats.labels["answers.not_reported"].values()}
    empty = tuple(index for index in all_columns
                  if all(value[index] in missing_values for value in rows))
    meaningful = tuple(index for index in all_columns if index not in empty)
    candidates = meaningful if meaningful and policy.compact_table_hide_empty_columns else all_columns
    candidate_width = sum(max(_display_width(value) for value in
                             [headers[index], *(row[index] for row in rows)]) for index in candidates)
    candidate_width += 2 * max(0, len(candidates) - 1)
    columns = all_columns if preserve_columns else candidates
    hidden_empty = tuple(index for index in empty if index not in columns)
    widths = {index: max(_display_width(value) for value in
                        [headers[index], *(row[index] for row in rows)]) for index in columns}
    width = sum(widths.values()) + 2 * max(0, len(columns) - 1)
    if width > width_chars and compact_columns:
        columns = tuple(index for index in columns if index in compact_columns)
        widths = {index: widths[index] for index in columns}
        width = sum(widths.values()) + 2 * max(0, len(columns) - 1)
    prefixes = []
    if width > width_chars and policy.compact_table_common_prefix_min_chars:
        options = []
        for index in columns:
            values = [row[index] for row in rows if row[index] not in missing_values]
            if len(set(values)) < 2 or any("\n" in value or "<br>" in value for value in values):
                continue
            common = commonprefix(values)[:policy.compact_table_cell_chars]
            boundary = max(common.rfind(char) for char in (":", "/", "\\", " ")) + 1
            prefix = common[:boundary]
            if len(prefix) < policy.compact_table_common_prefix_min_chars or any(value == prefix for value in values):
                continue
            shortened = max(_display_width(value) for value in
                            [headers[index], *(value[len(prefix):] for value in values), formats.unknown_value])
            saving = widths[index] - shortened
            if saving > 0:
                options.append((saving, index, prefix))
        for saving, index, prefix in sorted(options, reverse=True):
            prefixes.append((index, prefix))
            width -= saving
            if width <= width_chars:
                break
    clipped = any(len(row[index]) > policy.compact_table_cell_chars for row in rows for index in columns)
    compact = columns != all_columns or bool(prefixes) or clipped or candidate_width > width_chars
    return columns, tuple(sorted(prefixes)), hidden_empty, compact


def _compact_grid(headers, rows, width_chars):
    """Fit comparison rows without clipping numbers or wrapping captions by letter.

    Numeric quantities keep their value and unit; a common unit can be stated
    once in the legend. Identity columns stay verbatim whenever they fit.
    Long descriptive cells use an explicit ellipsis and remain in Details.
    """
    rows = [list(row) for row in rows]
    captions, legend = list(headers), []
    numeric = re.compile(r"[+-]?(?:\d+(?:[.,]\d+)?|\d{1,3}(?:,\d{3})+)(?:\s*[%A-Za-z]+)?$")
    for column, header in enumerate(headers):
        values = [row[column] for row in rows]
        units = [re.fullmatch(r"([+-]?\d+(?:[.,]\d+)?)\s+([A-Za-z%]+)", value) for value in values]
        known_units = [match for match in units if match is not None]
        if known_units and all(match or value in {"", "—"} for match,value in zip(units,values,strict=True)) and len({match[2] for match in known_units}) == 1:
            unit = known_units[0][2]
            legend.append(f"{header}: {unit}")
            for row, match in zip(rows, units, strict=True):
                if match is not None:
                    row[column] = match[1]
    original_rows = [list(row) for row in rows]
    natural = [max(1, *(_display_width(row[i]) for row in rows)) for i in range(len(headers))]
    # One separator cell is sufficient for a dense mobile grid.
    budget = width_chars - max(0, len(headers)-1)
    widths = list(natural)
    if sum(widths) > budget:
        fixed = [all(numeric.fullmatch(row[i]) or row[i] in {"", "—"} for row in rows)
                 or i == 0
                 or bool(re.search(r"model|serial|uuid|address|ip(?:v[46])?|cpu|модель|серий|адрес|מודל|כתובת", headers[i], re.I))
                 for i in range(len(headers))]
        widths = [natural[i] if fixed[i] else min(natural[i], 3) for i in range(len(headers))]
        for minimum in (2, 1):
            if sum(widths) <= budget:
                break
            widths = [natural[i] if fixed[i] else min(natural[i], minimum) for i in range(len(headers))]
        if sum(widths) > budget:
            return None
        while sum(widths) < budget:
            options = [i for i in range(len(widths)) if widths[i] < natural[i]]
            if not options:
                break
            # Finish short values first; one verbose descriptive cell must not
            # consume the space needed by every other requested value.
            widths[min(options, key=lambda i:natural[i]-widths[i])] += 1
        for row in rows:
            for i,value in enumerate(row):
                if _display_width(value) > widths[i]:
                    row[i] = _header_lines(value, max(1,widths[i]-1))[0] + "…" if widths[i]>1 else "…"
        # Display compression must not collapse distinct retained values into
        # one visible identifier. Try both ends before the full-record fallback.
        for column in range(len(headers)):
            originals = [row[column] for row in original_rows]
            if len({row[column] for row in rows}) == len(set(originals)):
                continue

            def edge(value, budget, tail=False):
                pieces, used = [], 0
                for char in reversed(value) if tail else value:
                    width = _display_width(char)
                    if used + width > budget:
                        break
                    pieces.append(char)
                    used += width
                result = "".join(reversed(pieces) if tail else pieces)
                if tail:
                    while result and unicodedata.combining(result[0]):
                        result = result[1:]
                return result

            for suffix_width in range(1, widths[column]):
                prefix_width = widths[column] - suffix_width - 1
                proposed = [value if _display_width(value) <= widths[column] else
                            edge(value, prefix_width) + "…" + edge(value, suffix_width, True)
                            for value in originals]
                if len(set(proposed)) == len(set(originals)):
                    for row, value in zip(rows, proposed, strict=True):
                        row[column] = value
                    break
            else:
                return None
    used = set()
    for i, header in enumerate(headers):
        if len(_header_lines(header,widths[i])) <= 2 and all(_display_width(word) <= widths[i] for word in header.split()):
            continue
        initials = ''.join(word[0] for word in re.findall(r"\w+",header)) or str(i+1)
        short = initials[:widths[i]]
        if short in used:
            short = str(i+1)
        used.add(short)
        captions[i] = short
        legend.append(f"{short}: {header}")
    return captions,rows,widths,legend


def _header_lines(value, width):
    """Wrap captions inside their own columns without clipping data or Unicode."""
    lines = []
    while _display_width(value) > width:
        used, boundary = 0, 0
        for index, char in enumerate(value):
            used += _display_width(char)
            if used > width:
                break
            boundary = index + 1
        split = value.rfind(" ", 0, boundary + 1)
        boundary = split if split > 0 else max(1, boundary)
        lines.append(value[:boundary].rstrip())
        value = value[boundary:].lstrip()
    return [*lines, value]


def render_table(headers: list[str], rows: list[list[str]], *, start: int, total: int,
                 width_chars: int, chunk_size: int, language: str,
                 cell_max_chars: int = 600, formats: MessageFormats | None = None,
                 shared_host: str | None = None,
                 shared_fields: list[tuple[int, str]] | None = None,
                 wrap_headers: bool = True, compact_grid: bool = True) -> list[str]:
    """Keep a narrow grid or switch complete rows to native wrapping records."""
    formats = formats or default_message_formats()
    if formats.table_rendering.layout == "auto":
        grid_formats = formats.model_copy(deep=True)
        grid_formats.table_rendering.layout = "grid"
        grid_formats.monitoring.layout = "grid"
        def grid(selected_headers, selected_rows, offset, limit):
            """Apply the existing literal-grid transport only to selected compact columns."""
            return render_table(selected_headers, selected_rows, start=start + offset, total=total,
                width_chars=width_chars, chunk_size=limit, language=language,
                cell_max_chars=cell_max_chars, formats=grid_formats, wrap_headers=wrap_headers, compact_grid=compact_grid)
        return render_adaptive_table(headers, rows, formats=formats, chunk_size=chunk_size,
                                     language=language, total=total, grid=grid, shared_host=shared_host,
                                     shared_fields=shared_fields or [])
    if formats.table_rendering.layout == "blockquote":
        return render_mobile_table(headers, rows, formats=formats, chunk_size=chunk_size)
    policy = formats.monitoring
    state_index = policy.columns.index("state")
    if len(headers) == 4 and headers[state_index].strip() == policy.state_marker and policy.layout == "blockquote":
        pieces = []
        for row in rows:
            record = dict(zip(policy.columns, row, strict=True))
            title = formats.render("monitoring.title", **record)
            # Preserve complete details; only transport-sized fragments are split.
            line_overhead = len(formats.render("monitoring.detail_line", text=""))
            parts = split_message(record["details"].replace("<br>", "\n"), max(1, chunk_size - len(title) - 64 - line_overhead))
            for part in parts:
                pieces.append(title + formats.separators["line"] + formats.separators["line"].join(formats.render("monitoring.detail_line", text=line) for line in part.splitlines()))
        return pieces
    headers = [value.strip() for value in headers]
    original_rows = [[value.strip() for value in row] for row in rows]
    context = []
    natural_size = sum(max(_display_width(value) for value in [header, *(row[i] for row in original_rows)])
                       for i, header in enumerate(headers)) + 2 * max(0, len(headers)-1)
    if natural_size > width_chars and shared_fields and compact_grid:
        constants = dict(shared_fields)
        # These constants were established over the entire retained selection,
        # not over this page. Factoring them is lossless and avoids repetition.
        context = [formats.render("answers.field", label=headers[i], value=value.replace("<br>", "\n"))
                   for i,value in shared_fields]
        kept = [i for i in range(len(headers)) if i not in constants]
        if kept:
            headers = [headers[i] for i in kept]
            original_rows = [[row[i] for i in kept] for row in original_rows]
    natural_widths = [max(_display_width(value or formats.unknown_value) for value in
                         [header, *(row[index] for row in original_rows)]) for index, header in enumerate(headers)]
    data_widths = [max([1, *(_display_width(row[index] or formats.unknown_value) for row in original_rows),
                       *(_display_width(char) for char in header)]) for index, header in enumerate(headers)]
    separators = 2 * max(0, len(headers) - 1)
    widths = list(natural_widths)
    if sum(widths) + separators > width_chars and wrap_headers and sum(data_widths) + separators <= width_chars and all(len(_header_lines(header, data_widths[i])) <= 2 for i, header in enumerate(headers)):
        widths = data_widths
        while sum(widths) + separators < width_chars:
            candidates = [index for index in range(len(headers)) if widths[index] < natural_widths[index]]
            if not candidates:
                break
            selected = max(candidates, key=lambda index: natural_widths[index] - widths[index])
            widths[selected] += 1
    legend = context
    if sum(widths) + separators > width_chars:
        fitted = _compact_grid(headers, original_rows, width_chars) if compact_grid else None
        if fitted is None:
            return render_mobile_table(headers, original_rows, formats=formats, chunk_size=chunk_size)
        headers, original_rows, widths, compact_legend = fitted
        legend.extend(compact_legend)
        formats = formats.model_copy(deep=True)
        formats.separators["grid_cells"] = " "
    if any("<br>" in value or "\n" in value for row in original_rows for value in row):
        return render_mobile_table(headers, original_rows, formats=formats, chunk_size=chunk_size)
    rows = original_rows
    panels = [list(range(len(headers)))]
    name, of, *_ = labels(language, formats)
    pieces: list[str] = []
    for columns in panels:
        column_widths = [widths[column] for column in columns]

        def wrapped(values: list[str]) -> list[str]:
            # Natural widths already fit. Keep each value intact, including
            # combining characters, and pad using its actual display width.
            return [formats.separators["grid_cells"].join(
                formats.render("grid.cell", value=values[column] or formats.unknown_value,
                    padding=formats.separators["grid_padding"] * max(0, column_widths[index] -
                        _display_width(values[column] or formats.unknown_value)))
                for index, column in enumerate(columns)).rstrip()]

        header_parts = [_header_lines(headers[column], column_widths[index]) for index, column in enumerate(columns)]
        heading = [formats.separators["grid_cells"].join(formats.render("grid.cell",
            value=(part[line] if line < len(part) else ""),
            padding=formats.separators["grid_padding"] * max(0, column_widths[index] -
                _display_width(part[line] if line < len(part) else ""))) for index, part in enumerate(header_parts)).rstrip()
            for line in range(max(map(len, header_parts)))]
        heading.append(formats.render("grid.separator", line=formats.separators["grid_cells"].join(
            formats.separators["grid_border"] * width for width in column_widths)))
        row_blocks = [formats.separators["line"].join(wrapped(row)) for row in rows]
        pending: list[tuple[int, str]] = []

        def flush() -> None:
            if not pending:
                return
            first, last = pending[0][0], pending[-1][0]
            caption = formats.render("paging.table_caption", rows_label=name, first=first, last=last, of_label=of, total=total)
            pieces.append(formats.render("paging.grid", caption=caption,
                header=formats.separators["line"].join(heading), rows=formats.separators["line"].join(block for _, block in pending)))
            pending.clear()

        for offset, block in enumerate(row_blocks):
            pending.append((start + offset, block))
            caption_budget = 100 + sum(len(line) + 1 for line in heading) + len(formats.render("paging.grid", caption="", header="", rows=""))
            if len(block) + caption_budget > chunk_size:
                # The configured cell cap should make this exceptional. Keep the
                # row atomic and let its already-clipped representation stand alone.
                if len(pending) > 1:
                    current = pending.pop()
                    flush()
                    pending.append(current)
                flush()
            elif len(formats.separators["line"].join(value for _, value in pending)) + caption_budget > chunk_size:
                current = pending.pop()
                flush()
                pending.append(current)
        flush()
    if legend and pieces:
        pieces[0] = formats.join("block", [formats.join("line", legend), pieces[0]])
    return pieces


def prose_blocks(text: str, chunk_size: int) -> list[str]:
    """Keep fenced code together and balance every transport fragment."""
    blocks, pending, fence = [], [], None
    def flush() -> None:
        if pending:
            block = "\n".join(pending).strip("\n")
            if block:
                blocks.extend(split_message(block, chunk_size))
            pending.clear()
    for line in text.splitlines():
        match = re.fullmatch(r"\s*(`{3,}|~{3,})([\w.+-]*)\s*", line)
        if fence is not None:
            if match and match[1][0] == fence[0][0] and len(match[1]) >= len(fence[0]) and not match[2]:
                opening, closing = fence[1], fence[0]
                payload = "\n".join(pending)
                size = max(1, chunk_size - len(opening) - len(closing) - 2)
                # Fixed substrings preserve indentation/blank lines and every character.
                blocks.extend(opening + "\n" + payload[i:i+size] + "\n" + closing
                              for i in range(0, max(1, len(payload)), size))
                pending.clear()
                fence = None
            else:
                pending.append(line)
        elif match:
            flush()
            fence = (match[1], line.strip())
        elif not line.strip():
            flush()
        else:
            pending.append(line)
    if fence is not None:
        opening, closing = fence[1], fence[0]
        payload = "\n".join(pending)
        size = max(1, chunk_size - len(opening) - len(closing) - 2)
        blocks.extend(opening + "\n" + payload[i:i+size] + "\n" + closing
                      for i in range(0, max(1, len(payload)), size))
    else:
        flush()
    return blocks


@dataclass(slots=True)
class Unit:
    """One presentation row or one non-tabular block, never a resident graph object."""
    text: str = ""
    headers: list[str] | None = None
    row: list[str] | None = None
    row_index: int = 0
    table_total: int = 0
    table_id: int = 0
    shared_host: str | None = None
    shared_fields: list[tuple[int, str]] = field(default_factory=list)
    force_grid: bool = False
    compact_columns: tuple[int, ...] = ()
    view_columns: tuple[int, ...] = ()
    compact_prefixes: tuple[tuple[int, str], ...] = ()
    compact_empty_columns: tuple[int, ...] = ()
    compact: bool = False
    column_tooltips: tuple[str | None, ...] = ()
    detail_headers: tuple[str, ...] = ()
    detail_rows: tuple[tuple[str, ...], ...] = ()
    table_title: str = ""
    context_columns: tuple[int, ...] = ()
    detail_members: bool = False
    nested_tables: tuple[NestedTable, ...] = ()


@dataclass(slots=True)
class Page:
    """A sendable fragment and the cursor to commit after successful delivery."""
    text: str
    end: int
    rich_message: dict | None = None
    disclosure: bool = False


@dataclass(slots=True)
class PendingReply:
    """A bounded-lifetime copy of already-rendered answer content for one conversation."""
    units: list[Unit]
    language: str
    chunk_size: int
    page_rows: int
    width_chars: int
    cell_max_chars: int = 600
    formats: MessageFormats = field(default_factory=default_message_formats)
    delivery_policy: DeliveryPolicy = field(default_factory=DeliveryPolicy)
    token: str = field(default_factory=lambda: uuid4().hex[:16])
    position: int = 0
    created: float = field(default_factory=monotonic)
    expires: float = 0
    request_id: str | None = None
    result_refs: tuple[str, ...] = ()
    message_ids: list[int] = field(default_factory=list)
    fragments: list[Page] = field(default_factory=list)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    delivery: str = "page"
    observation_contexts: tuple = ()
    observation_diagnosis: bool = False
    delivered_observation_notes: set[str] = field(default_factory=set)
    observation_fragments: list[str] = field(default_factory=list)
    observation_batch_notes: list[str] = field(default_factory=list)
    expanded_fields: bool = False
    detail_fragments: list[str] = field(default_factory=list)
    last_page_start: int = 0
    view_mode: str | None = None
    view_fragments: list[Page] = field(default_factory=list)
    rich_available: bool = False
    view_message_ids: list[int] = field(default_factory=list)
    retiring_view_message_ids: list[int] = field(default_factory=list)
    notice_message_id: int | None = None

    @classmethod
    def parse(cls, text: str, *, chunk_size: int, page_rows: int, width_chars: int,
              language: str | None = None, cell_max_chars: int = 600,
              formats: MessageFormats | None = None,
              delivery_policy: DeliveryPolicy | None = None) -> PendingReply:
        """Parse all Markdown tables and preserve surrounding prose in source order."""
        # Recompute trusted runtime notices at send time, including later pages.
        # Ordinary model prose is never filtered or interpreted as metadata.
        source_text = str(text)
        for note in getattr(text, "observation_notes", ()):
            source_text = re.sub(r"(?m)^" + re.escape(note) + r"$", "", source_text)
        source = source_text.splitlines()
        units, prose, index, table_id = [], [], 0, 0
        formats = formats or default_message_formats()
        delivery_policy = delivery_policy or DeliveryPolicy()
        table_policies = list(getattr(text, "tables", ()))
        def flush() -> None:
            value = "\n".join(prose).strip()
            # Blank-delimited records remain together unless transport size requires splitting.
            units.extend(Unit(text=part) for part in prose_blocks(value, chunk_size))
            prose.clear()
        fenced = None
        while index < len(source):
            line = source[index]
            match = re.fullmatch(r"\s*(`{3,}|~{3,})([\w.+-]*)\s*", line)
            if match:
                if fenced is None:
                    fenced = match[1]
                elif match[1][0] == fenced[0] and len(match[1]) >= len(fenced) and not match[2]:
                    fenced = None
            headers = None if fenced else table_cells(line)
            if headers is None or index + 1 == len(source) or not table_separator(source[index + 1]):
                prose.append(line)
                index += 1
                continue
            rows, cursor = [], index + 2
            while cursor < len(source):
                row = table_cells(source[cursor])
                if row is None or len(row) != len(headers):
                    break
                rows.append(row)
                cursor += 1
            if not rows:
                prose.extend(source[index:cursor])
                index = cursor
                continue
            flush()
            table_id += 1
            policy_index = next((i for i, item in enumerate(table_policies)
                                 if tuple(headers) == item.headers and len(rows) == item.rows), None)
            policy = table_policies.pop(policy_index) if policy_index is not None else None
            if policy is None:
                headers, rows = deduplicate_columns(headers, rows, formats)
            if policy and policy.title and units and units[-1].row is None and units[-1].text == policy.title:
                # The title travels with its table, including view replays and later pages.
                units.pop()
            host_index = policy.owner_column if policy and policy.owner_column is not None else next(
                (i for i, header in enumerate(headers) if formats.column_role(header) == "host"), None)
            # None keeps compatibility for tables without semantic metadata;
            # -1 explicitly says the renderer found no owning-host column.
            if host_index == -1:
                host_index = None
            hosts = {row[host_index] for row in rows} if host_index is not None else set()
            shared_host = next(iter(hosts)) if len(hosts) == 1 and next(iter(hosts)) not in {"", formats.unknown_value} else None
            shared_fields = []
            allow_constants = (policy is not None or formats.table_rendering.model_tables_contextual_constants)
            if allow_constants and formats.table_rendering.contextual_constants and len(rows) > 1:
                for i, header in enumerate(headers):
                    if formats.column_role(header) is not None or (policy is not None and i not in policy.constants):
                        continue
                    values = {row[i] for row in rows}
                    if len(values) == 1:
                        shared_fields.append((i, rows[0][i] or formats.unknown_value))
            roles = [formats.column_role(header) for header in headers]
            monitoring = "host" in roles and "details" in roles and any(role in {"state", "host_state"} for role in roles)
            missing_values = {"", formats.unknown_value, *formats.labels["answers.not_reported"].values()}
            preserve = bool(policy and policy.preserve_columns)
            declared_owner = policy is not None and policy.owner_column is not None and policy.owner_column >= 0
            owner_heading = bool(policy and policy.owner_heading and declared_owner)
            group_owner = (host_index is not None and len(headers) > 1 and
                           (owner_heading or (not monitoring or declared_owner)
                            and not preserve and formats.table_rendering.contextual_constants))
            host_counts = Counter(row[host_index] for row in rows) if host_index is not None else {}
            identity_index = next((i for i, role in enumerate(roles) if role == "identity"),
                                  next((i for i in range(len(headers)) if i != host_index), 0))
            if not monitoring and not preserve and formats.table_rendering.contextual_constants:
                # Only raw-equal constants declared upstream may be factored after formatting.
                shared_fields = [(i, rows[0][i]) for i in (policy.constants if policy else [i for i, _ in shared_fields])
                                 if i not in {host_index, identity_index} and roles[i] not in {"state", "host_state", "age"}
                                 and rows[0][i] not in missing_values]
            elif preserve:
                shared_fields = []
            compact_columns, compact_prefixes, empty_columns, compact = _compact_projection(
                headers, rows, formats, delivery_policy, width_chars, bool(policy and policy.force_grid),
                policy.compact_columns if policy else None)
            compact = compact and not monitoring
            # Native views preserve declared fields, including unknown values.
            # Only explicitly supplementary columns may leave a narrow table.
            widths = {i: max(_display_width(value) for value in [headers[i], *(row[i] for row in rows)])
                      for i in range(len(headers))}
            def width(selected):
                """Account for context removal before spending the table's width budget."""
                return sum(widths[index] for index in selected) + 2 * max(0, len(selected) - 1)
            indices = list(range(len(rows)))
            if group_owner:
                # A declared owner denotes one group even when input is ordered
                # by another column. Keep original row indices for disclosures.
                groups = {}
                for i, row in enumerate(rows):
                    key = (("owner", row[host_index]) if row[host_index] not in missing_values
                           and (owner_heading or host_counts[row[host_index]] > 1) else ("row", i))
                    groups.setdefault(key, []).append(i)
                indices = [i for group in groups.values() for i in group]
            for i in indices:
                row = rows[i]
                owner = (row[host_index] if group_owner and row[host_index] not in missing_values
                         and (owner_heading or host_counts[row[host_index]] > 1 or len(rows) == 1) else None)
                context_columns = tuple([*(index for index, _ in shared_fields), *([host_index] if owner else [])])
                available = tuple(index for index in range(len(headers)) if index not in context_columns)
                view_columns = available
                if not preserve and policy and policy.compact_columns and width(available) > width_chars:
                    selected = [index for index in available if index in policy.compact_columns]
                    for index in sorted((index for index in available if index not in selected), key=widths.get):
                        if width([*selected, index]) <= width_chars:
                            selected.append(index)
                    view_columns = tuple(index for index in available if index in selected) or available[:1]
                units.append(Unit(headers=headers, row=row, row_index=i + 1,
                              table_total=len(rows), table_id=table_id, shared_host=owner if group_owner else shared_host,
                              shared_fields=shared_fields,
                              force_grid=bool(policy and policy.force_grid),
                              compact_columns=compact_columns, view_columns=view_columns, compact_prefixes=compact_prefixes,
                              compact_empty_columns=empty_columns, compact=compact,
                              column_tooltips=policy.column_tooltips if policy else (),
                              detail_headers=policy.detail_headers if policy else (),
                              detail_rows=policy.detail_rows[i] if policy and policy.detail_rows else (),
                              table_title=policy.title if policy else "", context_columns=context_columns,
                              detail_members=policy.detail_members if policy else False,
                              nested_tables=policy.nested_tables[i] if policy and policy.nested_tables else ()))
            index = cursor
        flush()
        if table_id == 0 and len(text) <= chunk_size:
            units = [Unit(text="\n".join(source).strip())] if any(line.strip() for line in source) else []
        elif table_id:
            # Small context/fact blocks share a Telegram message, leaving the
            # bounded delivery batch available for the first actual rows.
            packed = []
            for unit in units:
                if (unit.row is None and packed and packed[-1].row is None
                        and len(packed[-1].text) + len(unit.text) + 2 <= chunk_size):
                    packed[-1].text += "\n\n" + unit.text
                else:
                    packed.append(unit)
            units = packed
        reply = cls(
            units=units,
            language=language or response_language(text),
            chunk_size=chunk_size,
            page_rows=getattr(text, "page_size", None) or page_rows,
            width_chars=width_chars,
            cell_max_chars=cell_max_chars,
            formats=formats or default_message_formats(),
            delivery_policy=delivery_policy if delivery_policy is not None else DeliveryPolicy(),
            delivery=getattr(text, "delivery", "page"),
            observation_contexts=getattr(text, "observation_contexts", ()),
            result_refs=tuple(getattr(text, 'result_refs', ())),
            observation_diagnosis=getattr(text, "presentation", {}).get("purpose") in {"diagnosis", "details"}
        )
        offset = getattr(text, 'presentation', {}).get('start_row') or 0
        if offset > reply.total:
            raise ValueError('presentation_start_row_exceeds_selection')
        skipped = 0
        while skipped < offset and reply.position < len(reply.units):
            skipped += reply.weight(reply.units[reply.position])
            reply.position += 1
        return reply

    def selection_delivery(self) -> dict:
        """Expose the committed delivery cursor; interpretation stays with the model."""
        if not self.result_refs or not self.tabular:
            return {}
        return {'result_refs': list(self.result_refs), 'shown': self.shown,
                'total': self.total, 'remaining': self.remaining, 'page_size': self.page_rows}

    @property
    def tabular(self) -> bool:
        """Report whether counts denote table rows rather than text blocks."""
        return any(unit.row is not None for unit in self.units)

    def weight(self, unit: Unit) -> int:
        """Count every displayed table row against the user's requested page size."""
        if not self.tabular:
            return 1
        return int(unit.row is not None)

    @property
    def total(self) -> int:
        return sum(self.weight(unit) for unit in self.units)

    @property
    def shown(self) -> int:
        return sum(self.weight(unit) for unit in self.units[:self.position])

    @property
    def remaining(self) -> int:
        return self.total - self.shown

    @property
    def complete(self) -> bool:
        return (self.position >= len(self.units) and not self.observation_fragments
                and not self.view_fragments and (self.view_mode is not None or not self.has_details))

    @property
    def has_details(self) -> bool:
        """Keep retained values available while compact fields can be expanded."""
        return bool(self.detail_fragments) or (not self.expanded_fields and any(unit.compact or unit.detail_rows or unit.nested_tables for unit in self.units))

    def expand_details(self) -> None:
        """Expand the latest delivered page without changing the row cursor."""
        if self.expanded_fields:
            return
        self.expanded_fields = True
        selected = self.units[self.last_page_start:self.position]
        for unit in selected:
            for table in unit.nested_tables:
                self.detail_fragments.append(table.title)
                self.detail_fragments.extend(render_mobile_table(list(table.headers), [list(row) for row in table.rows],
                    formats=self.formats, chunk_size=self.chunk_size))
        cursor = 0
        while cursor < len(selected):
            unit = selected[cursor]
            end = cursor + 1
            while end < len(selected) and selected[end].table_id == unit.table_id:
                end += 1
            if (unit.compact or unit.detail_rows) and unit.row is not None:
                self.detail_fragments.extend(render_mobile_table(unit.detail_headers or unit.headers,
                    [list(row) for item in selected[cursor:end] for row in item.detail_rows]
                        if unit.detail_rows else [item.row for item in selected[cursor:end] if item.row is not None],
                    formats=self.formats, chunk_size=self.chunk_size))
            cursor = end

    @property
    def large_selection(self) -> bool:
        """Request delivery choice for large retained row sets using external policy."""
        threshold = self.delivery_policy.large_result_rows
        block_threshold = self.delivery_policy.large_result_blocks
        blocks = sum(unit.row is None for unit in self.units)
        return (self.tabular and threshold > 0 and self.total >= threshold) or (
            block_threshold > 0 and blocks >= block_threshold)

    def prepare_observation_updates(self) -> None:
        """Reassess original timestamps after model latency or a user's paging delay."""
        if self.observation_fragments:
            return
        from nerdush.presentation.observations import observation_notes
        current = list(dict.fromkeys(note for source in self.observation_contexts
                       for note in observation_notes(source, self.formats, self.language, diagnosis=self.observation_diagnosis)))
        self.observation_batch_notes = [note for note in current if note not in self.delivered_observation_notes]
        if self.observation_batch_notes:
            self.observation_fragments = prose_blocks(self.formats.join("line", self.observation_batch_notes), self.chunk_size)

    def pages(self, count: int | None) -> list[Page]:
        """Render the next exact N rows (or all); advance only after successful sends."""
        if self.view_mode is not None:
            return self.view_pages(count)
        position, consumed, pages = self.position, 0, []
        while position < len(self.units):
            unit = self.units[position]
            if count is not None and consumed >= count and self.weight(unit):
                break
            if unit.row is None:
                pages.append(Page(unit.text, position + 1))
                consumed += self.weight(unit)
                position += 1
                continue
            end = position
            batch_weight = 0
            while end < len(self.units) and end - position < self.page_rows:
                candidate = self.units[end]
                if candidate.table_id != unit.table_id or candidate.row is None:
                    break
                candidate_weight = self.weight(candidate)
                if (
                    count is not None
                    and candidate_weight
                    and consumed + batch_weight >= count
                ):
                    break
                batch_weight += candidate_weight
                end += 1
            rows = [u.row for u in self.units[position:end]]
            if self.expanded_fields and unit.detail_rows:
                pieces = render_mobile_table(list(unit.detail_headers),
                    [list(row) for item in self.units[position:end] for row in item.detail_rows],
                    formats=self.formats, chunk_size=self.chunk_size)
                for index, piece in enumerate(pieces):
                    pages.append(Page(piece, end if index == len(pieces) - 1 else position))
                consumed += batch_weight
                position = end
                continue
            headers, shared_fields, context = unit.headers, unit.shared_fields, []
            if unit.compact and not self.expanded_fields:
                columns = unit.compact_columns
                prefixes = dict(unit.compact_prefixes)
                if unit.compact_empty_columns:
                    context.append(self.formats.render("tables.omitted_columns",
                        label=self.formats.label("paging.empty_columns", self.language),
                        columns=self.formats.separators["items"].join(headers[index] for index in unit.compact_empty_columns)))
                for index, prefix in unit.compact_prefixes:
                    fence = "`" * (1 + max((len(match.group()) for match in re.finditer(r"`+", prefix)), default=0))
                    context.append(self.formats.render("tables.column_prefix", label=headers[index],
                        prefix_label=self.formats.label("paging.common_prefix", self.language),
                        value=self.formats.render("record.literal", fence=fence, value=prefix)))
                headers = [headers[index] for index in columns]
                rows = [[row[index][len(prefixes[index]):] if index in prefixes and row[index].startswith(prefixes[index]) else row[index]
                         for index in columns] for row in rows]
                shared_fields = []
            context_text = self.formats.join("line", context)
            if len(context_text) + 2 > self.chunk_size // 3:
                pages.extend(Page(part, position) for part in prose_blocks(context_text, self.chunk_size))
                context_text = ""
            formats = self.formats
            if unit.force_grid:
                formats = self.formats.model_copy(deep=True)
                formats.table_rendering.layout = formats.table_rendering.preserved_columns_layout
            pieces = render_table(headers, rows, start=unit.row_index, total=unit.table_total,
                                  width_chars=self.width_chars, chunk_size=max(1, self.chunk_size - len(context_text) - 2),
                                  language=self.language, cell_max_chars=self.cell_max_chars, formats=formats,
                                  shared_host=unit.shared_host, shared_fields=shared_fields,
                                  wrap_headers=self.delivery_policy.compact_table_wrap_headers, compact_grid=not self.expanded_fields)
            for i, piece in enumerate(pieces):
                if context_text:
                    piece = self.formats.join("block", [context_text, piece])
                # A row split across messages is committed only after all its fragments arrive.
                pages.append(Page(piece, end if i == len(pieces) - 1 else position))
            consumed += batch_weight
            position = end
        if pages and any(unit.row is not None for unit in self.units[self.position:position]):
            self.last_page_start = self.position
        return pages

    def switch_view(self, mode: str) -> bool:
        """Replay the last committed range; changing appearance never consumes rows."""
        if mode not in {"table", "blocks"} or self.fragments:
            return False
        if mode == self.view_mode:
            return True
        if self.view_fragments:
            return False
        self.view_mode = mode
        end, start = self.position, self.last_page_start
        self.view_fragments = self.view_pages(None, start=start, stop=end, rows_only=True)
        return True

    def view_pages(self, count: int | None, *, start: int | None = None,
                   stop: int | None = None, rows_only: bool = False) -> list[Page]:
        """Use the same selected fields in native tables and neutral records."""
        from .rich_tables import table_pages, record_pages
        position, consumed, pages = self.position if start is None else start, 0, []
        stop = len(self.units) if stop is None else stop
        last_owner = None
        last_table = None
        while position < stop:
            unit = self.units[position]
            if count is not None and consumed >= count and self.weight(unit):
                break
            if unit.row is None:
                if not rows_only:
                    pages.append(Page(unit.text, position + 1))
                position += 1
                consumed += self.weight(unit)
                continue
            end = position
            while end < stop and end - position < self.page_rows:
                candidate = self.units[end]
                if (candidate.row is None or candidate.table_id != unit.table_id
                        or candidate.shared_host != unit.shared_host or candidate.view_columns != unit.view_columns):
                    break
                if count is not None and consumed + end - position >= count:
                    break
                end += 1
            columns = unit.view_columns or tuple(range(len(unit.headers)))
            headers = [unit.headers[i] for i in columns]
            rows = [[item.row[i] for i in columns] for item in self.units[position:end]]
            context = []
            if unit.context_columns and unit.shared_host and last_owner != unit.shared_host:
                context.append(("heading", unit.shared_host))
            if unit.table_title and (last_table != unit.table_id or last_owner != unit.shared_host):
                context.append(("heading", unit.table_title))
            if last_table != unit.table_id or last_owner != unit.shared_host:
                context.extend(("paragraph", self.formats.render("answers.inline_field", label=unit.headers[i], value=value.replace("<br>", "\n")))
                               for i, value in unit.shared_fields if i in unit.context_columns)
            last_owner, last_table = unit.shared_host, unit.table_id
            if context:
                text = self.formats.join("line", [self.formats.render("tables.group_header", host=value)
                    if kind == "heading" else value for kind, value in context])
                blocks = [{"type": kind, "text": value, **({"size": 4} if kind == "heading" else {})}
                          for kind, value in context]
                # Long common values still obey the transport budget; they are
                # never discarded merely because they moved above the table.
                if len(text) > self.chunk_size:
                    pages.extend(Page(part, position) for part in prose_blocks(text, self.chunk_size))
                else:
                    pages.append(Page(text, position, {"blocks": blocks, "skip_entity_detection": True}))
            if self.view_mode == "blocks":
                records = []
                for item, row in zip(self.units[position:end], rows, strict=True):
                    extra_headers, extra_rows = self.extra_data(item, include_members=False)
                    # Single-record supplementary fields belong inside its card.
                    # Group members retain their own named disclosure rather than
                    # being confused with fields of the aggregate row.
                    if len(extra_rows) == 1:
                        card_headers, card_row = [*headers, *extra_headers], [*row, *extra_rows[0]]
                    else:
                        card_headers, card_row = headers, row
                    records.append((card_headers, card_row))
                pages.extend(Page(text, position, rich) for text, rich in record_pages(
                    records, formats=self.formats, chunk_size=self.chunk_size))
            else:
                hints = {i: self.hint_callback(unit.table_id, column) for i, column in enumerate(columns)
                         if column < len(unit.column_tooltips) and unit.column_tooltips[column]}
                pieces = table_pages(headers, rows, chunk_size=self.chunk_size, header_hints=hints,
                                     column_styles=self.formats.table_rendering.native_columns)
                pages.extend(Page(text, position, rich) for text, rich in pieces)
            if self.rich_available:
                pages.extend(self.extra_pages(position, end, pack=True, grouped_only=self.view_mode == "blocks"))
            if pages:
                pages[-1].end = end
            consumed += end - position
            position = end
        return pages

    def hint_callback(self, table_id: int, column: int) -> str:
        return f"nerdush:page:{self.token}:h{table_id}.{column}"

    def column_hints(self) -> list[tuple[str, str]]:
        """Expose only hints belonging to the latest committed row range."""
        hints, seen = [], set()
        for unit in self.units[self.last_page_start:self.position]:
            for column in unit.view_columns or range(len(unit.headers or ())):
                key = unit.table_id, column
                if key not in seen and column < len(unit.column_tooltips) and unit.column_tooltips[column]:
                    hints.append((unit.headers[column], self.hint_callback(*key)))
                    seen.add(key)
        return hints

    def hint_text(self, table_id: int, column: int) -> str | None:
        # Column descriptions belong to the retained table, including its
        # currently sending header before the atomic row range is committed.
        for unit in self.units:
            if unit.table_id == table_id and column < len(unit.column_tooltips) and unit.column_tooltips[column]:
                return unit.headers[column][:60] + "\n" + unit.column_tooltips[column]
        return None

    def info_text(self) -> str:
        sources = list(dict.fromkeys(str(item["source"]) for item in self.observation_contexts if item.get("source")))
        return self.formats.label("paging.info_text", self.language).format(
            shown=self.shown, total=self.total, source=", ".join(sources) or self.formats.unknown_value)

    def extra_data(self, unit: Unit, *, include_members: bool = True):
        """Return only additional populated fields, excluding values already in context."""
        missing = {"", self.formats.unknown_value, *self.formats.labels["answers.not_reported"].values()}
        hidden = [i for i in range(len(unit.headers or ()))
                  if i not in unit.view_columns and i not in unit.context_columns]
        headers = [unit.headers[i] for i in hidden]
        rows = [[unit.row[i] for i in hidden]] if hidden else []
        if unit.detail_headers and unit.detail_rows and (include_members or not unit.detail_members):
            if not unit.detail_members:
                headers.extend(unit.detail_headers)
                rows = [[*(rows[0] if rows else []), *unit.detail_rows[0]]]
            else:
                # A grouped detail table describes member records, not this row's fields.
                headers, rows = list(unit.detail_headers), [list(row) for row in unit.detail_rows]
        if not rows:
            return [], []
        kept = [i for i in range(len(headers)) if any(row[i] not in missing for row in rows)]
        return [headers[i] for i in kept], [[row[i] for i in kept] for row in rows] if kept else []

    @property
    def has_extras(self) -> bool:
        return any(unit.nested_tables or self.extra_data(unit)[1] for unit in self.units[self.last_page_start:self.position] if unit.row is not None)

    def extra_pages(self, start: int, end: int, *, pack: bool = False, grouped_only: bool = False) -> list[Page]:
        from .rich_tables import disclosure_pages
        pages = []
        for unit in self.units[start:end]:
            if unit.row is None:
                continue
            identity = next((unit.row[i] for i in unit.view_columns if self.formats.column_role(unit.headers[i]) == "identity"),
                            next((unit.row[i] for i in unit.view_columns
                                  if self.formats.column_role(unit.headers[i]) not in {"host", "state", "host_state", "age"}), unit.row[0]))
            identity = " / ".join(dict.fromkeys(value for value in (unit.shared_host, unit.table_title, identity) if value))
            summary = self.formats.label("paging.extra_summary", self.language).format(identity=identity, row=unit.row_index)
            for table in unit.nested_tables:
                for text, rich in disclosure_pages(f"{identity} / {table.title}", list(table.headers),
                                                   [list(row) for row in table.rows], chunk_size=self.chunk_size,
                                                   column_styles=self.formats.table_rendering.native_columns):
                    pages.append(Page(text, start, rich, True))
            datasets = []
            if unit.detail_members and not grouped_only:
                # Parent quantities and child records are different row entities.
                # Preserve hidden parent fields even when a member table exists.
                datasets.append(self.extra_data(unit, include_members=False))
            if not grouped_only or unit.detail_members:
                datasets.append(self.extra_data(unit))
            for headers, rows in datasets:
                if not rows:
                    continue
                for text, rich in disclosure_pages(summary, headers, rows, chunk_size=self.chunk_size,
                                                   column_styles=self.formats.table_rendering.native_columns):
                    pages.append(Page(text, start, rich, True))
        if pack:
            from .rich_tables import pack_disclosures
            return [Page(text, start, rich, True) for text, rich in pack_disclosures(
                (page.text, page.rich_message) for page in pages)]
        return pages

    def reveal_extras(self) -> bool:
        if self.fragments or self.view_fragments:
            return False
        self.view_fragments = self.extra_pages(self.last_page_start, self.position)
        for page in self.view_fragments:
            page.rich_message, page.disclosure = None, False
        return bool(self.view_fragments)

    def notice(self) -> str:
        """Disclose full size and requested-delivery controls without claiming full delivery."""
        _, _, total, shown, remaining, _, _, question = labels(self.language, self.formats)
        noun = self.formats.label("paging.table_rows" if self.tabular else "paging.blocks", self.language)
        if self.large_selection and self.shown == 0:
            return self.formats.render("paging.large_notice",
                found_label=self.formats.label("paging.found", self.language), total=self.total,
                noun=noun, question=self.formats.label("paging.large_question", self.language))
        notice = self.formats.render("paging.notice", total_label=total, total=self.total,
            noun=noun, shown_label=shown, shown=self.shown, remaining_label=remaining,
            remaining=self.remaining, question=question if self.remaining else "")
        return self.formats.join("block", [notice, self.formats.label("paging.details_question", self.language)]) if self.has_details and self.view_mode is None else notice


def continuation_count(text: str, default: int) -> int | None | bool:
    """Recognize only explicit paging replies; unrelated questions remain agent input."""
    value = text.strip().casefold().rstrip(".!?")
    if re.fullmatch(r"(?:(?:покажи|показать|выведи|вывести|show|display|mostrar|mostra|הצג)\s+)?(?:вс[её](?:\s+остальн(?:ое|ые|ые\s+строки))?|остальные|all|everything|todo|todas|tudo|הכל|הכול)", value):
        return None
    if value in {"ещё", "еще", "дальше", "продолжай", "продолжить", "next", "more", "continue", "más", "mas", "mais", "עוד", "המשך"}:
        return default
    match = re.fullmatch(r"(?:(?:покажи|выведи|показать|вывести|show|הצג)\s+)?(?:(?:ещ[её]|следующие|дальше|next|more|más|mas|mais|עוד)\s+)?([1-9]\d*)(?:\s+(?:строк[иу]?|хост(?:ов|а)?|rows?|filas?|linhas?|שורות))?", value)
    return int(match[1]) if match else False

"""Choose compact records or neutral tables using the YAML display policy."""

from __future__ import annotations

import re
from collections.abc import Callable

from nerdush.message_formats import MessageFormats

from .formatting import split_message

_MARKUP = re.compile(
    r"`|\*\*|__|~~|\*(?=\S).+?\*|(?<!\w)_(?=\S).+?_(?!\w)|\[[^]\n]+]\("
)


def deduplicate_columns(headers, rows, formats):
    """Merge identical complete vectors, preserving captions and semantic state fields."""
    if not formats.table_rendering.deduplicate_columns or not rows:
        return headers, rows
    kept, labels, vectors = [], [], []
    for index, header in enumerate(headers):
        vector = tuple(row[index] for row in rows)
        # Equal missing values are not evidence that two properties are the same.
        meaningful = any(value not in {"", formats.unknown_value} for value in vector)
        duplicate = next(
            (
                position
                for position, other in enumerate(vectors)
                if meaningful
                and vector == other
                and (
                    header.casefold() == headers[kept[position]].casefold()
                    or any({header.casefold(), headers[kept[position]].casefold()} <= set(group)
                           for group in formats.table_rendering.equivalent_columns)
                )
            ),
            None,
        )
        if duplicate is None:
            kept.append(index)
            labels.append([header])
            vectors.append(vector)
        elif header not in labels[duplicate]:
            labels[duplicate].append(header)
    separator = formats.table_rendering.column_alias_separator
    return [separator.join(group) for group in labels], [
        [row[index] for index in kept] for row in rows
    ]


def _literal(value: str, formats: MessageFormats) -> str:
    """Protect data that resembles Markdown; ordinary details retain proportional text."""
    if not _MARKUP.search(value):
        return value
    fence = "`" * (
        1 + max((len(m.group()) for m in re.finditer(r"`+", value)), default=0)
    )
    return formats.render("record.literal", fence=fence, value=value)


def _fragments(
    title: str,
    fields: list[tuple[str | None, str]],
    formats: MessageFormats,
    chunk_size: int,
) -> list[str]:
    """Repeat a short identity header when complete details exceed Telegram's limit."""
    pages, pending = [], title
    for label, value in fields:
        key = "record.details" if label is None else "record.field"
        prefix = formats.render(key, label=label, value="")
        for line in value.replace("<br>", "\n").splitlines() or [""]:
            fence = "`" * (
                1 + max((len(m.group()) for m in re.finditer(r"`+", line)), default=0)
            )
            literal_overhead = (
                len(formats.render("record.literal", fence=fence, value=""))
                if _MARKUP.search(line)
                else 0
            )
            budget = max(
                1, chunk_size - len(title) - len(prefix) - literal_overhead - 1
            )
            for part in split_message(line, budget):
                rendered = formats.render(
                    key, label=label, value=_literal(part, formats)
                )
                if len(pending) + 1 + len(rendered) > chunk_size and pending != title:
                    pages.append(pending)
                    pending = title
                pending = formats.separators["line"].join((pending, rendered))
    pages.append(pending)
    return pages


def render_mobile_table(
    headers: list[str],
    rows: list[list[str]],
    *,
    formats: MessageFormats,
    chunk_size: int,
    preserve_columns: bool = False,
) -> list[str]:
    """Normalize raw model tables and bot-generated tables at the delivery boundary."""
    roles = [formats.column_role(header) for header in headers]
    state_index = next(
        (i for i, role in enumerate(roles) if role in {"state", "host_state"}), None
    )
    host_index = next((i for i, role in enumerate(roles) if role == "host"), None)
    age_index = next((i for i, role in enumerate(roles) if role == "age"), None)
    service_index = next((i for i, role in enumerate(roles) if role == "service"), None)
    details_index = next((i for i, role in enumerate(roles) if role == "details"), None)
    monitoring = (
        state_index is not None and host_index is not None and details_index is not None
    )
    identity_index = (
        host_index
        if host_index is not None
        else next((i for i, role in enumerate(roles) if role == "identity"), None)
    )
    if identity_index is None:
        identity_index = next(
            (
                i
                for i, role in enumerate(roles)
                if role not in {"state", "host_state", "age"}
            ),
            None,
        )
    host_state = (state_index is not None and roles[state_index] == "host_state") or (
        host_index is not None and details_index is None and "service" not in roles
    )
    rendered_rows = []
    for row in rows:
        icon = (
            formats.state_icon(row[state_index], host_state=host_state)
            if state_index is not None
            else None
        )
        state = icon or (row[state_index] if state_index is not None else "")
        age = row[age_index] if age_index is not None else ""
        identity = (
            row[identity_index] if identity_index is not None else formats.unknown_value
        )
        if not identity:
            identity = formats.unknown_value
        if identity_index is not None and roles[identity_index] not in {
            "host",
            "identity",
        }:
            identity = formats.render(
                "record.named_identity", label=headers[identity_index], value=identity
            )
        if monitoring:
            title_key = (
                "monitoring.title"
                if age and age != formats.unknown_value
                else "monitoring.title_without_age"
            )
            title = formats.render(
                title_key,
                state=state,
                host=_literal(identity, formats),
                age=_literal(age, formats),
            )
        else:
            title = formats.render(
                "record.literal_title" if _MARKUP.search(identity) else "record.title",
                identity=_literal(identity, formats),
                state=formats.render("record.state_prefix", state=state)
                if state
                else "",
                age=formats.render("record.age_suffix", age=_literal(age, formats))
                if age and age != formats.unknown_value
                else "",
            )
        fields = []
        for i, value in enumerate(row):
            if i in {identity_index, state_index, age_index}:
                continue
            if monitoring and roles[i] == "service" and not preserve_columns:
                continue
            if (
                monitoring
                and roles[i] == "details"
                and formats.monitoring.include_service
                and not preserve_columns
                and service_index is not None
            ):
                service = row[service_index]
                if service and service != formats.unknown_value:
                    value = formats.render(
                        "monitoring.service_details", service=service, output=value
                    )
            fields.append(
                (
                    None if roles[i] == "details" else headers[i],
                    value or formats.unknown_value,
                )
            )
        rendered_rows.extend(_fragments(title, fields, formats, chunk_size))
    # Pack short records together, keeping row-aware next-N/all semantics in PendingReply.
    pages, pending = [], ""
    for record in rendered_rows:
        if pending and len(pending) + 2 + len(record) > chunk_size:
            pages.append(pending)
            pending = ""
        pending = (
            formats.separators["block"].join((pending, record)) if pending else record
        )
    if pending:
        pages.append(pending)
    return pages


def render_adaptive_table(
    headers: list[str],
    rows: list[list[str]],
    *,
    formats: MessageFormats,
    chunk_size: int,
    language: str,
    total: int,
    shared_host: str | None,
    shared_fields: list[tuple[int, str]],
    grid: Callable[[list[str], list[list[str]], int, int], list[str]],
) -> list[str]:
    """Use detail records for problems, neutral grouped tables for healthy service checks."""
    roles = [formats.column_role(header) for header in headers]
    state_index = next(
        (i for i, role in enumerate(roles) if role in {"state", "host_state"}), None
    )
    host_index = next((i for i, role in enumerate(roles) if role == "host"), None)
    service_index = next((i for i, role in enumerate(roles) if role == "service"), None)
    details_index = next((i for i, role in enumerate(roles) if role == "details"), None)
    monitoring = (
        state_index is not None and host_index is not None and details_index is not None
    )
    host_state = (state_index is not None and roles[state_index] == "host_state") or (
        host_index is not None and details_index is None and service_index is None
    )
    ok = [
        state_index is not None
        and formats.state_icon(row[state_index], host_state=host_state)
        == formats.monitoring.icons["ok"]
        for row in rows
    ]

    def neutral_table(batch: list[list[str]], offset: int, healthy: bool) -> list[str]:
        """Omit repeated host/state cells, retaining all meaningful check identities and details."""
        columns = list(range(len(headers)))
        prefix = []
        if host_index is not None and shared_host is not None:
            prefix.append(
                formats.render(
                    "tables.group_header", host=_literal(shared_host, formats)
                )
            )
            columns.remove(host_index)
        if healthy and state_index is not None:
            columns.remove(state_index)
            prefix.append(
                formats.render(
                    "tables.ok_summary",
                    label=formats.label("tables.ok_label", language),
                    count=len(batch),
                )
            )
        if not monitoring:
            anchor = next(
                (i for i in columns if roles[i] == "identity"),
                columns[0] if columns else None,
            )
            for index, value in shared_fields:
                line = formats.render(
                    "tables.context_field",
                    label=_literal(headers[index], formats),
                    value=_literal(value, formats),
                )
                # Keep an identity column and bound context overhead for every page.
                if (
                    index != anchor
                    and len(columns) > 1
                    and len(formats.separators["line"].join([*prefix, line]))
                    < chunk_size // 3
                ):
                    prefix.append(line)
                    columns.remove(index)
        if service_index is not None and all(
            not row[service_index] or row[service_index] == formats.unknown_value
            for row in batch
        ):
            columns.remove(service_index)
        for index in list(columns):
            if roles[index] == "age" and all(
                not row[index] or row[index] == formats.unknown_value for row in batch
            ):
                columns.remove(index)
        if not columns:
            return [formats.separators["line"].join(prefix)]
        if healthy:
            order = formats.table_rendering.healthy_column_order
            columns.sort(
                key=lambda index: (
                    order.index(roles[index]) if roles[index] in order else len(order)
                )
            )
        projected = [[row[index] for index in columns] for row in batch]
        if state_index is not None and state_index in columns:
            position = columns.index(state_index)
            for row in projected:
                row[position] = (
                    formats.state_icon(row[position], host_state=host_state)
                    or row[position]
                )
        heading = formats.separators["line"].join(prefix)
        pages = grid(
            [
                formats.monitoring.state_marker
                if index == state_index
                else headers[index]
                for index in columns
            ],
            projected,
            offset,
            max(1, chunk_size - len(heading) - 2),
        )
        if heading and pages:
            pages[0] = formats.separators["block"].join((heading, pages[0]))
        return pages

    if not monitoring:
        if len(headers) <= formats.table_rendering.grid_max_columns or (
            formats.table_rendering.multirow_grid and total > 1
        ):
            return neutral_table(rows, 0, all(ok) and bool(rows))
        return render_mobile_table(
            headers, rows, formats=formats, chunk_size=chunk_size
        )
    # Preserve source row order. Different evidence groups never reorder paging units.
    pages, start = [], 0
    while start < len(rows):
        has_check = service_index is not None and any(
            row[service_index] not in {"", formats.unknown_value} for row in rows
        )
        healthy = ok[start] and (total > 1 or has_check)
        end = start + 1
        while end < len(rows) and (ok[end] and (total > 1 or has_check)) == healthy:
            end += 1
        batch = rows[start:end]
        if healthy:
            pages.extend(neutral_table(batch, start, True))
        else:
            pages.extend(
                render_mobile_table(
                    headers, batch, formats=formats, chunk_size=chunk_size
                )
            )
        start = end
    return pages

"""Lossless native Telegram tables, with a literal table for older Bot API servers."""
from __future__ import annotations

import re
import logging
from itertools import zip_longest

logger = logging.getLogger(__name__)

def record_pages(records, *, chunk_size, formats):
    """Give every retained record an explicit card and every field a real paragraph.

    Newlines in rich-message HTML are whitespace, not paragraph boundaries.
    Reuse the bounded record formatter for fallback text and its literal escaping,
    then encode the boundaries as native blocks instead of relying on HTML layout.
    """
    import json
    from .formatting import markdown_to_plain_text
    from .table_layout import render_mobile_table

    def fragments():
        """Bound both text length and native block count, repeating only the record title."""
        for headers, row in records:
            row = [value.replace("<br>", "\n") for value in row]
            for text in render_mobile_table(headers, [row], formats=formats, chunk_size=chunk_size, preserve_columns=True):
                lines = [line for line in text.splitlines() if line.strip()]
                for start in range(1, max(2, len(lines)), 350):
                    selected = [lines[0], *lines[start:start + 350]]
                    yield formats.join("line", selected), [markdown_to_plain_text(line, formats) for line in selected]

    texts, blocks, size, weight = [], [], 0, 0
    for text, lines in fragments():
        paragraphs = [{"type": "paragraph", "text": [{"type": "bold", "text": lines[0]}]},
                      *({"type": "paragraph", "text": line} for line in lines[1:])]
        card = {"type": "blockquote", "blocks": paragraphs}
        cost = len(json.dumps(card, ensure_ascii=False).encode("utf-8"))
        if blocks and (size + cost > 24000 or weight + len(paragraphs) + 1 > 400
                       or sum(map(len, texts)) + len(text) + 2 * len(texts) > chunk_size):
            yield formats.join("block", texts), {"blocks": blocks, "skip_entity_detection": True}
            texts, blocks, size, weight = [], [], 0, 0
        texts.append(text)
        blocks.append(card)
        size += cost
        weight += len(paragraphs) + 1
    if blocks:
        yield formats.join("block", texts), {"blocks": blocks, "skip_entity_detection": True}


def table_pages(headers: list[str], rows: list[list[str]], *, chunk_size: int, header_hints: dict[int, str] | None = None,
                column_styles=None) -> list[tuple[str, dict]]:
    """Bound text before transport; split long cells without ellipses or losing suffixes.

    Rich messages allow 20 columns and 32768 UTF-8 characters. The existing
    conservative transport budget is separate from that API limit. Each fragment
    repeats its column labels. YAML aliases change display copies only; a column
    with any unmapped value keeps all its original values.
    The caller commits the row range only after every fragment is delivered.
    """
    headers, rows = list(headers), [list(row) for row in rows]
    for index, header in enumerate(headers):
        style = (column_styles or {}).get(header)
        if style is None:
            continue
        aliases = style.value_aliases
        if aliases and any(index >= len(row) or row[index] not in aliases for row in rows):
            continue
        headers[index] = style.label or header
        if aliases:
            for row in rows:
                row[index] = aliases[row[index]]
    pages = []
    transport_rows = 0
    for left in range(0, len(headers), 20):
        captions = headers[left:left + 20]
        selected = [[value.replace("<br>", "\n") for value in row[left:left + 20]] for row in rows]
        # Leave room for captions, delimiters and fenced fallback tables.
        overhead = sum(len(value) for value in captions) + len(captions) * 9 + 32
        budget = min(7000, max(1, chunk_size - overhead))
        cell_budget = max(1, (budget - len(captions) * 3 - 1) // max(1, len(captions)))

        def chunks(value):
            pieces = []
            while len(value) > cell_budget:
                boundary = value.rfind(" ", 0, cell_budget)
                boundary = boundary + 1 if boundary >= cell_budget // 2 else cell_budget
                pieces.append(value[:boundary])
                value = value[boundary:]
            return [*pieces, value]
        pending, size = [], 0

        def flush():
            nonlocal pending, size, transport_rows
            if not pending:
                return
            def cell(value, header=False, column=0):
                text = value
                callback = (header_hints or {}).get(left + column) if header else None
                if callback:
                    text = [value, " ", {"type": "button", "button": {
                        "text": "ⓘ", "style": "link", "callback_data": callback}}]
                result = {"text": text, "align": "left", "valign": "top"}
                if header:
                    result["is_header"] = True
                return result
            block = {"type": "table", "cells": [[cell(value, True, column) for column, value in enumerate(captions)],
                *[[cell(value) for value in row] for row in pending]],
                "is_striped": True, "is_compact": True}
            # Literal fenced tables preserve the chosen mode on older API servers.
            lines = [" | ".join(captions), " | ".join("---" for _ in captions),
                     *(" | ".join(value.replace("\n", "<br>") for value in row) for row in pending)]
            payload = "\n".join(lines)
            fence = "`" * max(3, 1 + max((len(part) for part in re.findall(r"`+", payload)), default=0))
            pages.append((f"{fence}text\n{payload}\n{fence}",
                          {"blocks": [block], "skip_entity_detection": True}))
            transport_rows += len(pending)
            pending, size = [], 0

        for row in selected:
            # A long cell need not use the same quota as short neighboring
            # cells. Keep a complete logical row whenever the message allows it.
            row_size = sum(len(value.replace("\n", "<br>")) for value in row) + len(row) * 3 + 1
            fragments = (row,) if row_size <= budget else zip_longest(*(chunks(value) for value in row), fillvalue="")
            for fragment in fragments:
                length = sum(len(value.replace("\n", "<br>")) for value in fragment) + len(fragment) * 3 + 1
                if size + length > budget or len(pending) >= 50:
                    flush()
                pending.append(fragment)
                size += length
        flush()
    logger.info("TELEGRAM_TABLE logical_rows=%s transport_rows=%s columns=%s fragments=%s",
                len(rows), transport_rows, len(headers), len(pages))
    return pages


def disclosure_pages(summary: str, headers: list[str], rows: list[list[str]], *, chunk_size: int, column_styles=None):
    """Wrap complete retained data in native details; compatibility text stays complete."""
    summary = summary[:120]
    for text, rich in table_pages(headers, rows, chunk_size=max(200, chunk_size - len(summary) - 24),
                                 column_styles=column_styles):
        yield summary + "\n" + text, {
            "blocks": [{"type": "details", "summary": summary, "blocks": rich["blocks"]}],
            "skip_entity_detection": True}


def pack_disclosures(pages, *, byte_budget=24000, block_budget=400):
    """Pack small disclosure sections; preserve bounded native messages and order."""
    import json
    texts, blocks, size, count = [], [], 0, 0
    for text, rich in pages:
        section = rich['blocks'][0]
        cost = len(json.dumps(section, ensure_ascii=False).encode('utf-8'))
        nested = section['blocks']
        weight = 1 + sum(1 + len(block.get('cells', ())) for block in nested)
        if blocks and (size + cost > byte_budget or count + weight > block_budget):
            yield '\n\n'.join(texts), {'blocks': blocks, 'skip_entity_detection': True}
            texts, blocks, size, count = [], [], 0, 0
        texts.append(text)
        blocks.append(section)
        size += cost
        count += weight
    if blocks:
        yield '\n\n'.join(texts), {'blocks': blocks, 'skip_entity_detection': True}

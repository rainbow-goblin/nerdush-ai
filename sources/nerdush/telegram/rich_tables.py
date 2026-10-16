"""Lossless native Telegram tables, with a literal table for older Bot API servers."""
from __future__ import annotations

import re
from itertools import zip_longest


def table_pages(headers: list[str], rows: list[list[str]], *, chunk_size: int) -> list[tuple[str, dict]]:
    """Bound text before transport; split long cells without ellipses or losing suffixes.

    Rich messages allow 20 columns and 32768 UTF-8 bytes. A conservative character
    budget also bounds four-byte Unicode. Each fragment repeats its column labels.
    The caller commits the row range only after every fragment is delivered.
    """
    pages = []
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
            nonlocal pending, size
            if not pending:
                return
            def cell(value, header=False):
                result = {"text": value, "align": "left", "valign": "top"}
                if header:
                    result["is_header"] = True
                return result
            block = {"type": "table", "cells": [[cell(value, True) for value in captions],
                *[[cell(value) for value in row] for row in pending]],
                "is_striped": True, "is_compact": True}
            # Literal fenced tables preserve the chosen mode on older API servers.
            lines = [" | ".join(captions), " | ".join("---" for _ in captions),
                     *(" | ".join(value.replace("\n", "<br>") for value in row) for row in pending)]
            payload = "\n".join(lines)
            fence = "`" * max(3, 1 + max((len(part) for part in re.findall(r"`+", payload)), default=0))
            pages.append((f"{fence}text\n{payload}\n{fence}",
                          {"blocks": [block], "skip_entity_detection": True}))
            pending, size = [], 0

        for row in selected:
            for fragment in zip_longest(*(chunks(value) for value in row), fillvalue=""):
                length = sum(len(value.replace("\n", "<br>")) for value in fragment) + len(fragment) * 3 + 1
                if size + length > budget:
                    flush()
                pending.append(fragment)
                size += length
        flush()
    return pages

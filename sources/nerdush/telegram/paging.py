"""Retain presentation rows and deliver requested ranges without querying evidence again."""
from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass, field
from time import monotonic
from uuid import uuid4

from .formatting import markdown_to_plain_text, split_message


def table_cells(line: str) -> list[str] | None:
    """Parse escaped pipes and preserve empty table cells."""
    line = line.strip()
    if not (line.startswith("|") and line.endswith("|")):
        return None
    return [value.strip().replace(r"\|", "|") for value in re.split(r"(?<!\\)\|", line[1:-1])]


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


_LABELS = {
    "ru": ("Строки", "из", "Всего", "Показано", "Осталось", "Следующие", "Всё", "Вывести всё или сколько ещё строк? Например: «ещё 25»."),
    "en": ("Rows", "of", "Total", "Shown", "Remaining", "Next", "All", "Show all or how many more rows? For example: 'next 25'."),
    "he": ("שורות", "מתוך", "סה״כ", "הוצגו", "נותרו", "הבאות", "הכול", "להציג הכול או כמה שורות נוספות? למשל: עוד 25."),
    "es": ("Filas", "de", "Total", "Mostradas", "Restantes", "Siguientes", "Todas", "¿Mostrar todas o cuántas filas más? Por ejemplo: más 25."),
    "pt": ("Linhas", "de", "Total", "Exibidas", "Restantes", "Próximas", "Todas", "Mostrar tudo ou quantas linhas mais? Por exemplo: mais 25."),
}


def labels(language: str) -> tuple[str, ...]:
    """Return the existing supported delivery-language labels."""
    return _LABELS.get(language, _LABELS["en"])


def render_table(headers: list[str], rows: list[list[str]], *, start: int, total: int,
                 width_chars: int, chunk_size: int, language: str) -> list[str]:
    """Wrap every cell in a bounded monospace grid; repeat headers on continuation."""
    headers = [markdown_to_plain_text(value).strip() for value in headers]
    rows = [[markdown_to_plain_text(value).strip() for value in row] for row in rows]
    widths = [max(len(headers[c]), *(len(row[c]) for row in rows), 1) for c in range(len(headers))]
    available = max(len(widths), width_chars - 2 * (len(widths) - 1))
    while sum(widths) > available:
        c = max(range(len(widths)), key=widths.__getitem__)
        widths[c] -= 1
    def wrapped(values: list[str]) -> list[str]:
        parts = [textwrap.wrap(value or "—", width=widths[c], replace_whitespace=False,
                               drop_whitespace=False) or [""] for c, value in enumerate(values)]
        return ["  ".join((part[i] if i < len(part) else "").ljust(widths[c])
                          for c, part in enumerate(parts)).rstrip()
                for i in range(max(map(len, parts)))]
    heading = wrapped(headers) + ["  ".join("-" * width for width in widths)]
    body = [line for row in rows for line in wrapped(row)]
    name, of, *_ = labels(language)
    caption = f"> {name} {start}–{start + len(rows) - 1} {of} {total}"
    prefix = caption + "\n\n```text\n" + "\n".join(heading) + "\n"
    # Keep every code fence balanced, including a single exceptionally long row.
    budget = max(1, chunk_size - len(prefix) - len("\n```"))
    pieces, lines, used = [], [], 0
    for line in body:
        if lines and used + len(line) + 1 > budget:
            pieces.append(prefix + "\n".join(lines) + "\n```")
            lines, used = [], 0
        lines.append(line)
        used += len(line) + 1
    if lines:
        pieces.append(prefix + "\n".join(lines) + "\n```")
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
            if match and match[1][0] == fence[0][0]:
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


@dataclass(slots=True)
class Page:
    """A sendable fragment and the cursor to commit after successful delivery."""
    text: str
    end: int


@dataclass(slots=True)
class PendingReply:
    """A bounded-lifetime copy of already-rendered answer content for one conversation."""
    units: list[Unit]
    language: str
    chunk_size: int
    page_rows: int
    width_chars: int
    token: str = field(default_factory=lambda: uuid4().hex[:16])
    position: int = 0
    created: float = field(default_factory=monotonic)
    expires: float = 0
    request_id: str | None = None
    message_ids: list[int] = field(default_factory=list)

    @classmethod
    def parse(cls, text: str, *, chunk_size: int, page_rows: int, width_chars: int,
              language: str | None = None) -> PendingReply:
        """Parse all Markdown tables and preserve surrounding prose in source order."""
        source, units, prose, index, table_id = text.splitlines(), [], [], 0, 0
        def flush() -> None:
            value = "\n".join(prose).strip()
            # Blank-delimited records remain together unless transport size requires splitting.
            units.extend(Unit(text=part) for part in prose_blocks(value, chunk_size))
            prose.clear()
        fenced = False
        while index < len(source):
            line = source[index]
            if line.strip().startswith("```"):
                fenced = not fenced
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
            units.extend(Unit(headers=headers, row=row, row_index=i + 1,
                              table_total=len(rows), table_id=table_id)
                         for i, row in enumerate(rows))
            index = cursor
        flush()
        if table_id == 0 and len(text) <= chunk_size:
            units = [Unit(text=text.strip())]
        return cls(units, language or response_language(text), chunk_size, page_rows, width_chars)

    @property
    def tabular(self) -> bool:
        """Report whether counts denote table rows rather than text blocks."""
        return any(unit.row is not None for unit in self.units)

    def weight(self, unit: Unit) -> int:
        """Count every table row once; surrounding prose does not inflate row counts."""
        return int(unit.row is not None) if self.tabular else 1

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
        return self.position >= len(self.units)

    def pages(self, count: int | None) -> list[Page]:
        """Render the next exact N rows (or all); advance only after successful sends."""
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
            while end < len(self.units) and end - position < self.page_rows:
                candidate = self.units[end]
                if candidate.table_id != unit.table_id or candidate.row is None:
                    break
                if count is not None and consumed + end - position >= count:
                    break
                end += 1
            rows = [u.row for u in self.units[position:end]]
            pieces = render_table(unit.headers, rows, start=unit.row_index, total=unit.table_total,
                                  width_chars=self.width_chars, chunk_size=self.chunk_size,
                                  language=self.language)
            for i, piece in enumerate(pieces):
                # A row split across messages is committed only after all its fragments arrive.
                pages.append(Page(piece, end if i == len(pieces) - 1 else position))
            consumed += end - position
            position = end
        return pages

    def notice(self) -> str:
        """Disclose full size and requested-delivery controls without claiming full delivery."""
        _, _, total, shown, remaining, _, _, question = labels(self.language)
        noun = {"ru": "строк таблиц" if self.tabular else "блоков", "en": "table rows" if self.tabular else "blocks"}.get(self.language, "")
        return f"{total}: {self.total} {noun}. {shown}: {self.shown}. {remaining}: {self.remaining}.\n{question}"


def continuation_count(text: str, default: int) -> int | None | bool:
    """Recognize only explicit paging replies; unrelated questions remain agent input."""
    value = text.strip().casefold().rstrip(".!?")
    if re.fullmatch(r"(?:(?:покажи|показать|выведи|вывести|show|display|mostrar|mostra|הצג)\s+)?(?:вс[её](?:\s+остальн(?:ое|ые|ые\s+строки))?|остальные|all|everything|todo|todas|tudo|הכל|הכול)", value):
        return None
    if value in {"ещё", "еще", "дальше", "продолжай", "продолжить", "next", "more", "continue", "más", "mas", "mais", "עוד", "המשך"}:
        return default
    match = re.fullmatch(r"(?:(?:покажи|выведи|показать|вывести|show|הצג)\s+)?(?:(?:ещ[её]|следующие|дальше|next|more|más|mas|mais|עוד)\s+)?([1-9]\d*)(?:\s+(?:строк[иу]?|хост(?:ов|а)?|rows?|filas?|linhas?|שורות))?", value)
    return int(match[1]) if match else False

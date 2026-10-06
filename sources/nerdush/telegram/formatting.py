from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(?:\s*[\w.+-]+)?\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_ORDERED_LIST_RE = re.compile(r"^(\s*)(\d+)[.)]\s+(.+)$")
_BULLET_LIST_RE = re.compile(r"^(\s*)(?:[-+*•]|\.)\s+(.+)$")
_LINK_RE = re.compile(r"\[([^]\n]+)]\(([^\s)]+)\)")
_INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")


# Split message.
def split_message(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        boundary = remaining.rfind("\n", 0, limit + 1)
        if boundary < limit // 2:
            boundary = remaining.rfind(" ", 0, limit + 1)
        if boundary < limit // 2:
            boundary = limit
        chunks.append(remaining[:boundary].rstrip())
        remaining = remaining[boundary:].lstrip()
    return chunks


def markdown_to_telegram_html(text: str) -> str:
    """Render the safe Markdown subset used by model replies as Telegram HTML.

    Telegram's Markdown dialect is not CommonMark-compatible.  Rendering a small,
    explicit subset to HTML keeps ordinary model output readable while escaping
    every raw HTML character before it reaches Telegram.
    """
    rendered: list[str] = []
    code_lines: list[str] = []
    fence: str | None = None
    quote_lines: list[str] = []

    def flush_quote():
        """Render contiguous quoted lines as one Telegram entity."""
        if quote_lines:
            rendered.append("<blockquote>" + "\n".join(quote_lines) + "</blockquote>")
            quote_lines.clear()

    for line in text.splitlines():
        quote = re.match(r"^\s{0,3}>\s?(.*)$", line) if fence is None else None
        if quote:
            quote_lines.append(_render_inline(quote.group(1)))
            continue
        flush_quote()
        fence_match = _FENCE_RE.match(line)
        if fence is not None:
            if (fence_match and fence_match.group(1)[0] == fence[0]
                    and len(fence_match.group(1)) >= len(fence)
                    and not line.strip()[len(fence_match.group(1)):]):
                rendered.append(_render_code_block(code_lines))
                code_lines = []
                fence = None
            else:
                code_lines.append(line)
            continue

        if fence_match:
            fence = fence_match.group(1)
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            rendered.append(f"<b>{_render_inline(heading.group(1))}</b>")
            continue

        ordered = _ORDERED_LIST_RE.match(line)
        if ordered:
            indent, number, content = ordered.groups()
            rendered.append(
                f"{_list_indent(indent)}{number}. {_render_list_item(content)}"
            )
            continue

        bullet = _BULLET_LIST_RE.match(line)
        if bullet:
            indent, content = bullet.groups()
            rendered.append(
                f"{_list_indent(indent)}• {_render_list_item(content)}"
            )
            continue

        if re.fullmatch(r"\s{0,3}(?:-{3,}|_{3,}|\*{3,})\s*", line):
            rendered.append("—")
            continue

        quote = re.match(r"^\s{0,3}>\s?(.*)$", line)
        if quote:
            rendered.append(f"<blockquote>{_render_inline(quote.group(1))}</blockquote>")
            continue

        rendered.append(_render_inline(line))

    flush_quote()
    if fence is not None:
        rendered.append(_render_code_block(code_lines))

    return "\n".join(rendered)


def markdown_to_plain_text(text: str) -> str:
    """Remove Markdown markers for the last-resort Telegram fallback.

    The HTML renderer already normalizes headings, lists, quotes, and code while
    escaping untrusted input.  Parsing that result back to text is safer and
    more readable than exposing the model's raw Markdown when Telegram rejects
    an entity.
    """
    parser = _TelegramHTMLTextExtractor()
    parser.feed(markdown_to_telegram_html(text))
    parser.close()
    return parser.text


class _TelegramHTMLTextExtractor(HTMLParser):
    # Initialize _TelegramHTMLTextExtractor from the supplied settings and collaborators.
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    # Handle data.
    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    # Produce text for Telegram presentation and delivery.
    @property
    def text(self) -> str:
        return "".join(self._parts)


# Render code block for the response surface.
def _render_code_block(lines: list[str]) -> str:
    return f"<pre><code>{html.escape(chr(10).join(lines))}</code></pre>"


# List indent.
def _list_indent(indent: str) -> str:
    return "  " * min(3, len(indent.expandtabs(2)) // 2)


# Render list item for the response surface.
def _render_list_item(text: str) -> str:
    task = re.match(r"^\[([ xX])]\s+(.*)$", text)
    if task:
        marker = "☑" if task.group(1).lower() == "x" else "☐"
        return f"{marker} {_render_inline(task.group(2))}"
    return _render_inline(text)


# Render inline for the response surface.
def _render_inline(text: str) -> str:
    rendered: list[str] = []
    cursor = 0
    for match in _INLINE_CODE_RE.finditer(text):
        rendered.append(_render_links_and_emphasis(text[cursor : match.start()]))
        rendered.append(f"<code>{html.escape(match.group(2))}</code>")
        cursor = match.end()
    rendered.append(_render_links_and_emphasis(text[cursor:]))
    return "".join(rendered)


# Render links and emphasis for the response surface.
def _render_links_and_emphasis(text: str) -> str:
    rendered: list[str] = []
    cursor = 0
    for match in _LINK_RE.finditer(text):
        rendered.append(_render_emphasis(text[cursor : match.start()]))
        label, url = match.groups()
        if _safe_link(url):
            rendered.append(
                f'<a href="{html.escape(url, quote=True)}">'
                f"{_render_emphasis(label)}</a>"
            )
        else:
            rendered.append(_render_emphasis(match.group(0)))
        cursor = match.end()
    rendered.append(_render_emphasis(text[cursor:]))
    return "".join(rendered)


# Check safe link for Telegram presentation and delivery.
def _safe_link(url: str) -> bool:
    return urlsplit(url).scheme.lower() in {"http", "https", "mailto", "tg"}


# Render emphasis for the response surface.
def _render_emphasis(text: str) -> str:
    # Some providers escape CommonMark emphasis even though Telegram receives
    # an HTML projection. Normalize only emphasis punctuation outside code so
    # users never see literal ``\*\*`` markers.
    text = re.sub(r"\\([*_~])", r"\1", text)
    value = html.escape(text)
    value = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", value)
    value = re.sub(r"__(?=\S)(.+?)(?<=\S)__", r"<b>\1</b>", value)
    value = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<s>\1</s>", value)
    value = re.sub(
        r"(?<!\*)\*(?=\S)(.+?)(?<=\S)\*(?!\*)",
        r"<i>\1</i>",
        value,
    )
    value = re.sub(
        r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)",
        r"<i>\1</i>",
        value,
    )
    return value

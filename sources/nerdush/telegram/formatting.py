from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from nerdush.message_formats import MessageFormats, default_message_formats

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


def markdown_to_telegram_html(text: str, formats: MessageFormats | None = None) -> str:
    """Render the safe Markdown subset used by model replies as Telegram HTML.

    Telegram's Markdown dialect is not CommonMark-compatible.  Rendering a small,
    explicit subset to HTML keeps ordinary model output readable while escaping
    every raw HTML character before it reaches Telegram.
    """
    formats = formats or default_message_formats()
    rendered: list[str] = []
    code_lines: list[str] = []
    fence: str | None = None
    quote_lines: list[str] = []

    def flush_quote():
        """Render contiguous quoted lines as one Telegram entity."""
        if quote_lines:
            rendered.append(
                formats.render(
                    "html.blockquote", text=formats.join("line", quote_lines)
                )
            )
            quote_lines.clear()

    for line in text.splitlines():
        quote = re.match(r"^\s{0,3}>\s?(.*)$", line) if fence is None else None
        if quote:
            quote_lines.append(_render_inline(quote.group(1), formats))
            continue
        flush_quote()
        fence_match = _FENCE_RE.match(line)
        if fence is not None:
            if (
                fence_match
                and fence_match.group(1)[0] == fence[0]
                and len(fence_match.group(1)) >= len(fence)
                and not line.strip()[len(fence_match.group(1)) :]
            ):
                rendered.append(_render_code_block(code_lines, formats))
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
            rendered.append(
                formats.render(
                    "html.heading", text=_render_inline(heading.group(1), formats)
                )
            )
            continue

        ordered = _ORDERED_LIST_RE.match(line)
        if ordered:
            indent, number, content = ordered.groups()
            rendered.append(
                formats.render(
                    "html.ordered_item",
                    indent=_list_indent(indent, formats),
                    number=number,
                    text=_render_list_item(content, formats),
                )
            )
            continue

        bullet = _BULLET_LIST_RE.match(line)
        if bullet:
            indent, content = bullet.groups()
            rendered.append(
                formats.render(
                    "html.bullet_item",
                    indent=_list_indent(indent, formats),
                    text=_render_list_item(content, formats),
                )
            )
            continue

        if re.fullmatch(r"\s{0,3}(?:-{3,}|_{3,}|\*{3,})\s*", line):
            rendered.append(formats.render("html.rule"))
            continue

        quote = re.match(r"^\s{0,3}>\s?(.*)$", line)
        if quote:
            rendered.append(
                formats.render(
                    "html.blockquote", text=_render_inline(quote.group(1), formats)
                )
            )
            continue

        rendered.append(_render_inline(line, formats))

    flush_quote()
    if fence is not None:
        rendered.append(_render_code_block(code_lines, formats))

    return formats.join("line", rendered)


def markdown_to_plain_text(text: str, formats: MessageFormats | None = None) -> str:
    """Remove Markdown markers for the last-resort Telegram fallback.

    The HTML renderer already normalizes headings, lists, quotes, and code while
    escaping untrusted input.  Parsing that result back to text is safer and
    more readable than exposing the model's raw Markdown when Telegram rejects
    an entity.
    """
    parser = _TelegramHTMLTextExtractor()
    parser.feed(markdown_to_telegram_html(text, formats))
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
def _render_code_block(lines: list[str], formats: MessageFormats) -> str:
    return formats.render(
        "html.code_block", text=html.escape(formats.join("line", lines))
    )


# List indent.
def _list_indent(indent: str, formats: MessageFormats) -> str:
    return formats.separators["list_indent"] * min(3, len(indent.expandtabs(2)) // 2)


# Render list item for the response surface.
def _render_list_item(text: str, formats: MessageFormats) -> str:
    task = re.match(r"^\[([ xX])]\s+(.*)$", text)
    if task:
        key = (
            "html.task_checked"
            if task.group(1).lower() == "x"
            else "html.task_unchecked"
        )
        return formats.render(key, text=_render_inline(task.group(2), formats))
    return _render_inline(text, formats)


# Render inline for the response surface.
def _render_inline(text: str, formats: MessageFormats) -> str:
    rendered: list[str] = []
    cursor = 0
    for match in _INLINE_CODE_RE.finditer(text):
        rendered.append(
            _render_links_and_emphasis(text[cursor : match.start()], formats)
        )
        rendered.append(formats.render("html.code", text=html.escape(match.group(2))))
        cursor = match.end()
    rendered.append(_render_links_and_emphasis(text[cursor:], formats))
    return "".join(rendered)


# Render links and emphasis for the response surface.
def _render_links_and_emphasis(text: str, formats: MessageFormats) -> str:
    rendered: list[str] = []
    cursor = 0
    for match in _LINK_RE.finditer(text):
        rendered.append(_render_emphasis(text[cursor : match.start()], formats))
        label, url = match.groups()
        if _safe_link(url):
            rendered.append(
                formats.render(
                    "html.link",
                    url=html.escape(url, quote=True),
                    text=_render_emphasis(label, formats),
                )
            )
        else:
            rendered.append(_render_emphasis(match.group(0), formats))
        cursor = match.end()
    rendered.append(_render_emphasis(text[cursor:], formats))
    return "".join(rendered)


# Check safe link for Telegram presentation and delivery.
def _safe_link(url: str) -> bool:
    return urlsplit(url).scheme.lower() in {"http", "https", "mailto", "tg"}


# Render emphasis for the response surface.
def _render_emphasis(text: str, formats: MessageFormats) -> str:
    # Some providers escape CommonMark emphasis even though Telegram receives
    # an HTML projection. Normalize only emphasis punctuation outside code so
    # users never see literal ``\*\*`` markers.
    text = re.sub(r"\\([*_~])", r"\1", text)
    value = html.escape(text)
    value = re.sub(
        r"\*\*(?=\S)(.+?)(?<=\S)\*\*",
        lambda m: formats.render("html.bold", text=m.group(1)),
        value,
    )
    value = re.sub(
        r"__(?=\S)(.+?)(?<=\S)__",
        lambda m: formats.render("html.bold", text=m.group(1)),
        value,
    )
    value = re.sub(
        r"~~(?=\S)(.+?)(?<=\S)~~",
        lambda m: formats.render("html.strike", text=m.group(1)),
        value,
    )
    value = re.sub(
        r"(?<!\*)\*(?=\S)(.+?)(?<=\S)\*(?!\*)",
        lambda m: formats.render("html.italic", text=m.group(1)),
        value,
    )
    value = re.sub(
        r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)",
        lambda m: formats.render("html.italic", text=m.group(1)),
        value,
    )
    return value

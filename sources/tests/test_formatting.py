from nerdush.telegram.formatting import (
    markdown_to_plain_text,
    markdown_to_telegram_html,
    split_message,
)


# Regression case: split message preserves text words.
def test_split_message_preserves_text_words() -> None:
    chunks = split_message("one two three four", 8)
    assert " ".join(chunks) == "one two three four"
    assert all(len(chunk) <= 8 for chunk in chunks)


# Regression case: markdown is rendered as safe telegram html.
def test_markdown_is_rendered_as_safe_telegram_html() -> None:
    source = (
        "## Main <risk>\n\n"
        "- **Agents** execute `commands`\n"
        ". *Models* adapt\n"
        "1) [Docs](https://example.com/a?x=1&y=2)\n"
        "> Human approval\n\n"
        "```bash\nrm -f '<file>'\n```"
    )

    rendered = markdown_to_telegram_html(source)

    assert "<b>Main &lt;risk&gt;</b>" in rendered
    assert "• <b>Agents</b> execute <code>commands</code>" in rendered
    assert "• <i>Models</i> adapt" in rendered
    assert '1. <a href="https://example.com/a?x=1&amp;y=2">Docs</a>' in rendered
    assert "<blockquote>Human approval</blockquote>" in rendered
    assert "<pre><code>rm -f &#x27;&lt;file&gt;&#x27;</code></pre>" in rendered


# Regression case: raw html and unsafe links are not forwarded.
def test_raw_html_and_unsafe_links_are_not_forwarded() -> None:
    rendered = markdown_to_telegram_html(
        '<b>raw</b> [click](javascript:alert(1))'
    )

    assert "&lt;b&gt;raw&lt;/b&gt;" in rendered
    assert "<a " not in rendered


# Regression case: plain text fallback does not expose markdown markers.
def test_plain_text_fallback_does_not_expose_markdown_markers() -> None:
    source = (
        "## Test Markdown\n\n"
        "This is **bold**, and this is *italic*.\n\n"
        "- First item\n"
        "- Item with `code`\n\n"
        "> A quote.\n\n"
        "[Test link](https://example.com)"
    )

    rendered = markdown_to_plain_text(source)

    assert rendered == (
        "Test Markdown\n\n"
        "This is bold, and this is italic.\n\n"
        "• First item\n"
        "• Item with code\n\n"
        "A quote.\n\n"
        "Test link"
    )
    assert "**" not in rendered
    assert "[Test link](" not in rendered

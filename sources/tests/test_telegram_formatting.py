from nerdush.telegram.formatting import markdown_to_telegram_html


# Regression case: provider escaped emphasis is rendered outside code.
def test_provider_escaped_emphasis_is_rendered_outside_code() -> None:
    rendered = markdown_to_telegram_html(
        r"\*\*bold\*\* and \_italic\_ and `\*\*literal\*\*`"
    )

    assert rendered == (
        r"<b>bold</b> and <i>italic</i> and "
        r"<code>\*\*literal\*\*</code>"
    )


# Regression case: ordinary backslashes are not removed.
def test_ordinary_backslashes_are_not_removed() -> None:
    assert markdown_to_telegram_html(r"C:\temp\file") == r"C:\temp\file"

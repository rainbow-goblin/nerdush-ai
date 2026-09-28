from __future__ import annotations

import logging

from nerdush.logging_config import SecretRedactionFilter


# Regression case: logging filter redacts telegram tokens and bearer credentials.
def test_logging_filter_redacts_telegram_tokens_and_bearer_credentials() -> None:
    record = logging.LogRecord(
        "httpx",
        logging.INFO,
        "",
        0,
        (
            "POST https://api.telegram.org/bot123456:secret_TOKEN/sendMessage "
            "Authorization: Bearer another-secret"
        ),
        (),
        None,
    )

    assert SecretRedactionFilter().filter(record) is True
    rendered = record.getMessage()
    assert "123456:secret_TOKEN" not in rendered
    assert "another-secret" not in rendered
    assert "/bot<redacted>/sendMessage" in rendered
    assert "Authorization: Bearer <redacted>" in rendered

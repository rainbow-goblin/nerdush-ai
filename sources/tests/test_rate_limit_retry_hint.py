from nerdush.agent.resilience import rate_limit_retry_delay


class OpenAIRateLimitError(Exception):
    status_code = 429


# Regression case: provider retry hint uses seconds and milliseconds.
def test_provider_retry_hint_uses_seconds_and_milliseconds() -> None:
    seconds = rate_limit_retry_delay(OpenAIRateLimitError("Please try again in 12.465s"))
    milliseconds = rate_limit_retry_delay(OpenAIRateLimitError("Please try again in 333ms"))
    assert seconds is not None and abs(seconds - 12.515) < 0.001
    assert milliseconds is not None and abs(milliseconds - 0.383) < 0.001
    assert rate_limit_retry_delay(RuntimeError("not a rate limit")) is None

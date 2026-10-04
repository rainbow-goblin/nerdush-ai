"""Lossless text paging, independent of any infrastructure representation."""

from nerdush.context_budget import estimate_tokens
from nerdush.data_integrity import assert_lossless_parts


def split_evidence_payload(
    payload: str, max_tokens: int, chars_per_token: float
) -> list[str]:
    """Page exact source text; joining all pages reconstructs the original."""

    if estimate_tokens(payload, chars_per_token=chars_per_token) <= max_tokens:
        return [payload]
    # Re-encoding JSON keys as separate objects changes the evidence bytes and
    # makes page boundaries ambiguous. Preserve the original text everywhere.
    units = payload.splitlines(keepends=True) or [payload]

    parts: list[str] = []
    current = ""
    for unit in units:
        if estimate_tokens(unit, chars_per_token=chars_per_token) > max_tokens:
            # A large line is sliced as text. Individual pages need not parse as
            # JSON; the evidence manifest gives their order and original hash.
            max_chars = max(1, int(max_tokens * chars_per_token))
            slices = [
                unit[index : index + max_chars]
                for index in range(0, len(unit), max_chars)
            ]
        else:
            slices = [unit]
        for item in slices:
            candidate = current + item
            if (
                current
                and estimate_tokens(candidate, chars_per_token=chars_per_token)
                > max_tokens
            ):
                parts.append(current)
                current = item
            else:
                current = candidate
    if current:
        parts.append(current)
    result = parts or [payload]
    assert_lossless_parts(payload, result)
    return result

"""Safe transport diagnoses shared by collectors, never credential payloads."""
from __future__ import annotations

import re


def safe_detail(value, *, secrets=()):
    """Retain a bounded diagnostic while redacting supplied and labelled secrets."""
    text = str(value or "")
    for secret in secrets:
        if secret:
            text = text.replace(str(secret), "<redacted>")
    text = re.sub(r"(?i)((?:password|passwd|token|secret|community|authorization)\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|\S+)",
                  r"\1<redacted>", text)
    return " ".join(text.split())[-2000:]


def transport_reason(detail):
    """Classify concrete SSH failures without throwing away their full stage."""
    text = str(detail or "").casefold()
    for pattern, reason in (
        ("bad permissions", "private_key_permissions"),
        ("unprotected private key", "private_key_permissions"),
        ("load key", "private_key_unusable"),
        ("identity file", "private_key_unavailable"),
        ("remote host identification has changed", "host_key_changed"),
        ("host key verification failed", "host_key_verification_failed"),
        ("permission denied", "authentication_failed"),
        ("no mutual signature algorithm", "signature_algorithm_mismatch"),
        ("no matching host key type", "host_key_algorithm_mismatch"),
        ("no matching key exchange method", "key_exchange_mismatch"),
        ("could not resolve hostname", "name_resolution_failed"),
        ("connection refused", "connection_refused"),
        ("no route to host", "no_route_to_host"),
        ("network is unreachable", "network_unreachable"),
        ("timed out", "timeout"),
        ("connection reset", "connection_reset"),
        ("connection closed", "connection_closed"),
    ):
        if pattern in text:
            return reason
    return "transport_failed"


class AcquisitionError(RuntimeError):
    """Separate a stable graph-safe reason from redacted log-only detail."""

    def __init__(self, reason, detail=""):
        self.safe_reason = reason
        self.safe_detail = safe_detail(detail)
        super().__init__(self.safe_detail or reason)

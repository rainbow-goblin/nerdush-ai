"""Decode source SNMP octet strings independently of either topology model."""

import binascii
import re
from typing import Any

_HEX_PREFIX = re.compile(r"^0x([0-9a-fA-F]{2,})$")


def decode_snmp_text(value: Any) -> str:
    """Return readable text for one SNMP octet string.

    ``pysnmp`` renders values containing non-printable octets as ``0x…`` when
    MIB lookup is disabled, which is how HPE Comware reports ``sysDescr``.
    """
    text = str(value or "").strip()
    if match := _HEX_PREFIX.match(text):
        try:
            decoded = binascii.unhexlify(match.group(1))
        except (binascii.Error, ValueError):
            return text
        return decoded.decode("utf-8", errors="replace").strip("\x00").strip()
    return text


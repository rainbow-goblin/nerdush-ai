"""Read stored host facts straight from Redis, without the first-generation code.

Only the key layout is known here, so the first-generation package can be
removed and nothing in this file changes except the prefix.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_PREFIX = "nerdush:topology:v1"


def _decode(raw: Any, what: str) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        logger.warning("TOPOLOGY2 %s is not JSON", what)
        return None


# Produce the stored fact documents of every host, keyed by Check_MK host name.
async def read_facts(redis: Any, prefix: str = DEFAULT_PREFIX) -> dict[str, dict[str, Any]]:
    base = prefix.rstrip(":")
    index = _decode(await redis.get(f"{base}:hardware:current:index"), "hardware index")
    out: dict[str, dict[str, Any]] = {}
    for entry in index if isinstance(index, list) else []:
        asset = str((entry or {}).get("id") or "")
        name = str((entry or {}).get("name") or "")
        if not asset or not name:
            continue
        document = _decode(
            await redis.get(f"{base}:hardware:current:{asset}"), f"hardware document {asset}"
        )
        facts = (document or {}).get("facts")
        if isinstance(facts, dict):
            out[name] = facts
    return out

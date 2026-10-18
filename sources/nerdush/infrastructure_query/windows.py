"""Capture one explicit event window in the configured timezone."""
from datetime import UTC, datetime, timedelta
import math
import re
from zoneinfo import ZoneInfo


def time_window(value, timezone, *, now=None):
    """Round only scan minutes; retain exact instants for event comparisons."""
    now = now or datetime.now(UTC)
    if value == 'today':
        start = now.astimezone(ZoneInfo(timezone)).replace(
            hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
        return max(1, math.ceil((now-start).total_seconds()/60)), start, now
    match = re.fullmatch(r'([1-9][0-9]*)(m|h|d)', value)
    if match is None:
        raise ValueError('TimeRange must be today or an integer followed by m, h or d')
    minutes = int(match[1]) * {'m':1, 'h':60, 'd':1440}[match[2]]
    return minutes, now-timedelta(minutes=minutes), now

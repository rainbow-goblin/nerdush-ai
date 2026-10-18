"""Explicit ISO/epoch temporal values; query time is pinned by the executor."""
from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo


def instant(value, clock):
    if value is None:
        return clock
    if isinstance(value, dict):
        if 'iso' in value:
            allowed = {'iso','year','month','day','hour','minute','second','epochSeconds','epochMillis','dayOfWeek','timezone'}
            if set(value)-allowed:
                raise ValueError('unknown temporal map fields')
            result = instant(value['iso'], clock)
            expected = {'year':result.year,'month':result.month,'day':result.day,'hour':result.hour,
                        'minute':result.minute,'second':result.second,'epochSeconds':result.timestamp(),
                        'epochMillis':int(result.timestamp()*1000),'dayOfWeek':result.isoweekday()}
            if any(value[key]!=expected[key] for key in expected if key in value):
                raise ValueError('inconsistent temporal map fields')
            return result
        if 'epochSeconds' in value:
            if set(value) != {'epochSeconds'}:
                raise ValueError('epochSeconds cannot be combined with calendar fields')
            return datetime.fromtimestamp(value['epochSeconds'], UTC)
        if 'epochMillis' in value:
            if set(value) != {'epochMillis'}:
                raise ValueError('epochMillis cannot be combined with calendar fields')
            return datetime.fromtimestamp(value['epochMillis'] / 1000, UTC)
        if set(value) - {'year','month','day','hour','minute','second','timezone'} or 'year' not in value:
            raise ValueError('datetime requires declared calendar components including year')
        zone = ZoneInfo(value.get('timezone', 'UTC'))
        return datetime(value['year'], value.get('month', 1), value.get('day', 1),
                        value.get('hour', 0), value.get('minute', 0), value.get('second', 0), tzinfo=zone)
    if not isinstance(value, str):
        raise ValueError('datetime requires an ISO string or explicit temporal map')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        result = result.replace(tzinfo=UTC)
    return result


def temporal(name, args, clock):
    """Return serializable maps; elapsed seconds never guess calendar months."""
    if name == 'timestamp':
        return int(clock.timestamp() * 1000)
    if name in {'datetime', 'date'}:
        value = instant(args[0] if args else None, clock)
        if name == 'date':
            value = datetime.combine(value.date(), datetime.min.time(), value.tzinfo)
        return {'iso': value.isoformat(), 'year': value.year, 'month': value.month, 'day': value.day,
                'hour': value.hour, 'minute': value.minute, 'second': value.second,
                'epochSeconds': value.timestamp(), 'epochMillis': int(value.timestamp() * 1000),
                'dayOfWeek': value.isoweekday(), 'timezone': str(value.tzinfo)}
    if name == 'duration.between':
        elapsed = (instant(args[1], clock).astimezone(UTC) - instant(args[0], clock).astimezone(UTC)).total_seconds()
        return {'months': 0, 'days': 0, 'seconds': elapsed, 'totalSeconds': elapsed}
    value = args[0]
    if isinstance(value, dict):
        allowed = {'years', 'months', 'weeks', 'days', 'hours', 'minutes', 'seconds', 'milliseconds'}
        if set(value) - allowed or any(not isinstance(x, (int, float)) or isinstance(x, bool)
                                      or not math.isfinite(x) for x in value.values()):
            raise ValueError('duration requires finite declared interval components')
        months = value.get('years', 0) * 12 + value.get('months', 0)
        days = value.get('weeks', 0) * 7 + value.get('days', 0)
        seconds = value.get('hours', 0) * 3600 + value.get('minutes', 0) * 60 + value.get('seconds', 0) + value.get('milliseconds', 0) / 1000
    else:
        match = re.fullmatch(r'(?P<sign>-)?P(?:(?P<years>\d+)Y)?(?:(?P<months>\d+)M)?(?:(?P<weeks>\d+)W)?(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?', str(value))
        if not match or not any(match[k] is not None for k in ('years','months','weeks','days','hours','minutes','seconds')):
            raise ValueError('duration requires an ISO-8601 interval')
        sign = -1 if match['sign'] else 1
        parts = {key: float(match[key] or 0) * sign for key in ('years','months','weeks','days','hours','minutes','seconds')}
        return temporal(name, [parts], clock)
    return {'months': months, 'days': days, 'seconds': seconds,
            'totalSeconds': days * 86400 + seconds if months == 0 else None}

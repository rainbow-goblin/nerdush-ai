"""Compatibility exports for the shared Nagios/Check_MK wire parser."""

from nerdush.observations.perfdata import (
    PerfMetric as PerfMetric,
    parse_perf_data as parse_perf_data,
)

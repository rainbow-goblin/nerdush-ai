"""Facts about acquisition are independent of human-facing message templates."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Availability = Literal[
    "present",
    "unknown",
    "not_requested",
    "source_failed",
    "not_applicable",
    "absent_by_state",
    "truncated",
]
Freshness = Literal["fresh", "stale", "unknown"]


class ObservationSettings(BaseModel):
    """Freshness tolerance is configured separately from cache retention TTL."""

    model_config = ConfigDict(extra="forbid")
    freshness_max_age_seconds: dict[str, float | None] = Field(default_factory=dict)
    refresh_stale_live: bool = False
    source_command_max_age_seconds: dict[str, dict[str, float | None]] = Field(default_factory=dict)

    @field_validator("source_command_max_age_seconds")
    @classmethod
    def valid_command_tolerances(cls, sources):
        """Native command IDs distinguish characteristics with different schedules."""
        for commands in sources.values():
            cls.positive_tolerance(commands)
        return sources

    @field_validator("freshness_max_age_seconds")
    @classmethod
    def positive_tolerance(cls, values):
        """Unknown policy is explicit; configured tolerances must be positive and finite."""
        import math

        if any(
            value is not None and (not math.isfinite(value) or value <= 0)
            for value in values.values()
        ):
            raise ValueError(
                "freshness tolerances must be positive finite seconds or null"
            )
        return values


def timestamp(value: object) -> str | None:
    """Normalize a genuine source timestamp; missing/opaque/naive times stay unknown."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, UTC).isoformat() if value > 0 else None
        if isinstance(value, str) and value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.astimezone(UTC).isoformat() if parsed.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


@dataclass(frozen=True, slots=True)
class Origin:
    """One read/attempt, shared by values unless a row has a different check time."""

    evidence_id: str
    source: str
    attempted_at: str
    collected_at: str | None = None
    source_observed_at: str | None = None
    acquisition: Literal["direct", "cache", "resident"] = "direct"
    cache_ttl_seconds: float | None = None
    freshness_max_age_seconds: float | None = None
    availability: Availability = "present"
    reason: str | None = None

    def as_dict(self) -> dict:
        """Store timestamps, never a frozen age that becomes wrong during paging."""
        return asdict(self)

    def freshness(self, now: datetime | None = None) -> tuple[Freshness, float | None]:
        """Calculate age at consumption time; cache hits never make old facts fresh."""
        observed = timestamp(self.source_observed_at)
        if observed is None:
            return "unknown", None
        age = (
            (now or datetime.now(UTC)) - datetime.fromisoformat(observed)
        ).total_seconds()
        if age < 0:
            return "unknown", None
        if self.freshness_max_age_seconds is None:
            return "unknown", age
        return ("stale" if age >= self.freshness_max_age_seconds else "fresh"), age


@dataclass(frozen=True, slots=True)
class ValueObservation:
    """A value or an explicit gap; source identity lives in the shared origin map."""

    target: str
    path: str
    value: object
    evidence_ids: tuple[str, ...]
    availability: Availability = "present"
    unit: str | None = None
    reason: str | None = None

    def as_dict(self) -> dict:
        """Keep exact numeric values and declared units independent of rendering."""
        return asdict(self)

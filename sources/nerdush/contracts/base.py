"""Immutable values, strict JSON and stable fingerprints; no runtime services."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

Identifier = Annotated[str, Field(min_length=1, pattern=r"^\S+$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
NonNegative = Annotated[int, Field(ge=0)]
Positive = Annotated[int, Field(gt=0)]
Probability = Annotated[float, Field(ge=0, le=1)]


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("text must not be blank")
    return value


Text = Annotated[str, Field(min_length=1), AfterValidator(_nonblank)]


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must have a timezone")
    return value.astimezone(timezone.utc)


Timestamp = Annotated[datetime, AfterValidator(_utc)]


def unique(values, label: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"duplicate {label}")


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str):
    raise ValueError(f"non-finite JSON number: {value}")


def strict_json(text: str) -> object:
    return json.loads(text, object_pairs_hook=_pairs, parse_constant=_invalid_constant)


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"))


def digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class FrozenValue(BaseModel):
    """Frozen fields + tuples/frozen children; never mutable dict/list fields."""

    model_config = ConfigDict(
        frozen=True, extra="forbid", strict=True, validate_default=True,
        revalidate_instances="always", allow_inf_nan=False,
    )

    def canonical_json(self) -> str:
        return canonical_json(self.model_dump(mode="json"))

    def fingerprint(self) -> str:
        return digest(self.model_dump(mode="json"))

    def model_copy(self, *, update: dict | None = None, deep: bool = False) -> Self:
        # Pydantic's default copy(update=...) trusts unchecked values. Never do
        # that at a phase boundary. All fields are immutable; deep is immaterial.
        values = self.model_dump(mode="python")
        values.update(update or {})
        return type(self).model_validate(values, strict=True)

    @classmethod
    def model_construct(cls, _fields_set=None, **values):
        raise TypeError("unvalidated construction is forbidden for contracts")


class JsonObject(FrozenValue):
    """An explicit extension payload, stored as canonical immutable JSON text.

    Domain schemas are resolved by the catalog, never inferred here. JSON is
    text on the wire as well; this is not an untyped control-plane dictionary.
    """

    schema_ref: Identifier
    encoded: str = Field(json_schema_extra={"contentMediaType": "application/json"})

    @field_validator("encoded")
    @classmethod
    def validate_object(cls, value: str) -> str:
        decoded = strict_json(value)
        if not isinstance(decoded, dict):
            raise ValueError("extension payload must be a JSON object")
        return canonical_json(decoded)

    @classmethod
    def from_value(cls, schema_ref: str, value: dict) -> Self:
        def check(item):
            if type(item) is dict:
                if any(type(key) is not str for key in item):
                    raise ValueError("JSON object keys must be strings")
                for child in item.values():
                    check(child)
            elif type(item) is list:
                for child in item:
                    check(child)
            elif type(item) not in (str, int, float, bool, type(None)):
                raise ValueError("extension payload must contain only JSON values")
        check(value)
        return cls(schema_ref=schema_ref, encoded=canonical_json(value))

    def unpack(self) -> dict:
        # Each caller gets a detached mutable value, not a reference into a plan.
        return strict_json(self.encoded)

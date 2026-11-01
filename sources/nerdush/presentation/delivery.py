"""Carry source-aware table policies alongside a backward-compatible text answer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DeliveryPolicy(BaseModel):
    """Runtime delivery behaviour, configured under telegram.delivery."""

    model_config = ConfigDict(extra="forbid")
    default_table_delivery: Literal["page", "all"] = "page"
    auto_continue_all: bool = True
    large_result_rows: int = Field(default=1000, ge=0)
    large_result_blocks: int = Field(default=50, ge=0)
    max_messages_per_batch: int = Field(default=8, ge=1)
    compact_table_columns: int = Field(default=4, ge=1)
    compact_table_cell_chars: int = Field(default=160, ge=32)
    compact_table_hide_empty_columns: bool = True
    compact_table_common_prefix_min_chars: int = Field(default=6, ge=0)
    compact_table_wrap_headers: bool = True


@dataclass(frozen=True, slots=True)
class NestedTable:
    """Complete structural contents of one parent cell, with its column title."""

    title: str
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True)
class TablePolicy:
    """Raw comparisons have already run; transport must not repeat them on rounded text."""

    headers: tuple[str, ...]
    rows: int
    constants: tuple[int, ...] = ()
    force_grid: bool = False
    detail_headers: tuple[str, ...] = ()
    detail_rows: tuple[tuple[tuple[str, ...], ...], ...] = ()
    compact_columns: tuple[int, ...] | None = None
    column_tooltips: tuple[str | None, ...] = ()
    title: str = ""
    preserve_columns: bool = False
    owner_column: int | None = None
    # None delegates legacy caption lookup; -1 explicitly disables it.
    detail_members: bool = False
    nested_tables: tuple[tuple[NestedTable, ...], ...] = ()
    owner_heading: bool = False


class RenderedAnswer(str):
    """A normal string for history/CLI, with request-local delivery metadata for Telegram."""

    def __new__(
        cls,
        text: str,
        *,
        tables=(),
        delivery="page",
        page_size=None,
        observation_contexts=(),
        observation_notes=(),
        result_refs=(),
        presentation=None,
    ):
        instance = super().__new__(cls, text)
        instance.tables = tuple(tables)
        instance.delivery = delivery
        instance.page_size = page_size
        instance.observation_contexts = tuple(observation_contexts)
        instance.observation_notes = tuple(observation_notes)
        instance.result_refs = tuple(result_refs)
        instance.presentation = presentation or {}
        return instance

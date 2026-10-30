"""Conversation passports v3: typed entity references, reducer projections and search.

SessionRepository owns the only transcript. SegmentPassport owns extracted
events. SessionPassport is a rebuildable projection; embeddings never own data.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
import time
from array import array
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, create_model, model_validator
from langchain_core.exceptions import OutputParserException
from redis.commands.search.field import NumericField, TagField, TextField, VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType
from redis.commands.search.query import Query
from redis.exceptions import ResponseError, WatchError

from nerdush.config import (
    ConversationSegmentSettings,
    LiteralExtractionSettings,
    ModelCandidate,
    SessionSummarySchemaSettings,
    SummarySchemaSettings,
)
from nerdush.context_budget import estimate_tokens
from nerdush.observability.llm_logging import redact_log_content
from .session_records import SessionMessageRecord

logger = logging.getLogger(__name__)
CloseReason = Literal["context_budget", "explicit_end", "inactivity", "new_session"]
ArchiveStatus = Literal["complete", "partial", "retry_pending", "summary_unavailable"]


def _iso(epoch: float) -> str:
    """Render archive times in UTC without modifying observation times."""
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat().replace("+00:00", "Z")


def _session_key(value: str) -> str:
    """Produce an opaque, exact scope key, independent of embedding identity."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _schema_field_already_exists(exc: ResponseError) -> bool:
    return (
        "already" in str(exc).lower() or "duplicate field in schema" in str(exc).lower()
    )


def _redact_derived(value: str) -> str:
    """Use the common redaction boundary for archive, embeddings and prompts."""
    return redact_log_content(value, None)


def transcript_content_hash(records: list[SessionMessageRecord]) -> str:
    """Bind all message identity and provenance fields to the immutable range."""
    payload = json.dumps(
        [row.model_dump(mode="json") for row in records],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


class TranscriptReference(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    from_seq: int = Field(alias="from", ge=1)
    to_seq: int = Field(alias="to", ge=1)


class MessageReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    message_id: str
    seq: int = Field(ge=1)
    role: Literal["user", "assistant"]
    content_hash: str
    start_char: int = Field(default=0, ge=0)
    end_char: int | None = Field(default=None, ge=0)


EventKind = Literal[
    "goal",
    "constraint",
    "decision",
    "claim",
    "hypothesis",
    "action",
    "question",
    "error",
    "artifact",
]
EventStatus = Literal[
    "active",
    "proposed",
    "completed",
    "rejected",
    "superseded",
    "blocked",
    "conflicting",
]


class ConversationEventDraft(BaseModel):
    """Model proposals are validated against source messages before publication."""

    model_config = ConfigDict(extra="forbid")
    kind: EventKind
    text: str
    subject: str = ""
    status: EventStatus = "proposed"
    message_seqs: list[int]
    supersedes: list[str] = Field(default_factory=list)
    scope: Literal["one_turn", "active_thread", "session"] = "session"


class ConversationEvent(BaseModel):
    """An extracted statement, never an infrastructure observation or permission."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    event_id: str
    kind: EventKind
    text: str
    subject: str = ""
    status: EventStatus = "proposed"
    message_refs: list[MessageReference]
    supersedes: list[str] = Field(default_factory=list)
    source: Literal["user", "assistant", "deterministic"]
    scope: Literal["one_turn", "active_thread", "session"] = "session"


class LiteralReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    value: str
    kind: str
    message_refs: list[MessageReference]


class TopologyReference(BaseModel):
    """Only identity evidence is retained; inventory values stay in topology."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    reference: str
    entity_kind: str = Field(default="host", min_length=1)
    graph_generation: str
    entity_reference: dict[str, object] | None = None
    asset_id: str = ""
    locators: dict[str, str] = Field(default_factory=dict)
    message_refs: list[MessageReference] = Field(default_factory=list)

    @model_validator(mode="after")
    def exact_reference_is_typed(self):
        """Validate the wire reference, never interpret conversation meaning."""
        if self.entity_reference is not None:
            from nerdush.topology2.identity import EntityReference
            exact = EntityReference.from_dict(self.entity_reference)
            kind = {"host": "Host", "monitoring_target": "MonitoringTarget"}.get(self.entity_kind, self.entity_kind)
            if exact.kind != kind:
                raise ValueError("topology reference kind disagrees with exact identity")
            if exact.generation is not None and exact.generation != self.graph_generation:
                raise ValueError("topology reference generation disagrees with exact identity")
        elif self.entity_kind not in {"host", "Host", "monitoring_target", "MonitoringTarget"}:
            raise ValueError("non-host history requires an exact entity reference")
        return self


class SegmentPassport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["v3"] = "v3"
    chunk_id: str
    tenant_id: str
    user_id: str
    session_id: str
    thread_id: str
    conversation_id: str = ""
    chunk_no: int
    started_at: str
    ended_at: str
    started_at_epoch: int
    ended_at_epoch: int
    message_seq_from: int
    message_seq_to: int
    previous_chunk_id: str | None = None
    next_chunk_id: str | None = None
    close_reason: CloseReason
    title: str
    summary: str
    topics: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    exact_literals: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    events: list[ConversationEvent] = Field(default_factory=list)
    literal_refs: list[LiteralReference] = Field(default_factory=list)
    topology_refs: list[TopologyReference] = Field(default_factory=list)
    extraction_errors: list[str] = Field(default_factory=list)
    content_hash: str
    transcript_ref: TranscriptReference
    summary_origin: str
    resolution_state: Literal["unknown"] = "unknown"
    archive_status: ArchiveStatus = "complete"
    embedding_status: Literal["ready", "unavailable"] = "unavailable"
    revision: int = Field(default=1, ge=1)

    def compact_prompt(self) -> str:
        """A navigation view; source data and state remain explicitly addressable."""
        return json.dumps(
            {
                "schema_version": "v3",
                "chunk_id": self.chunk_id,
                "time": [self.started_at, self.ended_at],
                "title": self.title,
                "summary": self.summary,
                "topics": self.topics,
                "open_questions": self.open_questions,
                "message_refs": [self.message_seq_from, self.message_seq_to],
                "archive_status": self.archive_status,
                "content_hash": self.content_hash,
                "derived_context": True,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )


class SummaryBase(BaseModel):
    _extraction_errors: list[str] = PrivateAttr(default_factory=list)
    title: str
    summary: str
    topics: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    exact_literals: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    events: list[ConversationEventDraft] = Field(default_factory=list)


def build_summary_schema(name: str, limits: SummarySchemaSettings) -> type[SummaryBase]:
    """Bound generated prose, never archive messages or deterministic references."""
    return create_model(
        name,
        __base__=SummaryBase,
        title=(str, Field(max_length=limits.title_max_chars)),
        summary=(str, Field(max_length=limits.summary_max_chars)),
        topics=(
            list[str],
            Field(default_factory=list, max_length=limits.topics_max_items),
        ),
        entities=(
            list[str],
            Field(default_factory=list, max_length=limits.entities_max_items),
        ),
        exact_literals=(
            list[str],
            Field(default_factory=list, max_length=limits.exact_literals_max_items),
        ),
        open_questions=(
            list[str],
            Field(default_factory=list, max_length=limits.open_questions_max_items),
        ),
    )


SegmentSummary = build_summary_schema("SegmentSummary", SummarySchemaSettings())
SessionSummary = build_summary_schema("SessionSummary", SessionSummarySchemaSettings())


class SessionPassport(BaseModel):
    """The only session-level semantic state, derived from ordered segment events."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["v3"] = "v3"
    session_id: str
    tenant_id: str
    user_id: str
    thread_id: str
    conversation_id: str = ""
    started_at: str
    ended_at: str
    started_at_epoch: int
    ended_at_epoch: int
    message_seq_from: int
    message_seq_to: int
    close_reason: CloseReason
    title: str
    summary: str
    topics: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    exact_literals: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    events: list[ConversationEvent] = Field(default_factory=list)
    source_segments: list[dict[str, str | int]] = Field(default_factory=list)
    conflicts: list[list[str]] = Field(default_factory=list)
    topology_refs: list[TopologyReference] = Field(default_factory=list)
    revision: int = Field(default=1, ge=1)
    closed: bool = False
    summary_origin: str = "deterministic_reducer"
    archive_status: ArchiveStatus = "complete"
    embedding_status: Literal["ready", "unavailable"] = "unavailable"
    derived_context: Literal[True] = True

    @property
    def content_hash(self) -> str:
        """Hash the source manifest; narrative edits cannot change its identity."""
        return "sha256:" + _session_key(
            json.dumps(self.source_segments, sort_keys=True)
        )

    def compact_prompt(self) -> str:
        return json.dumps(
            {
                "schema_version": "v3",
                "session_id": self.session_id,
                "title": self.title,
                "summary": self.summary,
                "message_refs": [self.message_seq_from, self.message_seq_to],
                "revision": self.revision,
                "archive_status": self.archive_status,
                "conflicts": self.conflicts,
                "derived_context": True,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def continuity_capsule(self, max_tokens: int, chars_per_token: float) -> str:
        """Render one revision deterministically; critical state is never sliced."""
        active = [
            e
            for e in self.events
            if e.status in {"active", "blocked", "conflicting"}
            and e.scope != "one_turn"
        ]
        critical = [
            e for e in active if e.kind in {"goal", "constraint", "decision", "action"}
        ]
        optional = [e for e in active if e not in critical]
        payload = {
            "schema": "conversation-continuity/v2",
            "session_id": self.session_id,
            "revision": self.revision,
            "covered_seq_to": self.message_seq_to,
            "source_hash": self.content_hash,
            "events": [e.model_dump(mode="json") for e in critical],
            "conflicts": self.conflicts,
            "archive_status": self.archive_status,
            "title": self.title[:120],
            "narrative_preview": self.summary[:512],
            "narrative_is_derived": True,
            "source_segment_count": len(self.source_segments),
            "last_source_segment": self.source_segments[-1]
            if self.source_segments
            else None,
            "derived_context": True,
            "omitted_events": len(optional),
        }

        def render():
            return json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )

        if estimate_tokens(render(), chars_per_token=chars_per_token) > max_tokens:
            raise ValueError("critical_continuity_state_exceeds_prompt_budget")
        for event in reversed(optional):
            payload["events"].append(event.model_dump(mode="json"))
            payload["omitted_events"] -= 1
            if estimate_tokens(render(), chars_per_token=chars_per_token) > max_tokens:
                payload["events"].pop()
                payload["omitted_events"] += 1
                break
        return render()


def message_reference(
    record: SessionMessageRecord, start: int = 0, end: int | None = None
) -> MessageReference:
    return MessageReference(
        message_id=record.id,
        seq=record.seq,
        role=record.role,
        content_hash="sha256:" + _session_key(record.content),
        start_char=start,
        end_char=end,
    )


def extract_literal_refs(
    records: list[SessionMessageRecord],
    settings: LiteralExtractionSettings | None = None,
) -> list[LiteralReference]:
    settings = settings or LiteralExtractionSettings()
    patterns = [
        ("identifier", re.compile(settings.pattern)),
        ("url", re.compile(r"https?://[^\s<>\x60]+")),
        ("ip", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?\b")),
        ("mac", re.compile(r"\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b")),
        ("git_sha", re.compile(r"\b[0-9a-fA-F]{7,40}\b")),
        ("version", re.compile(r"\b\d+\.\d+\.\d+(?:[.\w+-]*)")),
        ("inline", re.compile(r"\x60([^\x60\n]+)\x60")),
        (
            "reference",
            re.compile(
                r"\b(?:run|result|request|topology2|asset:sha256):[A-Za-z0-9:_.-]+\b"
            ),
        ),
    ]
    values: dict[tuple[str, str], list[MessageReference]] = {}
    for row in records:
        for kind, pattern in patterns:
            for match in pattern.finditer(row.content):
                value = match.group(1) if kind == "inline" else match.group(0)
                start, end = match.span(1) if kind == "inline" else match.span()
                values.setdefault((kind, value), []).append(
                    message_reference(row, start, end)
                )
        # Commands and code are referenced as spans, not copied into another blob store.
        for match in re.finditer(
            r"(?s)\x60\x60\x60[^\n]*\n(.*?)\x60\x60\x60", row.content
        ):
            start, end = match.span(1)
            values.setdefault(("code_span", f"{row.id}:{start}:{end}"), []).append(
                message_reference(row, start, end)
            )
    return [
        LiteralReference(kind=kind, value=value, message_refs=refs)
        for (kind, value), refs in values.items()
    ]


def validate_events(
    drafts: list[ConversationEventDraft],
    records: list[SessionMessageRecord],
    previous_ids: set[str] | None = None,
    *, previous_scopes: dict[str, str] | None = None,
) -> tuple[list[ConversationEvent], list[str]]:
    """Reject unknown references and unsupported status promotion at publication."""
    by_seq = {row.seq: row for row in records}
    known = set(previous_ids or ())
    scopes = dict(previous_scopes or {})
    result, errors = [], []
    for draft in drafts:
        if not draft.message_seqs or any(
            seq not in by_seq for seq in draft.message_seqs
        ):
            errors.append("unknown_event_message_reference")
            continue
        refs = [
            message_reference(by_seq[seq]) for seq in sorted(set(draft.message_seqs))
        ]
        source = "user" if any(ref.role == "user" for ref in refs) else "assistant"
        status = draft.status
        if draft.kind in {"goal", "constraint", "decision"} and source != "user":
            status = "proposed"
        if draft.kind == "action" and status == "completed" and source != "user":
            status = "proposed"
        if any(target not in known for target in draft.supersedes):
            errors.append("unknown_superseded_event_reference")
            continue
        if draft.supersedes and source != "user":
            errors.append("unconfirmed_event_correction")
            continue
        if any(scopes.get(target, draft.scope) != draft.scope for target in draft.supersedes):
            errors.append("correction_scope_mismatch")
            continue
        text = _redact_derived(draft.text)
        identity = json.dumps(
            [draft.kind, text, draft.subject, [r.message_id for r in refs]],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        event = ConversationEvent(
            event_id="event:" + _session_key(identity),
            kind=draft.kind,
            text=text,
            subject=_redact_derived(draft.subject),
            status=status,
            message_refs=refs,
            supersedes=draft.supersedes,
            source=source,
            scope=draft.scope,
        )
        if event.event_id not in known:
            result.append(event)
            known.add(event.event_id)
            scopes[event.event_id] = event.scope
    return result, errors


def reduce_passports(
    passports: list[SegmentPassport],
    previous: SessionPassport | None = None,
    *,
    closed: bool = False,
) -> SessionPassport:
    """Fold a contiguous ordered prefix. Explicit corrections alone replace state."""
    ordered = sorted(passports, key=lambda item: item.chunk_no)
    if not ordered:
        raise ValueError("cannot_reduce_empty_session")
    first, last = ordered[0], ordered[-1]
    if first.chunk_no != 1 or first.message_seq_from != 1:
        raise ValueError("session_initial_segment_missing")
    expected = 1
    manifest = []
    for number, item in enumerate(ordered, 1):
        if (item.tenant_id, item.user_id, item.thread_id) != (
            first.tenant_id,
            first.user_id,
            first.thread_id,
        ):
            raise ValueError("mixed_session_reducer_input")
        if item.message_seq_from != expected or item.chunk_no != number:
            raise ValueError("session_segment_range_gap_or_overlap")
        expected = item.message_seq_to + 1
        manifest.append(
            {
                "chunk_id": item.chunk_id,
                "hash": item.content_hash,
                "revision": item.revision,
            }
        )
    reuse = bool(
        previous
        and previous.source_segments == manifest[: len(previous.source_segments)]
    )
    events = {e.event_id: e for e in previous.events} if reuse else {}
    conflicts = list(previous.conflicts) if reuse else []
    start = len(previous.source_segments) if reuse else 0
    for item in ordered[start:]:
        for event in item.events:
            if event.event_id in events:
                continue
            for target in event.supersedes:
                if target not in events:
                    raise ValueError("correction_target_not_in_ordered_prefix")
                old = events[target]
                if old.scope != event.scope:
                    raise ValueError("correction_scope_mismatch")
                events[target] = old.model_copy(update={"status": "superseded"})
            if event.subject and event.kind in {"decision", "constraint", "claim"}:
                for other in tuple(events.values()):
                    if (
                        other.kind == event.kind
                        and other.subject == event.subject
                        and other.scope == event.scope
                        and other.text != event.text
                        and other.status in {"active", "conflicting"}
                        and event.status in {"active", "conflicting"}
                        and other.event_id not in event.supersedes
                    ):
                        events[other.event_id] = other.model_copy(
                            update={"status": "conflicting"}
                        )
                        event = event.model_copy(update={"status": "conflicting"})
                        conflicts.append([other.event_id, event.event_id])
            events[event.event_id] = event
    conflicts = [
        pair
        for pair in conflicts
        if all(events[key].status == "conflicting" for key in pair)
    ]
    conflicted = {key for pair in conflicts for key in pair}
    for key, event in tuple(events.items()):
        if event.status == "conflicting" and key not in conflicted:
            events[key] = event.model_copy(update={"status": "active"})
    revision = (
        previous.revision + 1
        if previous
        and (previous.source_segments != manifest or previous.closed != closed)
        else previous.revision
        if previous
        else 1
    )
    goals = [
        e.text for e in events.values() if e.kind == "goal" and e.status == "active"
    ]
    summary = "; ".join(goals) or last.summary
    return SessionPassport(
        session_id=first.session_id,
        tenant_id=first.tenant_id,
        user_id=first.user_id,
        thread_id=first.thread_id,
        conversation_id=first.conversation_id,
        started_at=first.started_at,
        ended_at=last.ended_at,
        started_at_epoch=first.started_at_epoch,
        ended_at_epoch=last.ended_at_epoch,
        message_seq_from=first.message_seq_from,
        message_seq_to=last.message_seq_to,
        close_reason=last.close_reason,
        title=first.title,
        summary=summary,
        topics=list(dict.fromkeys(x for p in ordered for x in p.topics)),
        entities=list(dict.fromkeys(x for p in ordered for x in p.entities)),
        exact_literals=list(
            dict.fromkeys(x for p in ordered for x in p.exact_literals)
        ),
        open_questions=[
            e.text
            for e in events.values()
            if e.kind == "question" and e.status == "active"
        ],
        events=list(events.values()),
        conflicts=conflicts,
        source_segments=manifest,
        topology_refs=[ref for p in ordered for ref in p.topology_refs],
        revision=revision,
        closed=closed,
        archive_status="complete"
        if all(p.archive_status == "complete" for p in ordered)
        else "partial",
    )


class SegmentSummarizer:
    """Bounded source-page extraction using the existing model registry."""

    def __init__(self, models, settings: ConversationSegmentSettings) -> None:
        self.models, self.settings = models, settings

    @staticmethod
    def transcript(records: list[SessionMessageRecord]) -> str:
        return "\n".join(
            f"[{row.seq}] {row.role}: {_redact_derived(row.content)}" for row in records
        )

    _transcript = transcript

    def _candidates(self, names):
        return self.models.resolve_chat_candidates(
            [ModelCandidate(model=name) for name in names], append_defaults=not names
        )

    @staticmethod
    def _token_limits(max_tokens, retry_max_tokens):
        return (
            [max_tokens, retry_max_tokens]
            if retry_max_tokens > max_tokens
            else [max_tokens]
        )

    async def _run(self, source: str, *, options, schema, previous: str = "", validator=None):
        base_prompt = (options.prompt + "\n\nPREVIOUS CONTEXT (read only; do not re-extract its events):\n"
                       + previous + "\n\n" + options.transcript_header + "\n" + source)
        feedback, validation_errors, partial = "", [], None
        for candidate in self._candidates(options.models):
            for limit in self._token_limits(options.summary_max_tokens, options.summary_retry_max_tokens):
                retry_length = False
                for attempt in range(getattr(options, "validation_max_attempts", 1)):
                    prompt = base_prompt + feedback
                    try:
                        if hasattr(self.models, "model"):
                            context_length = self.models.model(candidate.model_name).context_length or self.settings.context_length
                            input_cost = estimate_tokens(prompt + json.dumps(schema.model_json_schema()),
                                                         chars_per_token=self.settings.chars_per_token)
                            if input_cost + limit + self.settings.safety_margin_tokens > context_length:
                                raise ValueError("passport_extraction_candidate_context_too_small")
                        model = self.models.chat(candidate.model_name, candidate.connection_name,
                            options={"temperature": options.temperature, "max_tokens": limit},
                            log_profile=options.log_profile)
                        value = await model.with_structured_output(schema).ainvoke(prompt)
                        if not isinstance(value, SummaryBase):
                            value = schema.model_validate(value)
                        validation_errors = validator(value) if validator else []
                        if not validation_errors:
                            driver = self.models.connection(candidate.connection_name).driver
                            return value, "local_llm" if driver == "ollama" else f"{driver}_llm", "complete"
                        driver = self.models.connection(candidate.connection_name).driver
                        if partial is None or len(validation_errors) < len(partial[2]):
                            partial = (value, "local_llm" if driver == "ollama" else f"{driver}_llm",
                                       list(validation_errors))
                    except (ValidationError, OutputParserException) as exc:
                        validation_errors = ([error["type"] for error in exc.errors(include_input=False)]
                                             if isinstance(exc, ValidationError) else ["structured_output_invalid"])
                    except Exception as exc:
                        logger.warning("PASSPORT_EXTRACTION_FAILED candidate=%s error=%s", candidate.label, type(exc).__name__)
                        retry_length = type(exc).__name__ == "LengthFinishReasonError"
                        break
                    logger.warning("PASSPORT_VALIDATION_FAILED candidate=%s attempt=%s errors=%s",
                                   candidate.label, attempt + 1, sorted(set(validation_errors)))
                    feedback = ("\n\nREPAIR REQUIRED: The previous extraction was rejected: "
                                + json.dumps(sorted(set(validation_errors)))
                                + ". Return a fresh corrected passport for this source page only. "
                                "Every event needs nonempty message_seqs from this page's schema. "
                                "Do not copy previous-context events. Corrections need an explicit user source "
                                "and a supplied earlier event ID; never invent references.")
                if not retry_length:
                    break
        if partial is not None:
            value, origin, errors = partial
            value._extraction_errors = errors
            return value, origin, "partial"
        fallback = schema(title=options.fallback_title, summary=options.fallback_summary)
        fallback._extraction_errors = validation_errors
        return fallback, "deterministic_fallback", "summary_unavailable"

    @staticmethod
    def _page_schema(schema, records, previous_ids):
        seq_type = Literal.__getitem__(tuple(sorted({row.seq for row in records})))
        event_fields = {"message_seqs": (list[seq_type], Field(min_length=1))}
        if previous_ids:
            id_type = Literal.__getitem__(tuple(sorted(previous_ids)))
            event_fields["supersedes"] = (list[id_type], Field(default_factory=list))
        else:
            event_fields["supersedes"] = (list[str], Field(default_factory=list, max_length=0))
        event = create_model("SegmentPageEvent", __base__=ConversationEventDraft, **event_fields)
        return create_model("SegmentPageSummary", __base__=schema,
                            events=(list[event], Field(default_factory=list)))

    async def summarize(
        self,
        records: list[SessionMessageRecord],
        previous: SessionPassport | None = None,
    ):
        options = self.settings.segment_summary
        schema = build_summary_schema("SegmentSummary", options.summary_schema)
        max_chars = int(
            self.settings.continuity.extraction_input_tokens
            * self.settings.chars_per_token
        )
        pages, page, page_records, used = [], [], [], 0
        for row in records:
            # One giant source message is sliced for extraction, never in storage.
            for offset in range(0, max(1, len(row.content)), max_chars // 2):
                part = row.model_copy(
                    update={"content": row.content[offset : offset + max_chars // 2]}
                )
                text = self.transcript([part])
                if page and used + len(text) > max_chars:
                    pages.append(("\n".join(page), page_records))
                    page, page_records, used = [], [], 0
                page.append(text)
                page_records.append(part)
                used += len(text)
        if page:
            pages.append(("\n".join(page), page_records))
        previous_context = (
            previous.continuity_capsule(
                self.settings.continuity.max_prompt_tokens,
                self.settings.chars_per_token,
            )
            if previous
            else ""
        )
        values, origins, statuses = [], [], []
        previous_ids = {event.event_id for event in previous.events} if previous else set()
        for source, source_records in pages:
            visible_ids = {identity for identity in previous_ids if identity in previous_context or identity in source}
            page_schema = self._page_schema(schema, source_records, visible_ids)
            def validator(value):
                return validate_events(value.events, source_records, previous_ids,
                    previous_scopes={event.event_id: event.scope for event in previous.events} if previous else {})[1]
            value, origin, status = await self._run(
                source, options=options, schema=page_schema, previous=previous_context, validator=validator
            )
            values.append(value)
            origins.append(origin)
            statuses.append(status)
        if not values:
            raise ValueError("cannot_summarize_empty_segment")
        # Prompt bounds do not bound the merged output or archive reference registry.
        merged = SummaryBase(
            title=values[0].title,
            summary=" ".join(v.summary for v in values),
            topics=list(dict.fromkeys(x for v in values for x in v.topics)),
            entities=list(dict.fromkeys(x for v in values for x in v.entities)),
            exact_literals=list(
                dict.fromkeys(x for v in values for x in v.exact_literals)
            ),
            open_questions=list(
                dict.fromkeys(x for v in values for x in v.open_questions)
            ),
            events=[e for v in values for e in v.events],
        )
        merged._extraction_errors = [error for value in values for error in value._extraction_errors]
        return (
            merged,
            origins[0],
            "complete"
            if all(s == "complete" for s in statuses)
            else "partial" if any(s == "partial" for s in statuses) else "summary_unavailable",
        )

    async def summarize_session(self, state: SessionPassport):
        """Narrative generation cannot edit reducer events or discard source ranges."""
        options = self.settings.session_passport
        source = state.continuity_capsule(
            self.settings.continuity.max_prompt_tokens, self.settings.chars_per_token
        )
        return await self._run(
            source,
            options=options,
            schema=build_summary_schema("SessionSummary", options.summary_schema),
        )


class SegmentConflictError(RuntimeError):
    pass


def _tag(value: str) -> str:
    return re.sub(r"([\\,\.<>{}\[\]\"':;!@#$%^&*()\-+=~ ])", r"\\\1", value)


def _text_query(value: str) -> str:
    return "|".join(
        w for w in re.findall(r"[\w]+", value, flags=re.UNICODE) if not w.isdecimal()
    )


def _text_search_filter(value: str) -> str:
    terms = _text_query(value)
    if not terms:
        return ""
    fields = ("title", "summary", "topics_text", "entities_text", "exact_literals_text")
    return "(" + "|".join(f"@{f}:({terms})" for f in fields) + ")"


class _PassportStorage:
    """Shared persistence implementation, not another memory or semantic owner."""

    passport_model = SegmentPassport

    def __init__(
        self,
        redis,
        embeddings,
        settings: ConversationSegmentSettings,
        *,
        canonical_redis=None,
        sessions=None,
    ):
        self.redis, self.embeddings, self.settings = redis, embeddings, settings
        self.canonical = canonical_redis if canonical_redis is not None else redis
        self.sessions, self._ready = sessions, False
        self.options = (
            settings.session_passport
            if self.passport_model is SessionPassport
            else settings
        )

    def _descriptor(self):
        return self.embeddings.descriptor(route_name=self.settings.embedding_route)

    def _prefix(self):
        return f"nerdush:{self.options.key_namespace}:{self.options.schema_version}:"

    def _key(self, identity):
        return self._prefix() + _session_key(identity)

    def _search_prefix(self):
        return self._prefix() + "search:" + self._descriptor().index_suffix + ":"

    def _index_name(self):
        return f"idx:nerdush:{self.options.index_namespace}:{self.options.schema_version}:{self._descriptor().index_suffix}"

    @staticmethod
    def _text(value):
        return value.decode() if isinstance(value, bytes) else str(value)

    @staticmethod
    def _bytes(vector):
        values = array("f", vector)
        if sys.byteorder != "little":
            values.byteswap()
        return values.tobytes()

    async def ensure_index(self):
        if self._ready:
            return
        descriptor = self._descriptor()
        try:
            await self.redis.ft(self._index_name()).info()
        except ResponseError:
            try:
                await self.redis.ft(self._index_name()).create_index(
                    [
                        TagField("tenant_id"),
                        TagField("user_id"),
                        TagField("session_key"),
                        TagField("conversation_key"),
                        TagField("embedding_identity"),
                        NumericField("started_at_epoch", sortable=True),
                        NumericField("ended_at_epoch", sortable=True),
                        NumericField("chunk_no", sortable=True),
                        TextField("title", weight=2.0),
                        TextField("summary"),
                        TextField("topics_text"),
                        TextField("entities_text"),
                        TextField("exact_literals_text"),
                        VectorField(
                            "vector",
                            "HNSW",
                            {
                                "TYPE": "FLOAT32",
                                "DIM": descriptor.dimensions,
                                "DISTANCE_METRIC": "COSINE",
                                "M": self.settings.hnsw_m,
                                "EF_CONSTRUCTION": self.settings.hnsw_ef_construction,
                            },
                        ),
                    ],
                    definition=IndexDefinition(
                        prefix=[self._search_prefix()], index_type=IndexType.HASH
                    ),
                )
            except ResponseError as exc:
                if not _schema_field_already_exists(exc):
                    raise
        self._ready = True

    async def _project(self, passport):
        """Best-effort search projection: direct navigation never depends on it."""
        try:
            await self.ensure_index()
            mapping = {
                "passport_json": passport.model_dump_json(by_alias=True),
                "tenant_id": passport.tenant_id,
                "user_id": passport.user_id,
                "session_key": _session_key(passport.session_id),
                "conversation_key": _session_key(passport.conversation_id),
                "started_at_epoch": passport.started_at_epoch,
                "ended_at_epoch": passport.ended_at_epoch,
                "chunk_no": getattr(passport, "chunk_no", 0),
                "revision": passport.revision,
                "title": passport.title,
                "summary": passport.summary,
                "topics_text": " ".join(passport.topics),
                "entities_text": " ".join(passport.entities),
                "exact_literals_text": " ".join(passport.exact_literals),
            }
            embedded = await self.embeddings.embed_document_result(
                "\n".join(
                    [
                        passport.title,
                        passport.summary,
                        *passport.topics,
                        *passport.entities,
                    ]
                ),
                route_name=self.settings.embedding_route,
            )
            if embedded.descriptor.identity != self._descriptor().identity:
                raise ValueError("embedding_projection_identity_mismatch")
            mapping["vector"] = self._bytes(embedded.vector)
            mapping["embedding_identity"] = embedded.descriptor.identity
            identity = getattr(passport, "chunk_id", passport.session_id)
            key = self._search_prefix() + _session_key(identity)
            async with self.redis.pipeline(transaction=True) as pipe:
                await pipe.watch(key)
                current = await pipe.hget(key, "revision")
                if current and int(current) > passport.revision:
                    return True
                pipe.multi()
                pipe.hset(key, mapping=mapping)
                await pipe.execute()
            return True
        except Exception as exc:
            logger.warning(
                "PASSPORT_SEARCH_PROJECTION_UNAVAILABLE type=%s", type(exc).__name__
            )
            return False

    async def get(self, identity):
        raw = await self.canonical.hget(self._key(identity), "passport_json")
        return self.passport_model.model_validate_json(self._text(raw)) if raw else None

    async def _save(self, passport, identity, *, immutable, manifest_key=None):
        key = self._key(identity)
        for _ in range(4):
            try:
                async with self.canonical.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    raw = await pipe.hget(key, "passport_json")
                    existing = (
                        self.passport_model.model_validate_json(self._text(raw))
                        if raw
                        else None
                    )
                    if existing:
                        if immutable and existing.content_hash != passport.content_hash:
                            raise SegmentConflictError("segment_source_hash_conflict")
                        if immutable and existing.archive_status == "complete":
                            return existing
                        if not immutable and existing.revision > passport.revision:
                            return existing
                        if (
                            not immutable
                            and existing.revision == passport.revision
                            and existing.source_segments != passport.source_segments
                        ):
                            raise SegmentConflictError(
                                "session_projection_revision_conflict"
                            )
                        if immutable:
                            passport.revision = existing.revision + 1
                    pipe.multi()
                    pipe.hset(
                        key,
                        mapping={
                            "passport_json": passport.model_dump_json(by_alias=True),
                            "content_hash": passport.content_hash,
                        },
                    )
                    if manifest_key:
                        pipe.hset(
                            manifest_key, passport.chunk_id, str(passport.chunk_no)
                        )
                    await pipe.execute()
                return passport
            except WatchError:
                continue
        raise RuntimeError("passport_write_concurrency_limit")

    async def search(
        self,
        query_text,
        *,
        tenant_id,
        user_id,
        session_id=None,
        exclude_session_id=None,
        conversation_id=None,
        limit=None,
        started_after=None,
        ended_before=None,
        tags=None,
    ):
        """Hybrid lookup with exact scope filters; canonical fallback survives outages."""
        limit = limit or getattr(self.options, "search_limit", 5)
        candidates = {}
        filters = [f"@tenant_id:{{{_tag(tenant_id)}}}", f"@user_id:{{{_tag(user_id)}}}"]
        if session_id:
            filters.append(f"@session_key:{{{_session_key(session_id)}}}")
        if exclude_session_id:
            filters.append(f"-@session_key:{{{_session_key(exclude_session_id)}}}")
        if conversation_id:
            filters.append(f"@conversation_key:{{{_session_key(conversation_id)}}}")
        if started_after is not None:
            filters.append(f"@ended_at_epoch:[{int(started_after)} +inf]")
        if ended_before is not None:
            filters.append(f"@started_at_epoch:[-inf {int(ended_before)}]")
        base = " ".join(filters)
        count = max(limit, self.settings.retrieval_candidate_k)
        try:
            await self.ensure_index()
            embedded = await self.embeddings.embed_query_result(
                query_text, route_name=self.settings.embedding_route
            )
            result = await self.redis.ft(self._index_name()).search(
                Query(f"({base})=>[KNN {count} @vector $query_vector AS distance]")
                .sort_by("distance")
                .paging(0, count)
                .return_fields("passport_json", "distance")
                .dialect(2),
                query_params={"query_vector": self._bytes(embedded.vector)},
            )
            for doc in result.docs:
                item = self.passport_model.model_validate_json(
                    self._text(doc.passport_json)
                )
                candidates[getattr(item, "chunk_id", item.session_id)] = (
                    item,
                    max(0.0, 1.0 - float(doc.distance)),
                )
            lexical = _text_search_filter(" ".join([query_text, *(tags or [])]))
            if lexical:
                result = await self.redis.ft(self._index_name()).search(
                    Query(f"{base} {lexical}")
                    .paging(0, count)
                    .return_fields("passport_json")
                    .dialect(2)
                )
                for doc in result.docs:
                    item = self.passport_model.model_validate_json(
                        self._text(doc.passport_json)
                    )
                    key = getattr(item, "chunk_id", item.session_id)
                    candidates[key] = (item, candidates.get(key, (item, 0.0))[1] + 0.3)
        except Exception as exc:
            logger.info(
                "PASSPORT_SEARCH_CANONICAL_FALLBACK type=%s", type(exc).__name__
            )
        # Index results are candidates, never authoritative state or access decisions.
        verified = []
        for item, score in candidates.values():
            if (
                item.tenant_id != tenant_id
                or item.user_id != user_id
                or session_id
                and item.session_id != session_id
                or conversation_id
                and item.conversation_id != conversation_id
            ):
                continue
            canonical = await self.get(getattr(item, "chunk_id", item.session_id))
            if (
                canonical
                and canonical.tenant_id == tenant_id
                and canonical.user_id == user_id
                and (
                    not conversation_id or canonical.conversation_id == conversation_id
                )
                and (not session_id or canonical.session_id == session_id)
                and (started_after is None or canonical.ended_at_epoch >= started_after)
                and (ended_before is None or canonical.started_at_epoch <= ended_before)
            ):
                verified.append((canonical, score))
        # Literal matching also covers numeric identifiers omitted by Redis TEXT
        # tokenization, and is independent of embedding or index health.
        exact = []
        for item in await self._scoped_records(
            tenant_id, user_id, session_id, conversation_id
        ):
            if (
                (started_after is None or item.ended_at_epoch >= started_after)
                and (ended_before is None or item.started_at_epoch <= ended_before)
                and any(
                    value and value.casefold() in query_text.casefold()
                    for value in item.exact_literals
                )
            ):
                exact.append(item)
        exact_ids = {getattr(item, "chunk_id", item.session_id) for item in exact}
        verified = [
            (
                item,
                score + 2.0
                if getattr(item, "chunk_id", item.session_id) in exact_ids
                else score,
            )
            for item, score in verified
        ]
        found_ids = {getattr(item, "chunk_id", item.session_id) for item, _ in verified}
        verified.extend(
            (item, 2.0)
            for item in exact
            if getattr(item, "chunk_id", item.session_id) not in found_ids
        )
        if not verified:
            terms = set(_text_query(query_text).casefold().split("|")) - {""}
            for item in await self._scoped_records(
                tenant_id, user_id, session_id, conversation_id
            ):
                if started_after is not None and item.ended_at_epoch < started_after:
                    continue
                if ended_before is not None and item.started_at_epoch > ended_before:
                    continue
                text = " ".join(
                    [
                        item.title,
                        item.summary,
                        *item.topics,
                        *item.entities,
                        *item.exact_literals,
                    ]
                ).casefold()
                score = sum(term in text for term in terms)
                verified.append((item, float(score)))
        if exclude_session_id:
            verified = [
                (item, score)
                for item, score in verified
                if item.session_id != exclude_session_id
            ]
        verified.sort(key=lambda pair: (-pair[1], -pair[0].ended_at_epoch))
        return [item for item, _ in verified[:limit]]

    async def _scoped_records(self, tenant_id, user_id, session_id, conversation_id):
        items = []
        async for key in self.canonical.scan_iter(
            match=self._prefix() + "*", count=100
        ):
            if ":search:" in self._text(key):
                continue
            raw = await self.canonical.hget(key, "passport_json")
            if not raw:
                continue
            item = self.passport_model.model_validate_json(self._text(raw))
            if (
                item.tenant_id == tenant_id
                and item.user_id == user_id
                and (not session_id or item.session_id == session_id)
                and (not conversation_id or item.conversation_id == conversation_id)
            ):
                items.append(item)
        return items


class ConversationSegmentStore(_PassportStorage):
    passport_model = SegmentPassport

    def _manifest_key(self, session_id):
        return f"nerdush:session-segments:{self.settings.schema_version}:{_session_key(session_id)}"

    async def upsert(self, passport, records):
        if transcript_content_hash(records) != passport.content_hash:
            raise SegmentConflictError("segment_source_hash_mismatch")
        return await self._save(
            passport,
            passport.chunk_id,
            immutable=True,
            manifest_key=self._manifest_key(passport.session_id),
        )

    async def transcript(self, chunk_id):
        passport = await self.get(chunk_id)
        if passport is None or self.sessions is None:
            return []
        records = await self.sessions.load_records(
            passport.thread_id,
            passport.message_seq_from - 1,
            passport.message_seq_to - 1,
        )
        if transcript_content_hash(records) != passport.content_hash:
            raise SegmentConflictError("segment_transcript_integrity_failed")
        return records

    async def transcript_location(self, chunk_id):
        return "session_repository" if await self.get(chunk_id) else "unknown"

    async def session_chunks(self, tenant_id, user_id, session_id):
        keys = await self.canonical.hkeys(self._manifest_key(session_id))
        items = [await self.get(self._text(key)) for key in keys]
        return sorted(
            (
                item
                for item in items
                if item
                and item.tenant_id == tenant_id
                and item.user_id == user_id
                and item.session_id == session_id
            ),
            key=lambda item: item.chunk_no,
        )

    async def latest(self, tenant_id, user_id, *, limit=10):
        return await self.search("", tenant_id=tenant_id, user_id=user_id, limit=limit)

    async def delete_scope(self, *, tenant_id, user_id, session_id=None):
        items = await self._scoped_records(tenant_id, user_id, session_id, None)
        keys = [self._key(item.chunk_id) for item in items]
        if keys:
            await self.canonical.delete(*keys)
        return len(keys)


class SessionPassportStore(_PassportStorage):
    passport_model = SessionPassport

    async def upsert(self, passport):
        return await self._save(passport, passport.session_id, immutable=False)


def build_passport(
    *,
    records,
    tenant_id,
    user_id,
    session_id,
    thread_id,
    chunk_no,
    close_reason,
    summary,
    summary_origin,
    archive_status,
    previous=None,
    topology_refs=None,
):
    if not records:
        raise ValueError("cannot_build_empty_segment")
    started, ended = (
        float(records[0].created_at or time.time()),
        float(records[-1].created_at or time.time()),
    )
    events, errors = validate_events(
        summary.events,
        records,
        {e.event_id for e in previous.events} if previous else set(),
        previous_scopes={e.event_id: e.scope for e in previous.events} if previous else {},
    )
    errors = list(dict.fromkeys([*summary._extraction_errors, *errors]))
    refs = extract_literal_refs(records)
    # Model values enter the registry only if they occur verbatim in a source.
    literals = list(
        dict.fromkeys(
            [r.value for r in refs]
            + [
                value
                for value in summary.exact_literals
                if any(value in row.content for row in records)
            ]
        )
    )
    return SegmentPassport(
        chunk_id=f"{session_id}:{chunk_no:04d}",
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        thread_id=thread_id,
        conversation_id=thread_id.rsplit(":", 1)[0],
        chunk_no=chunk_no,
        started_at=_iso(started),
        ended_at=_iso(ended),
        started_at_epoch=int(started),
        ended_at_epoch=int(ended),
        message_seq_from=records[0].seq,
        message_seq_to=records[-1].seq,
        previous_chunk_id=f"{session_id}:{chunk_no - 1:04d}" if chunk_no > 1 else None,
        next_chunk_id=f"{session_id}:{chunk_no + 1:04d}"
        if close_reason == "context_budget"
        else None,
        close_reason=close_reason,
        title=_redact_derived(summary.title),
        summary=_redact_derived(summary.summary),
        topics=[_redact_derived(x) for x in summary.topics],
        entities=[_redact_derived(x) for x in summary.entities],
        exact_literals=literals,
        open_questions=[_redact_derived(x) for x in summary.open_questions],
        events=events,
        literal_refs=refs,
        topology_refs=topology_refs or [],
        extraction_errors=errors,
        content_hash=transcript_content_hash(records),
        transcript_ref=TranscriptReference(
            from_seq=records[0].seq, to_seq=records[-1].seq
        ),
        summary_origin=summary_origin,
        archive_status="partial" if errors else archive_status,
    )

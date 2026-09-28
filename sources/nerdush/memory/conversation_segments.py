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

from pydantic import BaseModel, Field, create_model
from redis.asyncio import Redis
from redis.commands.search.field import NumericField, TagField, TextField, VectorField
from redis.commands.search.index_definition import IndexDefinition, IndexType
from redis.commands.search.query import Query
from redis.exceptions import ResponseError

from nerdush.config import (
    ConversationSegmentSettings,
    LiteralExtractionSettings,
    ModelCandidate,
    SegmentSummarySettings,
    SessionPassportSettings,
    SessionSummarySchemaSettings,
    SummarySchemaSettings,
)
from nerdush.models import EmbeddingRegistry, ModelRegistry

from .session_records import SessionMessageRecord

logger = logging.getLogger(__name__)

_SECRET_PATTERNS = (
    re.compile(r"(?i)(password|passwd|token|api[_-]?key|secret)\s*[:=]\s*\S+"),
    re.compile(r"\b(?:sk|fw)_[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{20,}\b"),
)

CloseReason = Literal["context_budget", "explicit_end", "inactivity", "new_session"]


# Produce iso for conversation persistence.
def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat().replace("+00:00", "Z")


def _session_key(session_id: str) -> str:
    """Return a RedisSearch-safe exact-scope key for a session identifier."""

    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


# Check schema field already exists for conversation persistence.
def _schema_field_already_exists(exc: ResponseError) -> bool:
    message = str(exc).lower()
    return "already" in message or "duplicate field in schema" in message


# Calculate the transcript content hash from records.
def transcript_content_hash(records: list[SessionMessageRecord]) -> str:
    canonical = [
        {
            "seq": row.seq,
            "id": row.id,
            "role": row.role,
            "content": row.content,
            "created_at": row.created_at,
        }
        for row in records
    ]
    payload = json.dumps(
        canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


class TranscriptReference(BaseModel):
    from_seq: int = Field(alias="from")
    to_seq: int = Field(alias="to")

    model_config = {"populate_by_name": True}


class SegmentPassport(BaseModel):
    chunk_id: str
    tenant_id: str
    user_id: str
    session_id: str
    thread_id: str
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
    content_hash: str
    transcript_ref: TranscriptReference
    summary_origin: str
    resolution_state: Literal["unknown"] = "unknown"
    archive_status: Literal["complete", "summary_unavailable"] = "complete"
    embedding_status: Literal["ready", "unavailable"] = "unavailable"

    # Compact prompt.
    def compact_prompt(self) -> str:
        details = {
            "chunk_id": self.chunk_id,
            "time": [self.started_at, self.ended_at],
            "title": self.title,
            "summary": self.summary,
            "topics": self.topics,
            "open_questions": self.open_questions,
            "message_refs": [self.message_seq_from, self.message_seq_to],
            "derived_context": True,
        }
        return json.dumps(details, ensure_ascii=False, separators=(",", ":"))


class SummaryBase(BaseModel):
    """Unconstrained shape shared by every summary schema.

    Concrete, length-constrained schemas are generated from configuration by
    build_summary_schema() so no field limit is hardcoded here.
    """

    title: str
    summary: str
    topics: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    exact_literals: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)


def build_summary_schema(
    name: str, limits: SummarySchemaSettings
) -> type[SummaryBase]:
    """Build a structured-output schema whose limits come from configuration."""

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


# Importable default-limit schemas. These preserve the public contract used by
# type hints and tests; the summarizers build their own variants at runtime
# from whatever limits the active configuration supplies.
SegmentSummary = build_summary_schema("SegmentSummary", SummarySchemaSettings())
SessionSummary = build_summary_schema("SessionSummary", SessionSummarySchemaSettings())


# --- Patch 3: session-level passport, produced once at session close ------

class SessionPassport(BaseModel):
    """One synthesized passport for the whole session.

    Produced exactly once, at session close, from the full raw transcript —
    never chained from intermediate SegmentPassport summaries. This is the
    single authoritative pass that is allowed to correct an earlier,
    since-disproven hypothesis, because it sees the entire session at once.
    Stored separately from SegmentPassport: it never overwrites or
    supersedes the immutable per-rollover segment records, and it lives in
    its own keyspace/index (see SessionPassportStore below).
    """

    session_id: str
    tenant_id: str
    user_id: str
    thread_id: str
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
    summary_origin: str
    archive_status: Literal["complete", "summary_unavailable", "truncated_input"] = "complete"
    embedding_status: Literal["ready", "unavailable"] = "unavailable"
    derived_context: Literal[True] = True

    # Compact prompt.
    def compact_prompt(self) -> str:
        details = {
            "session_id": self.session_id,
            "time": [self.started_at, self.ended_at],
            "title": self.title,
            "summary": self.summary,
            "topics": self.topics,
            "open_questions": self.open_questions,
            "message_refs": [self.message_seq_from, self.message_seq_to],
            "derived_context": True,
        }
        return json.dumps(details, ensure_ascii=False, separators=(",", ":"))


class SegmentSummarizer:
    """Structured-output summarization for segments and whole sessions.

    Both passes share one implementation; everything that differs (prompt,
    schema limits, model list, temperature, log profile, fallback text)
    comes from configuration rather than from constants in this module.
    """

    # Initialize SegmentSummarizer from the supplied settings and collaborators.
    def __init__(
        self,
        models: ModelRegistry,
        settings: ConversationSegmentSettings,
    ) -> None:
        self.models = models
        self.settings = settings

    @staticmethod
    def transcript(records: list[SessionMessageRecord]) -> str:
        """Render the raw transcript exactly as the summarizer sends it.

        Public so callers can size the prompt before deciding to make the
        call, without reaching into a private method.
        """

        return "\n".join(
            f"[{row.seq}] {row.role}: {row.content}" for row in records
        )

    # Backwards-compatible alias for existing callers/tests.
    _transcript = transcript

    def _candidates(self, model_names: list[str]):
        """Resolve an explicit model list, or fall back to the chat defaults.

        resolve_chat_candidates() appends defaults whenever the explicit
        request list is empty, so an unset list degrades to current behaviour.
        """

        return self.models.resolve_chat_candidates(
            [ModelCandidate(model=name) for name in model_names],
            append_defaults=not model_names,
        )

    # Produce token limits for conversation persistence.
    @staticmethod
    def _token_limits(max_tokens: int, retry_max_tokens: int) -> list[int]:
        limits = [max_tokens]
        if retry_max_tokens > max_tokens:
            limits.append(retry_max_tokens)
        return limits

    # Run the requested value.
    async def _run(
        self,
        records: list[SessionMessageRecord],
        *,
        schema: type[SummaryBase],
        prompt: str,
        transcript_header: str,
        model_names: list[str],
        temperature: float,
        log_profile: str,
        summary_max_tokens: int,
        summary_retry_max_tokens: int,
        fallback_title: str,
        fallback_title_max_chars: int,
        fallback_summary: str,
        literals: LiteralExtractionSettings,
    ) -> tuple[SummaryBase, str, str]:
        full_prompt = f"{prompt}\n\n{transcript_header}\n" + self.transcript(records)
        token_limits = self._token_limits(summary_max_tokens, summary_retry_max_tokens)
        failures: list[str] = []
        for candidate in self._candidates(model_names):
            for attempt, max_tokens in enumerate(token_limits, start=1):
                try:
                    # temperature/max_tokens are overridden for this call;
                    # everything else configured on the model definition
                    # (including extra_body reasoning/thinking flags) is a
                    # shallow-merge base in ModelRegistry.chat and survives.
                    model = self.models.chat(
                        candidate.model_name,
                        candidate.connection_name,
                        options={"temperature": temperature, "max_tokens": max_tokens},
                        log_profile=log_profile,
                    )
                    structured = model.with_structured_output(schema)
                    value = await structured.ainvoke(full_prompt)
                    driver = self.models.connection(candidate.connection_name).driver
                    origin = "local_llm" if driver == "ollama" else f"{driver}_llm"
                    return value, origin, "complete"
                except Exception as exc:
                    error_type = type(exc).__name__
                    failures.append(
                        f"{candidate.label}:{error_type}:max_tokens={max_tokens}"
                    )
                    retry_length_error = (
                        error_type == "LengthFinishReasonError"
                        and attempt < len(token_limits)
                    )
                    logger.warning(
                        "Summarizer failed profile=%s candidate=%s error=%s "
                        "max_tokens=%d retry=%s",
                        log_profile,
                        candidate.label,
                        error_type,
                        max_tokens,
                        retry_length_error,
                    )
                    if retry_length_error:
                        continue
                    break
        first_user = next((row.content for row in records if row.role == "user"), "")
        first_line = first_user.strip().splitlines()
        title = (
            first_line[0][:fallback_title_max_chars] if first_line else ""
        ) or fallback_title
        summary = schema(
            title=title,
            summary=fallback_summary,
            exact_literals=_extract_literals(records, literals),
        )
        return summary, "deterministic_fallback", "summary_unavailable"

    # Produce summarize for conversation persistence.
    async def summarize(
        self, records: list[SessionMessageRecord]
    ) -> tuple[SummaryBase, str, str]:
        options: SegmentSummarySettings = self.settings.segment_summary
        return await self._run(
            records,
            schema=build_summary_schema("SegmentSummary", options.summary_schema),
            prompt=options.prompt,
            transcript_header=options.transcript_header,
            model_names=options.models,
            temperature=options.temperature,
            log_profile=options.log_profile,
            summary_max_tokens=options.summary_max_tokens,
            summary_retry_max_tokens=options.summary_retry_max_tokens,
            fallback_title=options.fallback_title,
            fallback_title_max_chars=options.fallback_title_max_chars,
            fallback_summary=options.fallback_summary,
            literals=self.settings.literal_extraction,
        )

    async def summarize_session(
        self, records: list[SessionMessageRecord]
    ) -> tuple[SummaryBase, str, str]:
        """One authoritative pass over the entire raw session transcript."""

        options: SessionPassportSettings = self.settings.session_passport
        return await self._run(
            records,
            schema=build_summary_schema("SessionSummary", options.summary_schema),
            prompt=options.prompt,
            transcript_header=options.transcript_header,
            model_names=options.models,
            temperature=options.temperature,
            log_profile=options.log_profile,
            summary_max_tokens=options.summary_max_tokens,
            summary_retry_max_tokens=options.summary_retry_max_tokens,
            fallback_title=options.fallback_title,
            fallback_title_max_chars=options.fallback_title_max_chars,
            fallback_summary=options.fallback_summary,
            literals=self.settings.literal_extraction,
        )



def _extract_literals(
    records: list[SessionMessageRecord],
    settings: LiteralExtractionSettings | None = None,
) -> list[str]:
    """Deterministic identifier extraction; pattern and cap come from config."""

    settings = settings or LiteralExtractionSettings()
    values: list[str] = []
    if settings.max_items <= 0:
        return values
    pattern = re.compile(settings.pattern)
    for row in records:
        for match in pattern.findall(row.content):
            if match not in values:
                values.append(match)
            if len(values) >= settings.max_items:
                return values
    return values


# Redact derived.
def _redact_derived(value: str) -> str:
    result = value
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub("[REDACTED]", result)
    return result


def _redis_mapping_value(value: object) -> object:
    """Convert Pydantic values to Redis-compatible hash field values."""

    # redis-py deliberately rejects bool even though bool is an int subclass.
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return value


class SegmentConflictError(RuntimeError):
    pass


class ConversationSegmentStore:
    """Durable immutable segment passports and transcripts in RedisSearch."""

    # Initialize ConversationSegmentStore from the supplied settings and collaborators.
    def __init__(
        self,
        redis: Redis,
        embeddings: EmbeddingRegistry,
        settings: ConversationSegmentSettings,
    ) -> None:
        self.redis = redis
        self.embeddings = embeddings
        self.settings = settings
        self._ready = False

    # Produce descriptor for conversation persistence.
    def _descriptor(self):
        return self.embeddings.descriptor(route_name=self.settings.embedding_route)

    # Produce index name for conversation persistence.
    def _index_name(self) -> str:
        return (
            f"idx:nerdush:{self.settings.index_namespace}:"
            f"{self.settings.schema_version}:{self._descriptor().index_suffix}"
        )

    # Produce prefix for conversation persistence.
    def _prefix(self) -> str:
        return (
            f"nerdush:{self.settings.key_namespace}:"
            f"{self.settings.schema_version}:{self._descriptor().index_suffix}:"
        )

    # Produce key for conversation persistence.
    def _key(self, chunk_id: str) -> str:
        return self._prefix() + hashlib.sha256(chunk_id.encode()).hexdigest()

    # Produce bytes for conversation persistence.
    @staticmethod
    def _bytes(vector: list[float]) -> bytes:
        values = array("f", vector)
        if sys.byteorder != "little":
            values.byteswap()
        return values.tobytes()

    # Produce text for conversation persistence.
    @staticmethod
    def _text(value: object) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    # Ensure index.
    async def ensure_index(self) -> None:
        if self._ready:
            return
        descriptor = self._descriptor()
        vector_options: dict[str, object] = {
            "TYPE": "FLOAT32",
            "DIM": descriptor.dimensions,
            "DISTANCE_METRIC": "COSINE",
            "M": self.settings.hnsw_m,
            "EF_CONSTRUCTION": self.settings.hnsw_ef_construction,
        }
        try:
            await self.redis.ft(self._index_name()).info()
        except ResponseError:
            try:
                await self.redis.ft(self._index_name()).create_index(
                    [
                        TagField("tenant_id"),
                        TagField("user_id"),
                        TagField("session_id"),
                        TagField("session_key"),
                        TagField("chunk_id"),
                        TagField("close_reason"),
                        TagField("embedding_identity"),
                        TagField("embedding_status"),
                        NumericField("chunk_no", sortable=True),
                        NumericField("started_at_epoch", sortable=True),
                        NumericField("ended_at_epoch", sortable=True),
                        NumericField("message_seq_from", sortable=True),
                        NumericField("message_seq_to", sortable=True),
                        TextField("title", weight=2.0),
                        TextField("summary", weight=1.0),
                        TextField("topics_text"),
                        TextField("entities_text"),
                        TextField("exact_literals_text"),
                        TagField("topics_tag", separator="|"),
                        TagField("entities_tag", separator="|"),
                        TagField("exact_literals_tag", separator="|"),
                        VectorField("vector", "HNSW", vector_options),
                    ],
                    definition=IndexDefinition(
                        prefix=[self._prefix()], index_type=IndexType.HASH
                    ),
                )
            except ResponseError as exc:
                if not any(
                    token in str(exc).lower()
                    for token in ("already exists", "index already exists")
                ):
                    raise
        else:
            try:
                await self.redis.execute_command(
                    "FT.ALTER", self._index_name(), "SCHEMA", "ADD",
                    "session_key", "TAG",
                )
            except ResponseError as exc:
                if not _schema_field_already_exists(exc):
                    logger.warning(
                        "Unable to add session_key to conversation index: %s", exc
                    )
        self._ready = True

    # Produce upsert for conversation persistence.
    async def upsert(
        self,
        passport: SegmentPassport,
        records: list[SessionMessageRecord],
    ) -> SegmentPassport:
        await self.ensure_index()
        key = self._key(passport.chunk_id)
        existing_hash = await self.redis.hget(key, "content_hash")
        if existing_hash:
            if self._text(existing_hash) != passport.content_hash:
                raise SegmentConflictError(
                    f"chunk {passport.chunk_id} already exists with another content hash"
                )
            existing = await self.get(passport.chunk_id)
            if existing is None:
                raise RuntimeError(f"corrupt segment record: {passport.chunk_id}")
            return existing

        transcript = json.dumps(
            [row.model_dump() for row in records],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        transcript_inline = len(transcript) <= self.settings.transcript_max_chars
        if not transcript_inline:
            # The immutable passport still points at the independent raw audit
            # range in SessionRepository; never fail/lose closure because one raw
            # turn is too large to duplicate safely into the vector DB.
            transcript = "[]"
        mapping: dict[str, object] = {
            **passport.model_dump(mode="json", by_alias=True),
            "session_key": _session_key(passport.session_id),
            "passport_json": passport.model_dump_json(by_alias=True),
            "transcript_json": transcript,
            "transcript_inline": "1" if transcript_inline else "0",
            "transcript_storage": (
                "redis_search_hash" if transcript_inline else "session_repository"
            ),
            "topics_text": " ".join(passport.topics),
            "entities_text": " ".join(passport.entities),
            "exact_literals_text": " ".join(passport.exact_literals),
            "topics_tag": "|".join(passport.topics),
            "entities_tag": "|".join(passport.entities),
            "exact_literals_tag": "|".join(passport.exact_literals),
            "embedding_identity": "unavailable",
        }
        mapping = {key_name: value for key_name, value in mapping.items() if value is not None}
        for key_name, value in list(mapping.items()):
            mapping[key_name] = _redis_mapping_value(value)

        try:
            embedded = await self.embeddings.embed_document_result(
                "\n".join(
                    [passport.title, passport.summary, *passport.topics, *passport.entities]
                ),
                route_name=self.settings.embedding_route,
            )
            mapping["vector"] = self._bytes(embedded.vector)
            mapping["embedding_identity"] = embedded.descriptor.identity
            mapping["embedding_status"] = "ready"
            passport.embedding_status = "ready"
            mapping["passport_json"] = passport.model_dump_json(by_alias=True)
        except Exception:
            logger.exception(
                "Segment embedding unavailable; storing raw archive chunk_id=%s",
                passport.chunk_id,
            )
            mapping["embedding_status"] = "unavailable"

        # HSET is atomic for this immutable record. Deterministic key + hash check
        # makes retries idempotent; callers serialize writers with a session lock.
        await self.redis.hset(key, mapping=mapping)
        return passport

    # Retrieve the requested value.
    async def get(self, chunk_id: str) -> SegmentPassport | None:
        raw = await self.redis.hget(self._key(chunk_id), "passport_json")
        if not raw:
            return None
        return SegmentPassport.model_validate_json(self._text(raw))

    # Produce transcript for conversation persistence.
    async def transcript(self, chunk_id: str) -> list[SessionMessageRecord]:
        raw = await self.redis.hget(self._key(chunk_id), "transcript_json")
        if not raw:
            return []
        return [SessionMessageRecord.model_validate(item) for item in json.loads(self._text(raw))]

    # Produce transcript location for conversation persistence.
    async def transcript_location(self, chunk_id: str) -> str:
        raw = await self.redis.hget(self._key(chunk_id), "transcript_storage")
        return self._text(raw) if raw else "unknown"

    # Produce session chunks for conversation persistence.
    async def session_chunks(
        self, tenant_id: str, user_id: str, session_id: str
    ) -> list[SegmentPassport]:
        await self.ensure_index()
        query = Query(
            f"@tenant_id:{{{_tag(tenant_id)}}} @user_id:{{{_tag(user_id)}}} "
            f"@session_key:{{{_session_key(session_id)}}}"
        ).sort_by("chunk_no", asc=True).paging(0, 10_000).return_fields("passport_json")
        result = await self.redis.ft(self._index_name()).search(query)
        items = [
            SegmentPassport.model_validate_json(self._text(doc.passport_json))
            for doc in result.docs
        ]
        if items:
            return items

        # Compatibility path for immutable records written before session_key
        # was introduced. The raw composite session_id is never sent to
        # RedisSearch; exact matching is done after loading the bounded result.
        legacy_query = Query(
            f"@tenant_id:{{{_tag(tenant_id)}}} @user_id:{{{_tag(user_id)}}}"
        ).sort_by("chunk_no", asc=True).paging(0, 10_000).return_fields("passport_json")
        legacy = await self.redis.ft(self._index_name()).search(legacy_query)
        return [
            item
            for item in (
                SegmentPassport.model_validate_json(self._text(doc.passport_json))
                for doc in legacy.docs
            )
            if item.session_id == session_id
        ]

    # Produce latest for conversation persistence.
    async def latest(
        self, tenant_id: str, user_id: str, *, limit: int = 10
    ) -> list[SegmentPassport]:
        await self.ensure_index()
        query = Query(
            f"@tenant_id:{{{_tag(tenant_id)}}} @user_id:{{{_tag(user_id)}}}"
        ).sort_by("ended_at_epoch", asc=False).paging(0, limit).return_fields("passport_json")
        result = await self.redis.ft(self._index_name()).search(query)
        return [
            SegmentPassport.model_validate_json(self._text(doc.passport_json))
            for doc in result.docs
        ]

    async def delete_scope(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str | None = None,
    ) -> int:
        """Explicit retention/deletion primitive; never called by the janitor."""

        await self.ensure_index()
        filters = [
            f"@tenant_id:{{{_tag(tenant_id)}}}",
            f"@user_id:{{{_tag(user_id)}}}",
        ]
        if session_id:
            filters.append(f"@session_key:{{{_session_key(session_id)}}}")
        result = await self.redis.ft(self._index_name()).search(
            Query(" ".join(filters)).paging(0, 10_000).no_content()
        )
        keys = [doc.id for doc in result.docs]
        return int(await self.redis.delete(*keys)) if keys else 0

    # Search for the requested value.
    async def search(
        self,
        query_text: str,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str | None,
        limit: int = 5,
        started_after: int | None = None,
        ended_before: int | None = None,
        tags: list[str] | None = None,
    ) -> list[SegmentPassport]:
        await self.ensure_index()
        filters = [
            f"@tenant_id:{{{_tag(tenant_id)}}}",
            f"@user_id:{{{_tag(user_id)}}}",
        ]
        if session_id:
            filters.append(f"@session_key:{{{_session_key(session_id)}}}")
        if started_after is not None:
            filters.append(f"@ended_at_epoch:[{int(started_after)} +inf]")
        if ended_before is not None:
            filters.append(f"@started_at_epoch:[-inf {int(ended_before)}]")
        for tag in tags or []:
            escaped_tag = _tag(tag)
            filters.append(
                f"(@topics_tag:{{{escaped_tag}}}|@entities_tag:{{{escaped_tag}}}|"
                f"@exact_literals_tag:{{{escaped_tag}}})"
            )
        base = " ".join(filters)
        candidates: dict[str, tuple[SegmentPassport, float]] = {}
        candidate_limit = max(limit, self.settings.retrieval_candidate_k)
        try:
            embedded = await self.embeddings.embed_query_result(
                query_text, route_name=self.settings.embedding_route
            )
            redis_query = Query(
                f"({base})=>[KNN {max(limit, self.settings.retrieval_candidate_k)} "
                "@vector $query_vector EF_RUNTIME $ef_runtime AS distance]"
            ).sort_by("distance").paging(0, candidate_limit).return_fields("passport_json", "distance").dialect(2)
            vector_result = await self.redis.ft(self._index_name()).search(
                redis_query,
                query_params={
                    "query_vector": self._bytes(embedded.vector),
                    "ef_runtime": self.settings.hnsw_ef_runtime,
                },
            )
            for doc in vector_result.docs:
                item = SegmentPassport.model_validate_json(
                    self._text(doc.passport_json)
                )
                similarity = max(0.0, 1.0 - float(doc.distance))
                candidates[item.chunk_id] = (
                    item, similarity * self.settings.score_weights.vector
                )
        except Exception:
            logger.exception("Segment vector retrieval failed; falling back to text")
        text_filter = _text_search_filter(query_text)
        if text_filter:
            try:
                text_result = await self.redis.ft(self._index_name()).search(
                    Query(f"{base} {text_filter}")
                    .paging(0, candidate_limit)
                    .dialect(2)
                    .return_fields("passport_json")
                )
                for rank, doc in enumerate(text_result.docs):
                    item = SegmentPassport.model_validate_json(
                        self._text(doc.passport_json)
                    )
                    current = candidates.get(item.chunk_id, (item, 0.0))[1]
                    text_score = self.settings.score_weights.text * (
                        1.0 - rank / max(1, candidate_limit)
                    )
                    candidates[item.chunk_id] = (item, current + text_score)
            except Exception:
                logger.exception("Segment text retrieval failed")
        if not candidates:
            # An empty query still supports exact scope/time + recency retrieval.
            recent = await self.redis.ft(self._index_name()).search(
                Query(base)
                .sort_by("ended_at_epoch", asc=False)
                .paging(0, candidate_limit)
                .return_fields("passport_json")
            )
            for doc in recent.docs:
                item = SegmentPassport.model_validate_json(
                    self._text(doc.passport_json)
                )
                candidates[item.chunk_id] = (item, 0.0)
        newest = max(
            (item.ended_at_epoch for item, _ in candidates.values()), default=0
        )
        oldest = min(
            (item.ended_at_epoch for item, _ in candidates.values()), default=newest
        )
        span = max(1, newest - oldest)
        ranked = sorted(
            (
                (
                    item,
                    score
                    + self.settings.score_weights.recency
                    * ((item.ended_at_epoch - oldest) / span),
                )
                for item, score in candidates.values()
            ),
            key=lambda pair: (-pair[1], -pair[0].ended_at_epoch, pair[0].chunk_id),
        )
        return [item for item, _ in ranked[:limit]]


# --- Patch 3: separate store for SessionPassport ---------------------------

class SessionPassportStore:
    """Durable, once-per-session synthesized passports in RedisSearch.

    Deliberately a sibling of ConversationSegmentStore, not an extension of
    it: SessionPassport records live in their own index/keyspace so that
    the existing per-segment vector index (fine-grained, per rollover
    window) and this one (coarse, one vector per closed session) can be
    queried independently and never collide on keys.
    """

    # Initialize SessionPassportStore from the supplied settings and collaborators.
    def __init__(
        self,
        redis: Redis,
        embeddings: EmbeddingRegistry,
        settings: ConversationSegmentSettings,
    ) -> None:
        self.redis = redis
        self.embeddings = embeddings
        self.settings = settings
        self.options = settings.session_passport
        self._ready = False

    # Produce descriptor for conversation persistence.
    def _descriptor(self):
        return self.embeddings.descriptor(route_name=self.settings.embedding_route)

    # Produce index name for conversation persistence.
    def _index_name(self) -> str:
        return (
            f"idx:nerdush:{self.options.index_namespace}:"
            f"{self.options.schema_version}:{self._descriptor().index_suffix}"
        )

    # Produce prefix for conversation persistence.
    def _prefix(self) -> str:
        return (
            f"nerdush:{self.options.key_namespace}:"
            f"{self.options.schema_version}:{self._descriptor().index_suffix}:"
        )

    # Produce key for conversation persistence.
    def _key(self, session_id: str) -> str:
        return self._prefix() + hashlib.sha256(session_id.encode()).hexdigest()

    # Produce bytes for conversation persistence.
    @staticmethod
    def _bytes(vector: list[float]) -> bytes:
        values = array("f", vector)
        if sys.byteorder != "little":
            values.byteswap()
        return values.tobytes()

    # Produce text for conversation persistence.
    @staticmethod
    def _text(value: object) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    # Ensure index.
    async def ensure_index(self) -> None:
        if self._ready:
            return
        descriptor = self._descriptor()
        vector_options: dict[str, object] = {
            "TYPE": "FLOAT32",
            "DIM": descriptor.dimensions,
            "DISTANCE_METRIC": "COSINE",
            "M": self.settings.hnsw_m,
            "EF_CONSTRUCTION": self.settings.hnsw_ef_construction,
        }
        try:
            await self.redis.ft(self._index_name()).info()
        except ResponseError:
            try:
                await self.redis.ft(self._index_name()).create_index(
                    [
                        TagField("tenant_id"),
                        TagField("user_id"),
                        TagField("session_id"),
                        TagField("session_key"),
                        TagField("close_reason"),
                        TagField("embedding_identity"),
                        TagField("embedding_status"),
                        NumericField("started_at_epoch", sortable=True),
                        NumericField("ended_at_epoch", sortable=True),
                        TextField("title", weight=2.0),
                        TextField("summary", weight=1.0),
                        TextField("topics_text"),
                        TextField("entities_text"),
                        TextField("exact_literals_text"),
                        TagField("topics_tag", separator="|"),
                        TagField("entities_tag", separator="|"),
                        TagField("exact_literals_tag", separator="|"),
                        VectorField("vector", "HNSW", vector_options),
                    ],
                    definition=IndexDefinition(
                        prefix=[self._prefix()], index_type=IndexType.HASH
                    ),
                )
            except ResponseError as exc:
                if not any(
                    token in str(exc).lower()
                    for token in ("already exists", "index already exists")
                ):
                    raise
        else:
            try:
                await self.redis.execute_command(
                    "FT.ALTER", self._index_name(), "SCHEMA", "ADD",
                    "session_key", "TAG",
                )
            except ResponseError as exc:
                if not _schema_field_already_exists(exc):
                    logger.warning(
                        "Unable to add session_key to passport index: %s", exc
                    )
        self._ready = True

    # Produce upsert for conversation persistence.
    async def upsert(self, passport: SessionPassport) -> SessionPassport:
        await self.ensure_index()
        key = self._key(passport.session_id)
        # Session close happens once under the lifecycle lock, but stay
        # idempotent against retries after a partial failure: never
        # overwrite an already-finalized passport.
        existing_raw = await self.redis.hget(key, "passport_json")
        if existing_raw:
            return SessionPassport.model_validate_json(self._text(existing_raw))

        mapping: dict[str, object] = {
            **passport.model_dump(mode="json", by_alias=True),
            "session_key": _session_key(passport.session_id),
            "passport_json": passport.model_dump_json(by_alias=True),
            "topics_text": " ".join(passport.topics),
            "entities_text": " ".join(passport.entities),
            "exact_literals_text": " ".join(passport.exact_literals),
            "topics_tag": "|".join(passport.topics),
            "entities_tag": "|".join(passport.entities),
            "exact_literals_tag": "|".join(passport.exact_literals),
            "embedding_identity": "unavailable",
        }
        mapping = {k: v for k, v in mapping.items() if v is not None}
        for key_name, value in list(mapping.items()):
            mapping[key_name] = _redis_mapping_value(value)

        try:
            embedded = await self.embeddings.embed_document_result(
                "\n".join(
                    [passport.title, passport.summary, *passport.topics, *passport.entities]
                ),
                route_name=self.settings.embedding_route,
            )
            mapping["vector"] = self._bytes(embedded.vector)
            mapping["embedding_identity"] = embedded.descriptor.identity
            mapping["embedding_status"] = "ready"
            passport.embedding_status = "ready"
            mapping["passport_json"] = passport.model_dump_json(by_alias=True)
        except Exception:
            logger.exception(
                "Session passport embedding unavailable; storing without a "
                "vector session_id=%s",
                passport.session_id,
            )
            mapping["embedding_status"] = "unavailable"

        await self.redis.hset(key, mapping=mapping)
        return passport

    # Retrieve the requested value.
    async def get(self, session_id: str) -> SessionPassport | None:
        raw = await self.redis.hget(self._key(session_id), "passport_json")
        if not raw:
            return None
        return SessionPassport.model_validate_json(self._text(raw))

    async def search(
        self,
        query_text: str,
        *,
        tenant_id: str,
        user_id: str,
        limit: int | None = None,
        started_after: int | None = None,
        ended_before: int | None = None,
    ) -> list[SessionPassport]:
        """Cross-session semantic search over closed-session passports only.

        Mirrors ConversationSegmentStore.search()'s hybrid scoring (vector +
        text + recency), scoped one level coarser: sessions, not segments.
        """

        await self.ensure_index()
        limit = self.options.search_limit if limit is None else limit
        filters = [
            f"@tenant_id:{{{_tag(tenant_id)}}}",
            f"@user_id:{{{_tag(user_id)}}}",
        ]
        if started_after is not None:
            filters.append(f"@ended_at_epoch:[{int(started_after)} +inf]")
        if ended_before is not None:
            filters.append(f"@started_at_epoch:[-inf {int(ended_before)}]")
        base = " ".join(filters)
        candidate_limit = max(limit, self.settings.retrieval_candidate_k)
        candidates: dict[str, tuple[SessionPassport, float]] = {}
        try:
            embedded = await self.embeddings.embed_query_result(
                query_text, route_name=self.settings.embedding_route
            )
            redis_query = Query(
                f"({base})=>[KNN {candidate_limit} @vector $query_vector "
                "EF_RUNTIME $ef_runtime AS distance]"
            ).sort_by("distance").paging(0, candidate_limit).return_fields(
                "passport_json", "distance"
            ).dialect(2)
            vector_result = await self.redis.ft(self._index_name()).search(
                redis_query,
                query_params={
                    "query_vector": self._bytes(embedded.vector),
                    "ef_runtime": self.settings.hnsw_ef_runtime,
                },
            )
            for doc in vector_result.docs:
                item = SessionPassport.model_validate_json(self._text(doc.passport_json))
                similarity = max(0.0, 1.0 - float(doc.distance))
                candidates[item.session_id] = (
                    item, similarity * self.options.score_weights.vector
                )
        except Exception:
            logger.exception("Session passport vector retrieval failed; falling back to text")
        text_filter = _text_search_filter(query_text)
        if text_filter:
            try:
                text_result = await self.redis.ft(self._index_name()).search(
                    Query(f"{base} {text_filter}")
                    .paging(0, candidate_limit)
                    .dialect(2)
                    .return_fields("passport_json")
                )
                for rank, doc in enumerate(text_result.docs):
                    item = SessionPassport.model_validate_json(self._text(doc.passport_json))
                    current = candidates.get(item.session_id, (item, 0.0))[1]
                    text_score = self.options.score_weights.text * (
                        1.0 - rank / max(1, candidate_limit)
                    )
                    candidates[item.session_id] = (item, current + text_score)
            except Exception:
                logger.exception("Session passport text retrieval failed")
        if not candidates:
            recent = await self.redis.ft(self._index_name()).search(
                Query(base)
                .sort_by("ended_at_epoch", asc=False)
                .paging(0, candidate_limit)
                .return_fields("passport_json")
            )
            for doc in recent.docs:
                item = SessionPassport.model_validate_json(self._text(doc.passport_json))
                candidates[item.session_id] = (item, 0.0)
        newest = max((item.ended_at_epoch for item, _ in candidates.values()), default=0)
        oldest = min((item.ended_at_epoch for item, _ in candidates.values()), default=newest)
        span = max(1, newest - oldest)
        ranked = sorted(
            (
                (
                    item,
                    score
                    + self.options.score_weights.recency
                    * ((item.ended_at_epoch - oldest) / span),
                )
                for item, score in candidates.values()
            ),
            key=lambda pair: (-pair[1], -pair[0].ended_at_epoch, pair[0].session_id),
        )
        return [item for item, _ in ranked[:limit]]


# Build session passport.
def build_session_passport(
    *,
    records: list[SessionMessageRecord],
    tenant_id: str,
    user_id: str,
    session_id: str,
    thread_id: str,
    close_reason: CloseReason,
    summary: SummaryBase,
    summary_origin: str,
    archive_status: str,
) -> SessionPassport:
    if not records:
        raise ValueError("cannot build a session passport without messages")
    started = float(records[0].created_at or time.time())
    ended = float(records[-1].created_at or started)
    return SessionPassport(
        session_id=session_id,
        tenant_id=tenant_id,
        user_id=user_id,
        thread_id=thread_id,
        started_at=_iso(started),
        ended_at=_iso(ended),
        started_at_epoch=int(started),
        ended_at_epoch=int(ended),
        message_seq_from=records[0].seq,
        message_seq_to=records[-1].seq,
        close_reason=close_reason,
        title=_redact_derived(summary.title),
        summary=_redact_derived(summary.summary),
        topics=[_redact_derived(value) for value in summary.topics],
        entities=[_redact_derived(value) for value in summary.entities],
        exact_literals=[_redact_derived(value) for value in summary.exact_literals],
        open_questions=[_redact_derived(value) for value in summary.open_questions],
        summary_origin=summary_origin,
        archive_status=archive_status,
    )


# Build passport.
def build_passport(
    *,
    records: list[SessionMessageRecord],
    tenant_id: str,
    user_id: str,
    session_id: str,
    thread_id: str,
    chunk_no: int,
    close_reason: CloseReason,
    summary: SummaryBase,
    summary_origin: str,
    archive_status: str,
) -> SegmentPassport:
    if not records:
        raise ValueError("cannot build a segment passport without messages")
    started = float(records[0].created_at or time.time())
    ended = float(records[-1].created_at or started)
    return SegmentPassport(
        chunk_id=f"{session_id}:{chunk_no:04d}",
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        thread_id=thread_id,
        chunk_no=chunk_no,
        started_at=_iso(started),
        ended_at=_iso(ended),
        started_at_epoch=int(started),
        ended_at_epoch=int(ended),
        message_seq_from=records[0].seq,
        message_seq_to=records[-1].seq,
        previous_chunk_id=(f"{session_id}:{chunk_no - 1:04d}" if chunk_no > 1 else None),
        next_chunk_id=(
            f"{session_id}:{chunk_no + 1:04d}"
            if close_reason == "context_budget"
            else None
        ),
        close_reason=close_reason,
        title=_redact_derived(summary.title),
        summary=_redact_derived(summary.summary),
        topics=[_redact_derived(value) for value in summary.topics],
        entities=[_redact_derived(value) for value in summary.entities],
        exact_literals=[_redact_derived(value) for value in summary.exact_literals],
        open_questions=[_redact_derived(value) for value in summary.open_questions],
        content_hash=transcript_content_hash(records),
        transcript_ref=TranscriptReference(from_seq=records[0].seq, to_seq=records[-1].seq),
        summary_origin=summary_origin,
        archive_status=archive_status,
    )


# Produce tag for conversation persistence.
def _tag(value: str) -> str:
    return re.sub(r"([\\,\.<>\{\}\[\]\"':;!@#$%^&*\(\)\-\+=~ ])", r"\\\1", value)


# Produce text query for conversation persistence.
def _text_query(value: str) -> str:
    # TEXT queries use plain lexical tokens. TAG escaping is deliberately not
    # reused here: punctuation-heavy escaping creates invalid RediSearch
    # expressions for numeric IDs and UUIDs. Purely numeric tokens are
    # intentionally omitted: user/chat IDs are already represented by scoped
    # TAG filters and should not enter lexical ranking.
    words = [
        word
        for word in re.findall(r"[\w]+", value, flags=re.UNICODE)
        if not word.isdecimal()
    ][:16]
    return "|".join(words)


# Produce text search filter for conversation persistence.
def _text_search_filter(value: str) -> str:
    terms = _text_query(value)
    if not terms:
        # A wildcard cannot be combined with the scope filters in ``base``;
        # callers skip the TEXT request and use vector/recency search instead.
        return ""
    fields = (
        "title",
        "summary",
        "topics_text",
        "entities_text",
        "exact_literals_text",
    )
    # A field modifier without parentheses applies only to the first OR term.
    # Keep every term scoped to its field and the outer OR scoped as one filter.
    return "(" + "|".join(f"@{field}:({terms})" for field in fields) + ")"

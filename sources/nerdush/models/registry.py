# Resolve configured chat models and provider clients for runtime use.

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import SystemMessage, HumanMessage
from langchain_core.language_models.chat_models import BaseChatModel

from nerdush.config import (
    ConnectionSettings,
    LLMDefaults,
    LLMLoggingSettings,
    ModelCandidate,
    ModelDefinition,
)
from nerdush.observability.llm_logging import (
    LLMLoggingCallback,
    current_request_id,
    redact_log_content,
    prompt_log_fields,
)

llm_logger = logging.getLogger("nerdush.llm")


class ModelConfigurationError(RuntimeError):
    pass


class GeminiInteractionStatusError(RuntimeError):
    """Gemini Interactions returned a terminal non-completed status."""

    # Initialize GeminiInteractionStatusError from the supplied settings and
    # collaborators.
    def __init__(
        self,
        status: str,
        *,
        output_chars: int,
        max_output_tokens: int,
    ) -> None:
        self.status = status
        self.output_chars = output_chars
        self.max_output_tokens = max_output_tokens
        super().__init__(
            "Gemini Interactions did not complete successfully: "
            f"status={status} "
            f"output_chars={output_chars} "
            f"max_output_tokens={max_output_tokens}"
        )


@dataclass(frozen=True, slots=True)
class ResolvedChatCandidate:
    model_name: str
    connection_name: str

    # Produce label for model selection and invocation.
    @property
    def label(self) -> str:
        return f"{self.model_name}@{self.connection_name}"


class ModelRegistry:
    """Builds models from independent model and connection definitions."""

    # Initialize ModelRegistry from the supplied settings and collaborators.
    def __init__(
        self,
        connections: dict[str, ConnectionSettings],
        models: dict[str, ModelDefinition],
        defaults: LLMDefaults,
        llm_logging: LLMLoggingSettings | None = None,
    ) -> None:
        self.connections = connections
        self.models = models
        self.defaults = defaults
        self.llm_logging = llm_logging or LLMLoggingSettings()
        self._chat_cache: dict[tuple[str, str, str, str], BaseChatModel] = {}

    # Produce model for model selection and invocation.
    def model(self, model_name: str) -> ModelDefinition:
        try:
            return self.models[model_name]
        except KeyError as exc:
            raise ModelConfigurationError(f"Unknown model: {model_name}") from exc

    # Produce connection for model selection and invocation.
    def connection(self, connection_name: str) -> ConnectionSettings:
        try:
            return self.connections[connection_name]
        except KeyError as exc:
            raise ModelConfigurationError(
                f"Unknown LLM connection: {connection_name}"
            ) from exc

    # Check configured connection for model selection and invocation.
    def configured_connection(self, connection_name: str) -> bool:
        connection = self.connection(connection_name)
        if connection.driver == "ollama":
            # Local Ollama does not require an API key. Require an explicit
            # base_url so a typo cannot silently fall back to localhost inside
            # the Nerdush container.
            return bool(connection.base_url)
        return bool(self._api_key(connection, required=False))

    # Resolve chat candidates.
    def resolve_chat_candidates(
        self,
        route_candidates: list[ModelCandidate],
        *,
        append_defaults: bool,
    ) -> list[ResolvedChatCandidate]:
        requested = list(route_candidates)
        if append_defaults or not requested:
            requested.extend(self._default_model_candidates())

        resolved: list[ResolvedChatCandidate] = []
        seen: set[tuple[str, str]] = set()
        for candidate in requested:
            model = self.model(candidate.model)
            if model.capability != "chat":
                raise ModelConfigurationError(
                    f"Model {candidate.model} is not a chat model"
                )
            connection_names = (
                [candidate.connection]
                if candidate.connection
                else sorted(
                    model.connections,
                    key=lambda name: (self.connection(name).priority, name),
                )
            )
            for connection_name in connection_names:
                pair = (candidate.model, connection_name)
                if pair in seen:
                    continue
                seen.add(pair)
                if self.configured_connection(connection_name):
                    resolved.append(
                        ResolvedChatCandidate(
                            model_name=candidate.model,
                            connection_name=connection_name,
                        )
                    )
        return resolved

    # Produce default model candidates for model selection and invocation.
    def _default_model_candidates(self) -> list[ModelCandidate]:
        if self.defaults.chat_models:
            # An explicit list is operator-owned routing policy. Preserve its
            # primary-to-fallback order; priority is only the implicit default.
            return list(self.defaults.chat_models)
        return [
            ModelCandidate(model=name)
            for name, model in sorted(
                self.models.items(),
                key=lambda item: (item[1].priority, item[0]),
            )
            if model.capability == "chat"
        ]

    def available_chat_profiles(self, model_names: list[str]) -> list[str]:
        """Return configured chat profiles while preserving policy order."""

        allowed: list[str] = []
        for model_name in model_names:
            if self.resolve_chat_candidates(
                [ModelCandidate(model=model_name)],
                append_defaults=False,
            ):
                allowed.append(model_name)
        return allowed

    # Produce chat for model selection and invocation.
    def chat(
        self,
        model_name: str,
        connection_name: str | None = None,
        *,
        options: dict[str, Any] | None = None,
        log_profile: str | None = None,
    ) -> BaseChatModel:
        model = self.model(model_name)
        if model.capability != "chat":
            raise ModelConfigurationError(f"Model {model_name} is not a chat model")
        if connection_name is None:
            candidates = self.resolve_chat_candidates(
                [ModelCandidate(model=model_name)],
                append_defaults=False,
            )
            if not candidates:
                raise ModelConfigurationError(
                    f"No configured connection is available for model {model_name}"
                )
            connection_name = candidates[0].connection_name
        if connection_name not in model.connections:
            raise ModelConfigurationError(
                f"Connection {connection_name} is not allowed for model {model_name}"
            )

        merged_options = {**model.options, **(options or {})}
        for option in model.excluded_options:
            merged_options.pop(option, None)
        options_key = json.dumps(
            merged_options,
            sort_keys=True,
            ensure_ascii=True,
            default=str,
        )
        cache_key = (
            model_name,
            connection_name,
            options_key,
            log_profile or "",
        )
        if cache_key not in self._chat_cache:
            self._chat_cache[cache_key] = self._build(
                model_name=model_name,
                connection_name=connection_name,
                model=model,
                connection=self.connection(connection_name),
                options=merged_options,
                log_profile=log_profile,
            )
        return self._chat_cache[cache_key]

    async def google_interactions_json(
        self,
        model_name: str,
        connection_name: str,
        *,
        input_text: str,
        system_instruction: str,
        response_schema: dict[str, Any],
        options: dict[str, Any] | None = None,
        log_profile: str | None = None,
    ) -> str:
        """Invoke Gemini structured output through the Interactions API.

        This path is intentionally separate from ChatGoogleGenerativeAI: Gemini
        3 structured-output compatibility was validated against the current
        Interactions ``response_format`` contract.  Secrets stay owned by the
        registry and are never returned to callers.
        """

        model = self.model(model_name)
        if model.capability != "chat":
            raise ModelConfigurationError(f"Model {model_name} is not a chat model")
        if connection_name not in model.connections:
            raise ModelConfigurationError(
                f"Connection {connection_name} is not allowed for model {model_name}"
            )
        connection = self.connection(connection_name)
        if connection.driver != "google":
            raise ModelConfigurationError(
                "Gemini Interactions requires a google connection; "
                f"got {connection.driver} for {model_name}@{connection_name}"
            )

        merged = {**model.options, **(options or {})}
        timeout_seconds = float(merged.get("timeout", 90.0))
        max_retries = int(merged.get("max_retries", 0))
        max_output_tokens = int(merged.get("max_tokens", 16_384))
        thinking_level = str(merged.get("thinking_level", "high")).lower()
        profile = log_profile or f"{model_name}@{connection_name}"
        run_id = str(uuid.uuid4())
        started = time.monotonic()

        start_fields: dict[str, Any] = {
            "event": "llm_start",
            "request_id": current_request_id(),
            "profile": profile,
            "provider": "google",
            "model": model.model,
            "run_id": run_id,
            "api": "interactions",
            "batch_count": 1,
            "message_count": 2,
        }
        generation_config = {"thinking_level": thinking_level, "max_output_tokens": max_output_tokens}
        response_format = {"type": "text", "mime_type": "application/json", "schema": response_schema}
        if self.llm_logging.enabled:
            start_fields.update(prompt_log_fields(
                [[SystemMessage(content=system_instruction), HumanMessage(content=input_text)]],
                {"model": model.model, "generation_config": generation_config,
                 "response_format": response_format, "store": False}, self.llm_logging,
            ))
        if self.llm_logging.enabled:
            llm_logger.info(json.dumps(start_fields, ensure_ascii=False, default=str))

        try:
            from google import genai

            http_options: dict[str, Any] = {
                "timeout": max(1, round(timeout_seconds * 1000)),
                # attempts includes the initial request; 1 means no hidden retry.
                "retry_options": {"attempts": max(1, max_retries + 1)},
            }
            if connection.base_url:
                http_options["base_url"] = connection.base_url

            # Invoke interaction.
            def invoke_interaction():
                client = genai.Client(
                    api_key=self._api_key(connection),
                    http_options=http_options,
                )
                try:
                    return client.interactions.create(
                        model=model.model,
                        input=input_text,
                        system_instruction=system_instruction,
                        generation_config=generation_config,
                        response_format=response_format,
                        store=False,
                    )
                finally:
                    client.close()

            # Phase-8 live probes validated the sync Interactions path. Run that
            # exact SDK surface in a worker thread so the asyncio event loop stays
            # responsive while retaining the already-proven request contract.
            interaction = await asyncio.to_thread(invoke_interaction)

            status_raw = getattr(interaction, "status", None)
            if hasattr(status_raw, "value"):
                status_raw = status_raw.value
            interaction_status = (
                str(status_raw).rsplit(".", 1)[-1].strip().lower()
                if status_raw is not None
                else "unknown"
            )
            output_text = getattr(interaction, "output_text", None)
            output_chars = len(output_text) if isinstance(output_text, str) else 0
            usage = getattr(interaction, "usage", None)
            if usage is not None and hasattr(usage, "model_dump"):
                usage = usage.model_dump(exclude_none=True)

            if interaction_status != "completed":
                raise GeminiInteractionStatusError(
                    interaction_status,
                    output_chars=output_chars,
                    max_output_tokens=max_output_tokens,
                )
            if not isinstance(output_text, str) or not output_text.strip():
                raise RuntimeError("Gemini Interactions returned no text output")

            end_fields: dict[str, Any] = {
                "event": "llm_end",
                "request_id": current_request_id(),
                "profile": profile,
                "provider": "google",
                "model": model.model,
                "run_id": run_id,
                "api": "interactions",
                "duration_ms": round((time.monotonic() - started) * 1000),
                "interaction_status": interaction_status,
                "output_chars": output_chars,
                "max_output_tokens": max_output_tokens,
            }
            if usage is not None:
                end_fields["usage"] = usage
            if self.llm_logging.log_content:
                end_fields["response"] = redact_log_content(
                    output_text, self.llm_logging.content_limit
                )
            if self.llm_logging.enabled:
                llm_logger.info(json.dumps(end_fields, ensure_ascii=False, default=str))
            return output_text
        except Exception as exc:
            if self.llm_logging.enabled:
                status_raw = locals().get("status_raw")
                if hasattr(status_raw, "value"):
                    status_raw = status_raw.value
                interaction_status = locals().get("interaction_status")
                if interaction_status is None and status_raw is not None:
                    interaction_status = (
                        str(status_raw).rsplit(".", 1)[-1].strip().lower()
                    )
                llm_logger.error(
                    json.dumps(
                        {
                            "event": "llm_error",
                            "request_id": current_request_id(),
                            "profile": profile,
                            "provider": "google",
                            "model": model.model,
                            "run_id": run_id,
                            "api": "interactions",
                            "duration_ms": round((time.monotonic() - started) * 1000),
                            "interaction_status": interaction_status,
                            "output_chars": locals().get("output_chars", 0),
                            "max_output_tokens": max_output_tokens,
                            "usage": locals().get("usage"),
                            "error_type": type(exc).__name__,
                            "error": redact_log_content(
                                str(exc), self.llm_logging.content_limit
                            ) if self.llm_logging.log_content else None,
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                )
            raise

    # Build the api key from connection and required.
    @staticmethod
    def _api_key(
        connection: ConnectionSettings,
        *,
        required: bool = True,
    ) -> str | None:
        configured = (
            connection.api_key.get_secret_value() if connection.api_key else None
        )
        key = (
            os.environ.get(connection.api_key_env or "")
            if connection.api_key_env
            else None
        ) or configured
        if required and not key:
            raise ModelConfigurationError(
                f"Connection {connection.driver} requires api_key or "
                f"{connection.api_key_env}"
            )
        return key

    # Build the requested value.
    def _build(
        self,
        *,
        model_name: str,
        connection_name: str,
        model: ModelDefinition,
        connection: ConnectionSettings,
        options: dict[str, Any],
        log_profile: str | None,
    ) -> BaseChatModel:
        common = {"model": model.model, **options}
        # Interactive requests use Nerdush's ordered model candidates for
        # failover. Hidden SDK retries would multiply a per-attempt timeout and
        # delay the independent-provider fallback.
        common.setdefault("max_retries", 0)
        common["callbacks"] = [
            LLMLoggingCallback(
                profile=log_profile or f"{model_name}@{connection_name}",
                provider=connection.driver,
                model=model.model,
                settings=self.llm_logging,
            )
        ]
        if connection.driver in {"openai", "fireworks"}:
            # Fireworks exposes an OpenAI-compatible chat-completions API.
            # Using one adapter keeps tool calling and provider request options
            # consistent across both supported cloud providers.
            from langchain_openai import ChatOpenAI
            from nerdush.observability.http_logging import (
                LLMHTTPMetricsCallback,
                instrument_chat_http_clients,
            )

            measure_http = self.llm_logging.enabled and self.llm_logging.http_metrics_enabled
            if connection.driver == "openai":
                from .response_continuation import ResponseContinuationCallback

                common["callbacks"].append(ResponseContinuationCallback(
                    profile=log_profile or f"{model_name}@{connection_name}",
                    provider=connection.driver, model=model.model,
                ))
            if measure_http:
                common["callbacks"].append(LLMHTTPMetricsCallback(
                    profile=log_profile or f"{model_name}@{connection_name}",
                    provider=connection.driver, model=model.model,
                ))
            adapter = ChatOpenAI
            if connection.driver == "openai":
                from .openai_responses import NativeResponsesChatOpenAI
                from .reference_context import digest
                adapter = NativeResponsesChatOpenAI
                common["nerdush_base_identity"] = digest(json.dumps({
                    "connection": connection_name, "model": model.model,
                    "endpoint": connection.base_url, "account": digest(self._api_key(connection)),
                    "options": options,
                }, sort_keys=True, default=str))
            chat = adapter(
                api_key=self._api_key(connection),
                base_url=connection.base_url,
                **common,
            )
            if connection.driver == "openai":
                from .response_continuation import instrument_response_continuation_clients

                if not instrument_response_continuation_clients(chat):
                    llm_logger.warning("LLM_CONTINUATION_METRICS_UNAVAILABLE model=%s connection=%s",
                                       model_name, connection_name)
            if measure_http and not instrument_chat_http_clients(chat):
                llm_logger.warning("LLM_HTTP_METRICS_UNAVAILABLE model=%s connection=%s",
                                   model_name, connection_name)
            return chat
        if connection.driver == "google":
            # Generic Gemini chat adapter. High-fidelity semantic synthesis uses
            # google_interactions_json() instead because its structured-output
            # contract is provider-specific. Gemini is deliberately not placed on
            # the normal Telegram chat route by default.
            from langchain_google_genai import ChatGoogleGenerativeAI

            google_options = dict(common)
            if connection.base_url:
                google_options["base_url"] = connection.base_url
            return ChatGoogleGenerativeAI(
                api_key=self._api_key(connection),
                **google_options,
            )
        if connection.driver == "ollama":
            from langchain_ollama import ChatOllama

            ollama_options = dict(common)
            # Nerdush uses provider-neutral max_tokens/timeout options. Translate
            # them to ChatOllama's native parameters here so callers do not need
            # provider-specific branches.
            max_tokens = ollama_options.pop("max_tokens", None)
            if max_tokens is not None:
                ollama_options["num_predict"] = int(max_tokens)
            timeout = ollama_options.pop("timeout", None)
            if timeout is not None:
                client_kwargs = dict(ollama_options.pop("client_kwargs", {}) or {})
                client_kwargs.setdefault("timeout", float(timeout))
                # ChatOllama applies client_kwargs to both sync and async clients.
                ollama_options["client_kwargs"] = client_kwargs
            # ChatOllama has no SDK retry setting analogous to OpenAI. Nerdush's
            # ordered routing is responsible for failover, so do not pass it through.
            ollama_options.pop("max_retries", None)
            # OpenAI-compatible provider extras are not Ollama request parameters.
            ollama_options.pop("extra_body", None)
            return ChatOllama(
                base_url=connection.base_url,
                **ollama_options,
            )
        raise ModelConfigurationError(
            f"Unsupported driver for {model_name}@{connection_name}: "
            f"{connection.driver}"
        )

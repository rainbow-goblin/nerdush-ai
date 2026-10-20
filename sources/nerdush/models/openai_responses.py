"""Native OpenAI payload planning with portable full-input fallback."""

from __future__ import annotations

import logging

from langchain_openai import ChatOpenAI
from pydantic import Field

from .reference_context import ReferenceBaseUnavailable, current_reference_scope
from .response_continuation import (
    CONTEXT_BODY_FIELDS, _question, plan_response_payload, response_continuation_scope,
)
from nerdush.observability.llm_logging import model_call_context

logger = logging.getLogger("nerdush.llm")


class NativeResponsesChatOpenAI(ChatOpenAI):
    """Leave serialization/retries/transports to LangChain and the OpenAI SDK."""

    nerdush_base_identity: str = Field(default="", exclude=True, repr=False)

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        """Plan input/previous_response_id before the SDK creates HTTP bytes."""
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        return plan_response_payload(payload, endpoint=str(self.openai_api_base or "https://api.openai.com/v1"),
                                     identity=self.nerdush_base_identity)

    async def prepare_reference_base(self):
        """Create or restore a base before the agent model's callbacks begin."""
        scope, question = current_reference_scope(), _question.get()
        if (scope is None or scope.manager is None or question is None or question.closed
                or not self._use_responses_api(self._default_params)
                or self._default_params.get("store") is False
                or self._default_params.get("previous_response_id") or self._default_params.get("conversation")
                or self.use_previous_response_id
                or CONTEXT_BODY_FIELDS.intersection(self._default_params.get("extra_body") or {})
                or self.streaming):
            return
        identity = self.nerdush_base_identity
        if question.rejected_base:
            entry = scope.entries.pop(identity, None)
            if entry:
                await scope.manager.invalidate(identity, scope.tenant, entry["response_id"])
                scope.manager._event("rebuild", scope.context)
            question.rejected_base = False
        if identity in scope.entries:
            return
        scope.entries[identity] = None
        policy = scope.manager.settings

        async def create():
            """Use normal callbacks and usage accounting, with no question chain."""
            with response_continuation_scope(enabled=False), model_call_context(reference_base=1):
                return await self.ainvoke([scope.context.message()],
                    instructions=policy.creation_instructions,
                    # LangChain may retain a configured max_completion_tokens
                    # alongside max_tokens; override both aliases before its
                    # Responses serializer gives the former precedence.
                    max_tokens=policy.creation_max_output_tokens,
                    max_completion_tokens=policy.creation_max_output_tokens,
                    tools=[], store=True,
                    **({"reasoning": {"effort": policy.creation_reasoning_effort}}
                       if policy.creation_reasoning_effort is not None else {}))

        try:
            scope.entries[identity] = await scope.manager.get_or_create(identity, scope.tenant, scope.context, create)
        except Exception as exc:
            # Unsupported base storage/parameters can use complete inline input.
            # Provider outages, timeouts, auth and rate limits must consume this
            # attempt and follow the existing retry/fallback policy instead of
            # making a duplicate call to the same unhealthy provider.
            if not isinstance(exc, ReferenceBaseUnavailable) and getattr(exc, "status_code", None) not in {400, 422}:
                raise
            logger.warning("RESPONSE_BASE_INLINE_FALLBACK error_type=%s", type(exc).__name__)

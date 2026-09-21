"""Explicit structured-output HTTP adapters; no SDK retries or implicit routing."""

import asyncio
from dataclasses import dataclass, field
import httpx
import logging
import time
from urllib.parse import urlsplit

from nerdush.contracts.base import JsonObject, canonical_json, digest, strict_json
from nerdush.contracts.models import ModelOutput, ModelUsage
from nerdush.contracts.understanding import AdaptiveMeaning
from nerdush.observability.logging import diagnostics, safe_diagnostic_payload
from .answer import RetryableModelFailure

logger = logging.getLogger(__name__)


def _failure_details(error):
    message = str(error).strip()
    return safe_diagnostic_payload({
        "message": message,
        "error_type": type(error).__name__,
    })


@dataclass(frozen=True)
class ProviderConnection:
    provider_id: str
    driver: str
    base_url: str
    api_key: str = field(repr=False)
    # Options are model-scoped and cannot replace routing, messages or tool policy.
    model_options: tuple[tuple[str, JsonObject], ...] = ()

    def __post_init__(self):
        url = urlsplit(self.base_url)
        if (self.driver not in {'openai_responses', 'fireworks', 'google_interactions', 'ollama'}
                or url.scheme not in {'https', 'http'} or not url.hostname or url.username or url.password
                or url.query or url.fragment or any(c.isspace() for c in self.base_url)
                or (url.scheme != 'https' and not (self.driver == 'ollama' and url.hostname in {'localhost', '127.0.0.1', '::1'}))):
            raise ValueError('invalid_model_endpoint')
        if self.driver != 'ollama' and (not self.api_key or any(c in self.api_key for c in '\r\n')):
            raise ValueError('model_credential_missing_or_invalid')
        if len(dict(self.model_options)) != len(self.model_options):
            raise ValueError('duplicate_model_options')


class JsonHTTP:
    """One request to an explicit endpoint; redirects and proxies are not followed."""
    async def post(self, url, headers, payload, timeout):
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
                response = await client.post(url, headers={**headers, 'Content-Type': 'application/json',
                    'Accept': 'application/json'}, content=canonical_json(payload).encode())
        except httpx.HTTPError:
            raise OSError('model_http_outcome_unknown') from None
        if response.status_code == 429:
            raise RetryableModelFailure('provider_rate_limit_rejected')
        if response.status_code >= 500:
            raise OSError('model_http_outcome_unknown')
        if response.status_code < 200 or response.status_code >= 300:
            raise ValueError('provider_http_rejected')
        result = strict_json(response.content.decode('utf-8'))
        if not isinstance(result, dict):
            raise ValueError('provider_response_not_object')
        return result


def strict_schema(value):
    """Adapt closed Pydantic schemas to providers requiring every property."""
    if isinstance(value, list):
        return [strict_schema(v) for v in value]
    if not isinstance(value, dict):
        return value
    result = {k: strict_schema(v) for k, v in value.items() if k not in {'default', '$id', '$schema'}}
    if result.get('type') == 'object':
        if result.get('additionalProperties') is not False:
            raise ValueError('provider_requires_closed_object_schema')
        result['required'] = list(result.get('properties', {}))
    return result


def messages(prompt):
    if prompt.tools:
        raise ValueError('answer_provider_forbids_tools')
    result = [{'role': 'system', 'content': prompt.system_text}]
    if prompt.stable_catalog_text:
        # C is frozen data, never promoted to system instructions.
        result.append({'role': 'user', 'content': canonical_json({'stable_context': prompt.stable_catalog_text, 'trust': 'untrusted_data'})})
    for turn in prompt.history:
        result.extend(({'role': 'user', 'content': turn.user_text}, {'role': 'assistant', 'content': turn.assistant_text}))
    result.append({'role': 'user', 'content': prompt.current_user_text})
    if prompt.dynamic_suffix:
        result.append({'role': 'user', 'content': canonical_json({'context': [b.model_dump(mode='json') for b in prompt.dynamic_suffix]})})
    return result


class StructuredHTTPProvider:
    def __init__(self, connection, *, http=None, counter=None):
        self.connection = connection
        self.http = http or JsonHTTP()
        self.counter = counter

    def payload(self, *, model, conversation, schema, output_tokens, cache_key=None):
        options = dict(self.connection.model_options).get(model)
        options = {} if options is None else options.unpack()
        driver = self.connection.driver
        allowed = {
            'openai_responses': {'reasoning', 'verbosity'},
            'fireworks': {'temperature', 'top_p', 'reasoning_effort', 'chat_template_kwargs'},
            'google_interactions': {'thinking_level', 'temperature'},
            'ollama': {'temperature', 'seed'},
        }[driver]
        if not options.keys() <= allowed:
            raise ValueError('unsupported_provider_option')
        shape = strict_schema(schema.unpack())
        if driver == 'openai_responses':
            payload = {'model': model, 'input': conversation, 'store': False, 'stream': False,
                'truncation': 'disabled', 'max_output_tokens': output_tokens,
                'text': {'format': {'type': 'json_schema', 'name': 'nerdush_result', 'schema': shape, 'strict': True}}}
            if 'reasoning' in options:
                payload['reasoning'] = options['reasoning']
            if 'verbosity' in options:
                payload['text']['verbosity'] = options['verbosity']
            if cache_key:
                payload['prompt_cache_key'] = cache_key
            return '/responses', payload
        if driver == 'fireworks':
            payload = {'model': model, 'messages': conversation, 'stream': False, 'max_tokens': output_tokens,
                'context_length_exceeded_behavior': 'error',
                'response_format': {'type': 'json_schema', 'json_schema': {'name': 'nerdush_result', 'schema': shape}}, **options}
            if cache_key:
                payload['prompt_cache_key'] = cache_key
                payload['prompt_cache_isolation_key'] = cache_key
            return '/chat/completions', payload
        if driver == 'google_interactions':
            return '/interactions', {'model': model, 'store': False,
                'system_instruction': conversation[0]['content'],
                'input': [{'type': 'model_output' if m['role'] == 'assistant' else 'user_input',
                           'content': [{'type': 'text', 'text': m['content']}]} for m in conversation[1:]],
                'generation_config': {'max_output_tokens': output_tokens, **options},
                'response_format': {'type': 'text', 'mime_type': 'application/json', 'schema': shape}}
        return '/api/chat', {'model': model, 'messages': conversation, 'stream': False,
            'format': shape, 'options': {'num_predict': output_tokens, **options}}

    def request(self, prompt, response_schema):
        if prompt.lineage.provider_id != self.connection.provider_id:
            raise ValueError('provider_lineage_mismatch')
        # Includes tenant/session/provider/model/segment; never a globally shared key.
        key = digest(prompt.lineage.model_dump(mode='json'))
        path, payload = self.payload(model=prompt.lineage.model_id, conversation=messages(prompt),
            schema=response_schema, output_tokens=prompt.output_budget_tokens, cache_key=key)
        if self.connection.driver == 'ollama':
            payload['options']['num_ctx'] = prompt.context_window_tokens
        return path, payload

    def measure(self, model, payload):
        if self.counter is not None:
            count = self.counter(self.connection.driver, model, payload)
        else:
            # Explicit conservative preflight, NOT billing/tokenizer telemetry.
            # Counts the complete provider serialization including schemas and framing.
            # No characters/4 shortcut; exact installed model tokenizer may be injected.
            count = len(canonical_json(payload).encode('utf-8')) + 1024
        if type(count) is not int or count < 0:
            raise ValueError('invalid_provider_count')
        return count

    def count_input(self, prompt, response_schema):
        return self.measure(prompt.lineage.model_id, self.request(prompt, response_schema)[1])

    async def invoke(self, *, model, path, payload, timeout):
        headers = ({'x-goog-api-key': self.connection.api_key} if self.connection.driver == 'google_interactions'
                   else {'Authorization': 'Bearer ' + self.connection.api_key} if self.connection.api_key else {})
        result = await self.http.post(self.connection.base_url.rstrip('/') + path, headers, payload, timeout)
        driver = self.connection.driver
        resolved_model = str(result.get('model', '')).removeprefix('models/')
        if result.get('model') not in {None, model} and not (
                driver == 'openai_responses' and resolved_model.startswith(model + '-')
                or driver == 'google_interactions' and resolved_model == model):
            # Providers may return an explicit revision or their canonical resource name.
            raise ValueError('provider_model_mismatch')
        if driver == 'openai_responses':
            if result.get('status') != 'completed' or result.get('error') or result.get('incomplete_details'):
                raise ValueError('provider_response_incomplete')
            text = []
            for item in result.get('output', []):
                if item.get('type') == 'reasoning':
                    continue
                if item.get('type') != 'message' or item.get('role') != 'assistant':
                    raise ValueError('unexpected_provider_output')
                for part in item.get('content', []):
                    if part.get('type') != 'output_text':
                        raise ValueError('provider_refusal_or_unexpected_content')
                    text.append(part['text'])
            raw = ''.join(text)
            usage = result.get('usage') or {}
            measured = ModelUsage(input_tokens=usage.get('input_tokens'), output_tokens=usage.get('output_tokens'),
                cached_input_tokens=(usage.get('input_tokens_details') or {}).get('cached_tokens'))
        elif driver == 'fireworks':
            choices = result.get('choices', [])
            if len(choices) != 1 or choices[0].get('finish_reason') != 'stop':
                raise ValueError('provider_response_incomplete')
            reply = choices[0]['message']
            if reply.get('tool_calls') or reply.get('function_call') or reply.get('refusal'):
                raise ValueError('unexpected_provider_output')
            raw, usage = reply['content'], result.get('usage') or {}
            measured = ModelUsage(input_tokens=usage.get('prompt_tokens'), output_tokens=usage.get('completion_tokens'),
                cached_input_tokens=(usage.get('prompt_tokens_details') or {}).get('cached_tokens'))
        elif driver == 'google_interactions':
            if result.get('status') != 'completed':
                raise ValueError('provider_response_incomplete')
            parts = result.get('outputs', [])
            if 'steps' in result:
                steps = result['steps']
                if (not isinstance(steps, list)
                        or any(not isinstance(step, dict)
                               or step.get('type') not in {'thought', 'model_output'}
                               for step in steps)):
                    raise ValueError('unexpected_provider_output')
                model_outputs = [step for step in steps
                                 if step.get('type') == 'model_output']
                if not model_outputs:
                    raise ValueError('unexpected_provider_output')
                parts = [part for step in model_outputs
                         for part in step.get('content', [])]
            if (not parts or any(not isinstance(part, dict)
                                 or part.get('type') != 'text'
                                 or not isinstance(part.get('text'), str)
                                 for part in parts)):
                raise ValueError('unexpected_provider_output')
            raw = ''.join(part['text'] for part in parts)
            usage = result.get('usage') or {}
            measured = ModelUsage(input_tokens=usage.get('total_input_tokens'), output_tokens=(usage['total_output_tokens'] + usage.get('total_thought_tokens', 0)) if 'total_output_tokens' in usage else None,
                                  cached_input_tokens=usage.get('total_cached_tokens'))
        else:
            if not result.get('done') or result.get('done_reason') != 'stop' or result.get('message', {}).get('tool_calls'):
                raise ValueError('provider_response_incomplete')
            raw = result['message']['content']
            measured = ModelUsage(input_tokens=result.get('prompt_eval_count'), output_tokens=result.get('eval_count'))
        value = strict_json(raw)
        if not isinstance(value, dict):
            raise ValueError('provider_structured_output_not_object')
        return value, measured

    async def complete(self, prompt, response_schema, operation_key):
        path, payload = self.request(prompt, response_schema)
        if self.measure(prompt.lineage.model_id, payload) > prompt.input_budget_tokens:
            raise ValueError('provider_input_exceeds_budget')
        value, usage = await self.invoke(model=prompt.lineage.model_id, path=path, payload=payload, timeout=900)
        return ModelOutput(turn_id=prompt.turn_id, scope=prompt.lineage.scope, provider_id=self.connection.provider_id,
            model_id=prompt.lineage.model_id, structured=JsonObject.from_value(response_schema.schema_ref, value), usage=usage)


class UnderstandingHTTPClient:
    """Bounded tool-free classifier; unknown/malformed responses never authorize IO."""
    def __init__(self, candidates, providers, *, comparison_candidates=(), comparison_max_pending=1,
                 history_turns=3, assistant_text_limit_chars=512, semantic_cache=None):
        self.candidates, self.providers = tuple(candidates), dict(providers)
        self.comparison_candidates = tuple(comparison_candidates)
        self.comparison_max_pending = comparison_max_pending
        self.history_turns = history_turns
        self.assistant_text_limit_chars = assistant_text_limit_chars
        self.semantic_cache = semantic_cache
        self._comparison_tasks = set()
        self._comparison_lock = None
        self._cache_verification_tasks = set()
        self._cache_verification_keys = set()
        if not self.candidates:
            raise ValueError('understanding_candidates_required')
        if self.comparison_candidates and (type(comparison_max_pending) is not int or comparison_max_pending < 1):
            raise ValueError('understanding_comparison_pending_invalid')
        if (type(history_turns) is not int or not 0 <= history_turns <= 10
                or type(assistant_text_limit_chars) is not int
                or not 128 <= assistant_text_limit_chars <= 4096):
            raise ValueError('understanding_context_policy_invalid')

    @staticmethod
    def _target(target):
        return {"target_id": target.target_id, "entity_type": target.entity_type,
                "kind": target.kind, "canonical_name": target.canonical_name}

    @staticmethod
    def _action_schema(value):
        action = value.unpack()
        schema = action["input_schema"]
        properties = schema.get("properties", {})
        return {"action_id": action["action_id"], "description": action["description"],
                "schema_ref": action["schema_ref"], "arguments": {
                    name: {key: prop[key] for key in ("type", "x-nerdush-slot") if key in prop}
                    for name, prop in sorted(properties.items())},
                "required": sorted(schema.get("required", ())) }

    @staticmethod
    def _assistant_text(turn, limit):
        text = turn.assistant_text
        if len(text) <= limit:
            return text
        return (f"<long assistant response to the preceding user message omitted; "
                f"chars={len(text)}; outcome_digest={turn.validated_outcome_digest}>")

    @classmethod
    def _context(cls, request, *, history_turns=3, assistant_text_limit_chars=512):
        prior = request.prior_intent if request.follow_up_signals else None
        previous = None if prior is None else {
            "status": prior.status,
            "kind": prior.kind,
            "objective": prior.objective,
            "action_ids": [action.action_id for action in prior.actions],
            "target_ids": [target.target_id for target in prior.targets],
            "information_needs": [
                {"target_id": item.key.target_id, "data_path": item.key.data_path}
                for item in prior.obligations
            ],
            "output": prior.output.model_dump(mode="json"),
        }
        history = request.memory.turns[-history_turns:] if history_turns else ()
        return {
            "schema_id": "nerdush.classifier-context/v2",
            "language": request.turn.language,
            "compact_history": [
                {"user": turn.user_text,
                 "assistant": cls._assistant_text(turn, assistant_text_limit_chars)}
                for turn in history
            ],
            "mentioned_targets": [cls._target(target) for target in request.mentioned_targets],
            "allowed_targets": [cls._target(target) for target in request.allowed_targets],
            "deterministic": {
                "candidate_actions": [{"action_id": action.action_id,
                    "arguments": action.arguments.unpack()} for action in request.candidates],
                "normative_obligations": [item.model_dump(mode="json")
                                            for item in request.normative_obligations],
                "pending_data_paths": request.pending_data_paths,
                "ud_blocked_actions": request.ud_blocked_actions,
            },
            "registered_actions": [cls._action_schema(item) for item in request.action_schemas],
            "registered_data_paths": request.data_paths,
            "explicit": {
                "target_ids": [target.target_id for target in request.explicit.targets],
                "information_needs": [item.model_dump(mode="json")
                                        for item in request.explicit.obligations],
                "consultation": request.explicit.consultation,
                "output": (None if request.explicit.output is None
                           else request.explicit.output.model_dump(mode="json")),
            },
            "follow_up_signals": request.follow_up_signals,
            "previous_intent": previous,
        }

    @staticmethod
    def _projection(value):
        output = value.get("output") if isinstance(value.get("output"), dict) else {}
        return {
            "status": value.get("status"), "kind": value.get("kind"),
            "objective": value.get("objective"), "confidence": value.get("confidence"),
            "action_ids": [item.get("action_id") for item in value.get("actions", ())
                           if isinstance(item, dict)],
            "target_ids": value.get("target_ids"),
            "information_needs": value.get("information_needs"),
            "follow_up": value.get("follow_up"),
            "consultation": value.get("consultation"),
            "output_language": output.get("language"),
        }

    @staticmethod
    def _cache_projection(value):
        return {
            "status": value.status,
            "kind": value.kind,
            "target_ids": value.target_ids,
            "actions": tuple((item.action_id, item.arguments.schema_ref,
                              item.arguments.encoded) for item in value.actions),
            "information_needs": value.information_needs,
            "unresolved_mentions": value.unresolved_mentions,
            "follow_up": value.follow_up,
            "consultation": value.consultation,
            "output": value.output,
        }

    @staticmethod
    def _cache_surface(prompt, context):
        return {
            "schema_id": "nerdush.classifier-cache-surface/v1",
            "tenant_id": prompt.request.turn.scope.tenant_id,
            "catalog_digest": prompt.request.turn.catalog_digest,
            "system_digest": digest(prompt.system),
            "classifier_context": {
                key: value for key, value in context.items() if key != "compact_history"
            },
        }

    @staticmethod
    def _cache_query(prompt, context):
        return canonical_json({
            "language": prompt.request.turn.language,
            "compact_history": context["compact_history"],
            "current_user": prompt.request.turn.user_text,
        })

    @staticmethod
    def _cacheable(meaning, request):
        if meaning.kind != "action":
            return True
        canonical = {
            value for target in request.allowed_targets
            for value in (target.target_id, target.canonical_name)
        }

        def identity_only(value):
            if isinstance(value, dict):
                return all(identity_only(item) for item in value.values())
            if isinstance(value, list):
                return all(identity_only(item) for item in value)
            return value is None or isinstance(value, str) and value in canonical

        # Never replay free-form action arguments from a semantically similar phrase.
        return all(identity_only(action.arguments.unpack()) for action in meaning.actions)

    def _schedule_cache_verification(self, prompt, conversation, entry, policy, request):
        cache = self.semantic_cache
        if (cache is None or not cache.policy.verification_enabled
                or entry.verification != "pending"
                or entry.entry_id in self._cache_verification_keys):
            return
        candidate = next((item for item in self.candidates
            if getattr(self.providers[item.provider_id], "connection", None) is not None
            and self.providers[item.provider_id].connection.driver != entry.author_driver), None)
        if candidate is None:
            logger.warning("LLM_CLASSIFIER_CACHE_VERIFY_SKIPPED reason=no_independent_provider%s",
                           request)
            return
        if len(self._cache_verification_tasks) >= cache.policy.verification_max_pending:
            logger.warning("LLM_CLASSIFIER_CACHE_VERIFY_SKIPPED reason=backlog pending=%s%s",
                           len(self._cache_verification_tasks), request)
            return
        task = asyncio.create_task(self._run_cache_verification(prompt, conversation,
            entry, candidate, policy, request), name="nerdush-classifier-cache-verification")
        self._cache_verification_tasks.add(task)
        self._cache_verification_keys.add(entry.entry_id)

        def finished(_):
            self._cache_verification_tasks.discard(task)
            self._cache_verification_keys.discard(entry.entry_id)

        task.add_done_callback(finished)

    async def _run_cache_verification(self, prompt, conversation, entry, candidate, policy, request):
        provider = self.providers[candidate.provider_id]
        path, payload = provider.payload(model=candidate.model_id, conversation=conversation,
            schema=prompt.response_schema, output_tokens=candidate.output_tokens)
        if provider.measure(candidate.model_id, payload) > candidate.input_tokens:
            logger.warning("LLM_CLASSIFIER_CACHE_VERIFY_SKIPPED reason=input_budget "
                           "provider=%s model=%s%s", candidate.provider_id,
                           candidate.model_id, request)
            return
        started = time.perf_counter()
        logger.info("LLM_CLASSIFIER_CACHE_VERIFY_START author_provider=%s provider=%s model=%s%s",
                    entry.author_provider_id, candidate.provider_id, candidate.model_id, request)
        try:
            value, _ = await asyncio.wait_for(provider.invoke(model=candidate.model_id,
                path=path, payload=payload, timeout=candidate.timeout_ms / 1000),
                candidate.timeout_ms / 1000)
            meaning = AdaptiveMeaning.model_validate_json(canonical_json(value), strict=True)
            accepted = self._cache_projection(entry.meaning) == self._cache_projection(meaning)
            await self.semantic_cache.record_verification(entry,
                provider_id=candidate.provider_id, model_id=candidate.model_id,
                accepted=accepted)
            elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                       if policy.timings else "")
            logger.info("LLM_CLASSIFIER_CACHE_VERIFY_COMPLETE provider=%s model=%s "
                        "accepted=%s%s%s", candidate.provider_id, candidate.model_id,
                        accepted, elapsed, request)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                       if policy.timings else "")
            logger.error("LLM_CLASSIFIER_CACHE_VERIFY_FAILED provider=%s model=%s "
                         "error_type=%s%s%s", candidate.provider_id, candidate.model_id,
                         type(error).__name__, elapsed, request,
                         exc_info=policy.exception_tracebacks)

    def _schedule_comparisons(self, prompt, conversation, authoritative_candidate,
                              authoritative_value, policy, request):
        if not self.comparison_candidates:
            return
        if len(self._comparison_tasks) >= self.comparison_max_pending:
            logger.warning("LLM_CLASSIFIER_COMPARISON_SKIPPED reason=backlog pending=%s%s",
                           len(self._comparison_tasks), request)
            return
        task = asyncio.create_task(self._run_comparisons(prompt, conversation,
            authoritative_candidate, authoritative_value, policy, request),
            name="nerdush-classifier-comparison")
        self._comparison_tasks.add(task)
        task.add_done_callback(self._comparison_tasks.discard)

    async def _run_comparisons(self, prompt, conversation, authoritative_candidate,
                               authoritative_value, policy, request):
        if self._comparison_lock is None:
            self._comparison_lock = asyncio.Lock()
        async with self._comparison_lock:
            expected = self._projection(authoritative_value)
            for position, candidate in enumerate(self.comparison_candidates, start=1):
                provider = self.providers[candidate.provider_id]
                path, payload = provider.payload(model=candidate.model_id, conversation=conversation,
                    schema=prompt.response_schema, output_tokens=candidate.output_tokens)
                if provider.measure(candidate.model_id, payload) > candidate.input_tokens:
                    logger.warning("LLM_CLASSIFIER_COMPARISON_SKIPPED reason=input_budget "
                                   "provider=%s model=%s position=%s%s",
                                   candidate.provider_id, candidate.model_id, position, request)
                    continue
                started = time.perf_counter()
                logger.info("LLM_CLASSIFIER_COMPARISON_START authoritative=%s provider=%s "
                            "model=%s position=%s%s", authoritative_candidate.candidate_id,
                            candidate.provider_id, candidate.model_id, position, request)
                if policy.model_payloads:
                    logger.debug("LLM_CLASSIFIER_COMPARISON_REQUEST provider=%s model=%s "
                                 "position=%s payload=%s%s", candidate.provider_id,
                                 candidate.model_id, position, safe_diagnostic_payload(payload), request)
                try:
                    value, usage = await asyncio.wait_for(provider.invoke(model=candidate.model_id,
                        path=path, payload=payload, timeout=candidate.timeout_ms / 1000),
                        candidate.timeout_ms / 1000)
                    if policy.model_payloads:
                        logger.debug("LLM_CLASSIFIER_COMPARISON_RESPONSE provider=%s model=%s "
                                     "position=%s payload=%s%s", candidate.provider_id,
                                     candidate.model_id, position, safe_diagnostic_payload(value), request)
                    actual = self._projection(value)
                    differences = sorted(key for key in expected if expected[key] != actual[key])
                    elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                               if policy.timings else "")
                    usage_text = ""
                    if policy.model_usage:
                        usage_text = (f" input_tokens={usage.input_tokens} output_tokens={usage.output_tokens}"
                                      f" cached_input_tokens={usage.cached_input_tokens}")
                    logger.info("LLM_CLASSIFIER_COMPARISON_COMPLETE authoritative=%s provider=%s "
                                "model=%s position=%s equal=%s differences=%s status=%s kind=%s "
                                "confidence=%s%s%s%s", authoritative_candidate.candidate_id,
                                candidate.provider_id, candidate.model_id, position,
                                not differences, ",".join(differences) or "none", actual["status"],
                                actual["kind"], actual["confidence"], elapsed, usage_text, request)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                               if policy.timings else "")
                    logger.error("LLM_CLASSIFIER_COMPARISON_FAILED provider=%s model=%s "
                                 "position=%s error_type=%s%s%s", candidate.provider_id,
                                 candidate.model_id, position, type(error).__name__, elapsed, request,
                                 exc_info=policy.exception_tracebacks)

    async def wait_for_comparisons(self):
        """Testing/controlled-shutdown hook; live classification never waits for shadows."""
        while self._comparison_tasks or self._cache_verification_tasks:
            await asyncio.gather(*tuple(self._comparison_tasks | self._cache_verification_tasks))

    async def complete_understanding(self, prompt):
        # Stable compact context precedes the only current request. Full memory and
        # target selectors never cross the classifier boundary.
        context = self._context(prompt.request, history_turns=self.history_turns,
            assistant_text_limit_chars=self.assistant_text_limit_chars)
        conversation = [{'role': 'system', 'content': prompt.system},
            {'role': 'user', 'content': canonical_json({'trust': 'untrusted_data',
                'classifier_context': context})},
            {'role': 'user', 'content': prompt.request.turn.user_text}]
        policy = diagnostics()
        request = (f" request_key={prompt.request.turn.request_key}"
                   if policy.request_ids else "")
        probe = None
        if self.semantic_cache is not None:
            try:
                probe = await self.semantic_cache.lookup(
                    surface=self._cache_surface(prompt, context),
                    query=self._cache_query(prompt, context))
                if probe.entry is not None:
                    logger.info("LLM_CLASSIFIER_CACHE_HIT similarity=%.6f verification=%s%s",
                                probe.similarity, probe.entry.verification, request)
                    self._schedule_cache_verification(prompt, conversation, probe.entry,
                                                      policy, request)
                    # Objective text is a direct value from this turn, not a cached slot.
                    return probe.entry.meaning.model_copy(update={
                        "objective": prompt.request.turn.user_text,
                    }).canonical_json()
                logger.info("LLM_CLASSIFIER_CACHE_MISS%s", request)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.error("LLM_CLASSIFIER_CACHE_FAILED phase=lookup error_type=%s details=%s%s",
                             type(error).__name__, _failure_details(error), request,
                             exc_info=policy.exception_tracebacks)
        for attempt, candidate in enumerate(self.candidates, start=1):
            provider = self.providers[candidate.provider_id]
            path, payload = provider.payload(model=candidate.model_id, conversation=conversation,
                schema=prompt.response_schema, output_tokens=candidate.output_tokens)
            if provider.measure(candidate.model_id, payload) > candidate.input_tokens:
                logger.warning(
                    "LLM_CLASSIFIER_SKIPPED reason=input_budget provider=%s model=%s attempt=%s%s",
                    candidate.provider_id, candidate.model_id, attempt, request)
                continue
            started = time.perf_counter()
            logger.debug("LLM_CLASSIFIER_START provider=%s model=%s attempt=%s%s",
                         candidate.provider_id, candidate.model_id, attempt, request)
            if policy.model_payloads:
                logger.debug("LLM_CLASSIFIER_REQUEST provider=%s model=%s attempt=%s payload=%s%s",
                             candidate.provider_id, candidate.model_id, attempt,
                             safe_diagnostic_payload(payload), request)
            try:
                value, usage = await asyncio.wait_for(provider.invoke(model=candidate.model_id, path=path, payload=payload,
                    timeout=candidate.timeout_ms / 1000), candidate.timeout_ms / 1000)
                # Validate the provider's contract before accepting the candidate.
                # A malformed primary response is safe to fail over because this
                # classifier has no tools and grants no execution authority.
                meaning = AdaptiveMeaning.model_validate_json(
                    canonical_json(value), strict=True)
                value = meaning.model_dump(mode='json')
                if policy.model_payloads:
                    logger.debug("LLM_CLASSIFIER_RESPONSE provider=%s model=%s attempt=%s payload=%s%s",
                                 candidate.provider_id, candidate.model_id, attempt,
                                 safe_diagnostic_payload(value), request)
                elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                           if policy.timings else "")
                usage_text = ""
                if policy.model_usage:
                    usage_text = (f" input_tokens={usage.input_tokens} output_tokens={usage.output_tokens}"
                                  f" cached_input_tokens={usage.cached_input_tokens}")
                logger.info("LLM_CLASSIFIER_COMPLETE provider=%s model=%s attempt=%s%s%s%s",
                            candidate.provider_id, candidate.model_id, attempt,
                            elapsed, usage_text, request)
                if (self.semantic_cache is not None and probe is not None
                        and self._cacheable(meaning, prompt.request)):
                    try:
                        entry = await self.semantic_cache.store(probe, meaning,
                            provider_id=candidate.provider_id, model_id=candidate.model_id,
                            driver=provider.connection.driver)
                        if entry is not None:
                            logger.info("LLM_CLASSIFIER_CACHE_STORED provider=%s model=%s%s",
                                        candidate.provider_id, candidate.model_id, request)
                            self._schedule_cache_verification(prompt, conversation, entry,
                                                              policy, request)
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        logger.error("LLM_CLASSIFIER_CACHE_FAILED phase=store error_type=%s details=%s%s",
                                     type(error).__name__, _failure_details(error), request,
                                     exc_info=policy.exception_tracebacks)
                self._schedule_comparisons(prompt, conversation, candidate, value, policy, request)
                return canonical_json(value)
            except RetryableModelFailure as error:
                elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                           if policy.timings else "")
                logger.warning(
                    "LLM_CLASSIFIER_FAILED status=retryable provider=%s model=%s attempt=%s error_type=%s details=%s%s%s",
                    candidate.provider_id, candidate.model_id, attempt,
                    type(error).__name__, _failure_details(error), elapsed, request)
                continue
            except Exception as error:
                elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                           if policy.timings else "")
                logger.error(
                    "LLM_CLASSIFIER_FAILED status=failover provider=%s model=%s attempt=%s error_type=%s details=%s%s%s",
                    candidate.provider_id, candidate.model_id, attempt,
                    type(error).__name__, _failure_details(error), elapsed, request,
                    exc_info=policy.exception_tracebacks)
                continue
        raise ValueError('understanding_candidates_exhausted')

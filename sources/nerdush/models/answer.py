"""Tool-free candidate execution with scoped durable claims and honest usage."""

import asyncio
import logging
import time
from nerdush.storage.redis import atomic, require_backend

from nerdush.contracts.base import digest
from nerdush.contracts.composition import ModelAttempt, ModelRun
from nerdush.contracts.identity import Problem
from nerdush.contracts.invariants import check_model_output
from nerdush.contracts.models import ModelOutput
from nerdush.observability.logging import diagnostics
from .cache import CacheLedger

logger = logging.getLogger(__name__)


class RetryableModelFailure(Exception):
    """Adapter confirms a failed response; no successful result/effect is pending."""


class ModelJournal:
    def __init__(self, backend):
        self.backend = require_backend(backend)
        self.cache = CacheLedger(self.backend)

    @atomic
    def claim(self, task, binding):
        with self.backend.transaction() as db:
            collection = ("operations", task.scope.canonical_json())
            row = db.get(collection, task.operation_key)
            if row:
                if row[0] != binding:
                    raise ValueError("model_operation_conflict")
                if row[1] is None:
                    raise ValueError("model_operation_outcome_unknown")
                return ModelRun.model_validate_json(row[1])
            db.insert(collection, task.operation_key, [binding, None])
        return None

    @atomic
    def finish(self, task, binding, result):
        with self.backend.transaction() as db:
            collection = ("operations", task.scope.canonical_json())
            row = db.get(collection, task.operation_key)
            if row != [binding, None]:
                raise ValueError("model_operation_claim_lost")
            db.put(collection, task.operation_key, [binding, result.canonical_json()])


class AnswerModels:
    def __init__(self, policy, providers, journal):
        self.policy, self.providers, self.journal = policy, dict(providers), journal
        for profile in policy.profiles:
            if any(c.provider_id not in self.providers for c in profile.candidates):
                raise ValueError("answer_provider_not_registered")

    async def run(self, task, plan, response_schema, prompt_factory):
        if (plan.model.mode != "plain" or task.profile_class != plan.model.profile_class
                or task.consultation_level != plan.model.consultation_level
                or (task.scope, task.turn_id, task.plan_digest) != (plan.scope, plan.turn_id, plan.fingerprint())
                or task.remaining_calls > plan.model.max_calls):
            raise ValueError("model_task_authority_mismatch")
        binding = digest([task.fingerprint(), self.policy.fingerprint(), response_schema.fingerprint()])
        old = await asyncio.to_thread(self.journal.claim, task, binding)
        if old is not None:
            logger.info("LLM_OPERATION_REPLAY profile=%s turn_id=%s",
                        task.profile_class, task.turn_id)
            return old  # Same logical debit; provider is not called twice on graph replay.
        attempts, output = [], None
        problem = Problem(code="model_profile_unavailable", message="No authorized candidate can answer this request.")
        profile = next((p for p in self.policy.profiles if (p.profile_class, p.consultation_level) ==
                        (task.profile_class, task.consultation_level)), None)
        stop = False
        for candidate in (() if profile is None else profile.candidates):
            if stop:
                break
            provider = self.providers[candidate.provider_id]
            try:
                prompt = prompt_factory(candidate, provider.count_input)
            except ValueError:
                problem = Problem(code="model_prompt_does_not_fit", message="Complete answer context does not fit this candidate.")
                continue  # No provider call, no token truncation, fresh preflight for next candidate.
            for _ in range(candidate.attempts):
                if len(attempts) >= task.remaining_calls:
                    problem = Problem(code="model_call_budget_exhausted", message="The authorized model call budget is exhausted.")
                    stop = True
                    break
                status, usage, error, error_type = "failed", None, None, "none"
                await asyncio.to_thread(self.journal.cache.start, task, prompt, len(attempts))
                policy = diagnostics()
                identity = f" turn_id={task.turn_id}" if policy.request_ids else ""
                started = time.perf_counter()
                logger.debug("LLM_ANSWER_START profile=%s provider=%s model=%s attempt=%s%s",
                    task.profile_class, candidate.provider_id, candidate.model_id,
                    len(attempts) + 1, identity)
                try:
                    output = ModelOutput.model_validate(await asyncio.wait_for(provider.complete(
                        prompt, response_schema, task.operation_key + ":" + str(len(attempts))),
                        timeout=candidate.timeout_ms / 1000))
                    usage = output.usage
                    check_model_output(prompt, plan, output)
                    if (output.proposed_tools or output.text is not None or output.structured is None
                            or output.structured.schema_ref != response_schema.schema_ref
                            or (usage.output_tokens is not None and usage.output_tokens > prompt.output_budget_tokens)
                            or (usage.input_tokens is not None and usage.input_tokens > prompt.input_budget_tokens)):
                        raise ValueError("invalid_answer_provider_envelope")
                    status, stop = "completed", True
                except RetryableModelFailure as exc:
                    output = None
                    error_type = type(exc).__name__
                    error = Problem(code="model_candidate_failed", message="The candidate returned a retryable failure.", retryable=True)
                except asyncio.CancelledError:
                    raise  # Claim remains unknown; no blind replay after interrupted I/O.
                except (TimeoutError, OSError) as exc:
                    output, status, stop = None, "unknown", True
                    error_type = type(exc).__name__
                    error = Problem(code="model_outcome_unknown", message="The provider outcome could not be confirmed.")
                except Exception as exc:
                    output, stop = None, True
                    error_type = type(exc).__name__
                    error = Problem(code="model_response_invalid", message="The provider returned an invalid answer envelope.")
                kwargs = {} if usage is None else {"usage": usage}
                await asyncio.to_thread(self.journal.cache.finish, task, len(attempts), status, usage)
                elapsed = (f" duration_seconds={time.perf_counter() - started:.6f}"
                           if policy.timings else "")
                usage_text = ""
                if policy.model_usage and usage is not None:
                    usage_text = (f" input_tokens={usage.input_tokens} output_tokens={usage.output_tokens}"
                                  f" cached_input_tokens={usage.cached_input_tokens}")
                log = logger.info if status == "completed" else logger.error
                log("LLM_ANSWER_COMPLETE profile=%s provider=%s model=%s attempt=%s status=%s problem=%s error_type=%s%s%s%s",
                    task.profile_class, candidate.provider_id, candidate.model_id,
                    len(attempts) + 1, status, error.code if error is not None else "none",
                    error_type, elapsed, usage_text, identity)
                attempts.append(ModelAttempt(candidate_id=candidate.candidate_id, prompt_digest=prompt.fingerprint(),
                    status=status, problem=error, **kwargs))
                if error is not None:
                    problem = error
                if stop:
                    break
        result = ModelRun(task_digest=task.fingerprint(), attempts=tuple(attempts), output=output,
                          problem=None if output is not None else problem)
        await asyncio.to_thread(self.journal.finish, task, binding, result)
        return result

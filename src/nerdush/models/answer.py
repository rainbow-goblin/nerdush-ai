"""Tool-free candidate execution with scoped durable claims and honest usage."""

import asyncio
from pathlib import Path
import sqlite3
from contextlib import contextmanager

from nerdush.contracts.base import digest
from nerdush.contracts.composition import ModelAttempt, ModelRun
from nerdush.contracts.identity import Problem
from nerdush.contracts.invariants import check_model_output
from nerdush.contracts.models import ModelOutput
from .cache import CacheLedger


class RetryableModelFailure(Exception):
    """Adapter confirms a failed response; no successful result/effect is pending."""


class ModelJournal:
    def __init__(self, path: Path, timeout_ms: int):
        if not path.is_absolute():
            raise ValueError("model_journal_requires_absolute_path")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path, self.timeout = path, timeout_ms / 1000
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS answer_model_operations_v1 "
                       "(scope TEXT, operation TEXT, binding TEXT, result TEXT, PRIMARY KEY(scope,operation))")
        self.cache = CacheLedger(self.connect)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=self.timeout)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    def claim(self, task, binding):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT binding,result FROM answer_model_operations_v1 WHERE scope=? AND operation=?",
                             (task.scope.canonical_json(), task.operation_key)).fetchone()
            if row:
                if row[0] != binding:
                    raise ValueError("model_operation_conflict")
                if row[1] is None:
                    raise ValueError("model_operation_outcome_unknown")
                return ModelRun.model_validate_json(row[1])
            db.execute("INSERT INTO answer_model_operations_v1 VALUES (?,?,?,NULL)",
                       (task.scope.canonical_json(), task.operation_key, binding))
        return None

    def finish(self, task, binding, result):
        with self.connect() as db:
            changed = db.execute("UPDATE answer_model_operations_v1 SET result=? "
                "WHERE scope=? AND operation=? AND binding=? AND result IS NULL",
                (result.canonical_json(), task.scope.canonical_json(), task.operation_key, binding)).rowcount
            if changed != 1:
                raise ValueError("model_operation_claim_lost")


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
                status, usage, error = "failed", None, None
                await asyncio.to_thread(self.journal.cache.start, task, prompt, len(attempts))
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
                except RetryableModelFailure:
                    output = None
                    error = Problem(code="model_candidate_failed", message="The candidate returned a retryable failure.", retryable=True)
                except asyncio.CancelledError:
                    raise  # Claim remains unknown; no blind replay after interrupted I/O.
                except (TimeoutError, OSError):
                    output, status, stop = None, "unknown", True
                    error = Problem(code="model_outcome_unknown", message="The provider outcome could not be confirmed.")
                except Exception:
                    output, stop = None, True
                    error = Problem(code="model_response_invalid", message="The provider returned an invalid answer envelope.")
                kwargs = {} if usage is None else {"usage": usage}
                await asyncio.to_thread(self.journal.cache.finish, task, len(attempts), status, usage)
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

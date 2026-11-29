# Register Telegram commands, message handlers, and update concurrency.

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

import httpx
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from nerdush.bootstrap import Container

from .access import AuthorizedMessageFilter, scoped_handler
from nerdush.organization import organization_scope
from .handlers import (
    end_command,
    graph2_dump_command,
    handle_message,
    hello_command,
    live_crit_command,
    live_discovery_command,
    new_command,
    profile_command,
    reply_page_callback,
    set_commands,
    status_command,
)
from .persona import persona_callback, persona_command
from .organizations import organization_callback, organization_command
from .runtime import TelegramRuntime

logger = logging.getLogger(__name__)
_RUNTIME_READINESS_PATH = Path("/tmp/nerdush-runtime-ready.json")
_PROCESS_STAT_PATH = Path("/proc/self/stat")


def _publish_runtime_readiness(revision: str) -> None:
    """Record the initialized process independently of the Docker log lifetime."""
    try:
        stat = _PROCESS_STAT_PATH.read_bytes()
        # The parenthesized command can contain spaces or closing parentheses.
        process_start_ticks = int(stat.rsplit(b")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return

    record = {
        "revision": revision,
        "pid": os.getpid(),
        "process_start_ticks": process_start_ticks,
        "ready_at": datetime.now(UTC).isoformat(),
    }
    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=_RUNTIME_READINESS_PATH.parent,
            prefix=f".{_RUNTIME_READINESS_PATH.name}.", delete=False,
        ) as stream:
            pending = Path(stream.name)
            json.dump(record, stream)
        pending.replace(_RUNTIME_READINESS_PATH)
    except OSError:
        # A missing or unwritable runtime directory must not stop the bot.
        if pending is not None:
            with suppress(OSError):
                pending.unlink(missing_ok=True)


class _DeploymentReadinessApplication(Application):
    def __init__(self, *, runtime_revision: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self._runtime_revision = runtime_revision

    async def start(self) -> None:
        await super().start()
        if self.updater is not None and self.updater.running:
            _publish_runtime_readiness(self._runtime_revision)


def schedule_poll(application, callback, *, when: float, name: str) -> bool:
    """Keep one pending poll; event-loop lateness must never retire a chain."""
    queue = application.job_queue
    if queue is None or queue.get_jobs_by_name(name):
        return False
    queue.run_once(callback, when=when, name=name,
                   job_kwargs={"misfire_grace_time": None})
    return True


def _kubernetes_refresh_interval(bundle):
    """Schedule only explicitly configured, enabled organization sources."""
    topology = getattr(bundle.settings, "topology", None)
    collectors = getattr(topology, "collectors", None)
    kubernetes = getattr(topology, "kubernetes", None)
    if (not getattr(topology, "enabled", True) or collectors is None
            or not collectors.enabled("kubernetes") or kubernetes is None
            or not kubernetes.clusters):
        return 0
    return kubernetes.refresh_interval_seconds


def _kubernetes_refresh_poll(owner, bundle, name):
    """Retain one organization binding for each post-completion poll chain."""
    async def poll(context):
        interval = _kubernetes_refresh_interval(bundle)
        if not context.application.running or interval <= 0:
            return
        started = time.perf_counter()
        try:
            with organization_scope(owner):
                resident = await bundle.topology2.refresh_domains(sources=("kubernetes",))
            logger.info("Kubernetes topology refresh completed organization=%s generation=%s",
                        owner, resident.generation)
        except Exception:
            logger.exception("Kubernetes topology refresh failed organization=%s; previous generation retained", owner)
        # Cancellation propagates before scheduling. A source disabled while a
        # read was running also retires this chain without another API request.
        interval = _kubernetes_refresh_interval(bundle)
        if context.application.running and interval > 0:
            minimum = min(interval, bundle.settings.agent.topology2_query.refresh_min_delay_seconds)
            delay = max(minimum, interval - (time.perf_counter() - started))
            schedule_poll(context.application, poll, when=delay, name=name)
    return poll


def schedule_kubernetes_refresh(application, container):
    """Reuse the application JobQueue without coupling API reads to host TTLs."""
    for owner, bundle in (getattr(container, "organizations", None) or {None: container}).items():
        interval = _kubernetes_refresh_interval(bundle)
        if interval <= 0:
            continue
        if application.job_queue is None:
            raise RuntimeError("Telegram JobQueue is unavailable; install python-telegram-bot[job-queue]")
        name = "topology2-kubernetes-refresh" + (":" + owner if owner is not None else "")
        if schedule_poll(application, _kubernetes_refresh_poll(owner, bundle, name), when=interval, name=name):
            logger.info("Kubernetes topology refresh scheduled organization=%s interval_seconds=%s", owner, interval)


async def topology_operation(container, method):
    results, failures = [], []
    for owner, bundle in (getattr(container, "organizations", None) or {None: container}).items():
        with organization_scope(owner):
            try:
                results.append(await getattr(bundle.topology2, method)())
            except Exception as exc:
                failures.append(exc)
                logger.exception("Organization topology operation failed organization=%s method=%s", owner, method)
    if not results and failures:
        raise failures[0]
    return results


# Create the Telegram application and attach its commands and message handlers.
# Concurrency, access checks, and update handling are configured here before polling
# begins.
def build_telegram_application(
    container: Container, *, runtime_revision: str | None = None
) -> Application:
    authorized = AuthorizedMessageFilter(
        container.settings.telegram.enabled_user_ids,
        container.settings.telegram.allowed_chat_ids,
        settings=container.settings,
    )

    # Initialize application services after the Telegram client is ready.
    # Warm shared dependencies and register the operator-facing command list.
    async def post_init(application: Application) -> None:
        await container.redis.ping()
        await topology_operation(container, "initialize")
        await container.agent.initialize()
        persistence = container.settings.agent.persistence
        if persistence.enabled:
            await container.persistence_worker.initialize()
            await container.segment_manager.recover_stalled_archives()
        if not container.settings.session_lifecycle.retention_cleanup_enabled:
            # Remove legacy TTLs before the first scheduled janitor run so old
            # conversations cannot expire during the preservation rollout.
            await container.sessions.run_janitor()
        await set_commands(application)
        schedule_kubernetes_refresh(application, container)
        refresh = getattr(container.settings.agent, "topology2_query", None)
        if refresh is not None and (
            refresh.static_ttl_seconds > 0
        ) and application.job_queue is None:
            raise RuntimeError(
                "Telegram JobQueue is unavailable; install python-telegram-bot[job-queue]"
            )
        if refresh is not None and refresh.static_ttl_seconds > 0:
            interval = max(
                refresh.refresh_min_delay_seconds,
                refresh.static_ttl_seconds * refresh.refresh_ahead_ratio,
            )
            schedule_poll(application,
                topology2_static_refresh_job,
                when=interval,
                name="topology2-static-refresh",
            )
            logger.info(
                "Topology2 static refresh scheduled ttl_seconds=%s interval_seconds=%s",
                refresh.static_ttl_seconds,
                interval,
            )
        if persistence.enabled:
            if application.job_queue is None:
                raise RuntimeError(
                    "Telegram JobQueue is unavailable; install python-telegram-bot[job-queue]"
                )
            # The worker may spend several seconds summarizing a large closed
            # session. Schedule the next poll after completion instead of using
            # a fixed one-second interval that emits max_instances warnings.
            schedule_poll(application,
                persistence_worker_job,
                when=persistence.worker_first_run_seconds,
                name="persistence-outbox",
            )
            logger.info(
                "Persistence outbox scheduled interval_seconds=%s batch_size=%s",
                persistence.worker_interval_seconds,
                persistence.batch_size,
            )
        chat_warmup = container.settings.llm.chat_warmup
        if chat_warmup.enabled:
            if application.job_queue is None:
                raise RuntimeError(
                    "Telegram JobQueue is unavailable; install python-telegram-bot[job-queue]"
                )
            application.job_queue.run_repeating(
                chat_warmup_job,
                interval=chat_warmup.interval_seconds,
                first=chat_warmup.first_run_seconds,
                name="ollama-chat-warmup",
            )
            logger.info(
                "Ollama chat warmup scheduled model=%s interval_seconds=%s "
                "first_run_seconds=%s",
                chat_warmup.model,
                chat_warmup.interval_seconds,
                chat_warmup.first_run_seconds,
            )

        warmup = container.settings.llm.embedding_warmup
        if warmup.enabled:
            if application.job_queue is None:
                raise RuntimeError(
                    "Telegram JobQueue is unavailable; install python-telegram-bot[job-queue]"
                )
            application.job_queue.run_repeating(
                embedding_warmup_job,
                interval=warmup.interval_seconds,
                first=warmup.first_run_seconds,
                name="embedding-warmup",
            )
            logger.info(
                "Embedding warmup scheduled route=%s interval_seconds=%s "
                "first_run_seconds=%s",
                warmup.route,
                warmup.interval_seconds,
                warmup.first_run_seconds,
            )

        lifecycle = container.settings.session_lifecycle
        if lifecycle.janitor_enabled:
            if application.job_queue is None:
                raise RuntimeError(
                    "Telegram JobQueue is unavailable; install python-telegram-bot[job-queue]"
                )
            application.job_queue.run_repeating(
                session_janitor_job,
                interval=lifecycle.janitor_interval_seconds,
                first=lifecycle.janitor_first_run_seconds,
                name="session-janitor",
            )
            logger.info(
                "Session janitor scheduled interval_seconds=%s first_run_seconds=%s",
                lifecycle.janitor_interval_seconds,
                lifecycle.janitor_first_run_seconds,
            )


    # Produce post shutdown for Telegram presentation and delivery.
    async def post_shutdown(application: Application) -> None:
        for bundle in (getattr(container, "organizations", None) or {None: container}).values():
            bundle.topology2.close()
        if getattr(container, "web_search", None) is not None:
            await container.web_search.aclose()
        await container.redis.close()

    # Produce error handler for Telegram presentation and delivery.
    async def error_handler(update: object, context) -> None:
        logger.error("Unhandled Telegram update error", exc_info=context.error)

    async def topology2_static_refresh_job(context) -> None:
        started = time.perf_counter()
        try:
            residents = await topology_operation(container, "refresh")
            logger.info("Topology2 static refresh completed generations=%s", [r.generation for r in residents])
        except Exception:
            logger.exception("Topology2 static refresh failed; previous generation retained")
        finally:
            refresh = container.settings.agent.topology2_query
            elapsed = time.perf_counter() - started
            delay = max(
                refresh.refresh_min_delay_seconds,
                refresh.static_ttl_seconds * refresh.refresh_ahead_ratio - elapsed,
            )
            job_queue = context.application.job_queue
            if context.application.running and job_queue is not None:
                schedule_poll(context.application,
                    topology2_static_refresh_job,
                    when=delay,
                    name="topology2-static-refresh",
                )
                logger.info(
                    "Topology2 static refresh rescheduled delay_seconds=%.3f "
                    "elapsed_seconds=%.3f",
                    delay,
                    elapsed,
                )

    # Produce chat warmup job for Telegram presentation and delivery.
    async def chat_warmup_job(context) -> None:
        warmup = container.settings.llm.chat_warmup
        started = time.perf_counter()
        try:
            model = container.models.model(warmup.model)
            connection = container.models.connection(model.connections[0])
            base_url = str(connection.base_url).rstrip("/")
            timeout = httpx.Timeout(15.0)
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    f"{base_url}/api/generate",
                    json={
                        "model": model.model,
                        "prompt": "",
                        "stream": False,
                        "keep_alive": warmup.keep_alive,
                        "options": {"num_ctx": warmup.context_length},
                    },
                )
                response.raise_for_status()
            logger.info(
                "OLLAMA_CHAT_WARMUP status=ok model=%s context_length=%d "
                "keep_alive=%s duration_ms=%d",
                model.model,
                warmup.context_length,
                warmup.keep_alive,
                round((time.perf_counter() - started) * 1000),
            )

        except Exception as exc:  # noqa: BLE001 - startup warmup must be best-effort
            logger.warning(
                "OLLAMA_CHAT_WARMUP status=error model=%s duration_ms=%d "
                "error_type=%s error=%s",
                warmup.model,
                round((time.perf_counter() - started) * 1000),
                type(exc).__name__,
                str(exc),
            )

    # Produce host card refresh job for Telegram presentation and delivery.

    # Produce embedding warmup job for Telegram presentation and delivery.
    async def embedding_warmup_job(context) -> None:
        warmup = container.settings.llm.embedding_warmup
        started = time.perf_counter()
        try:
            result = await container.embeddings.embed_query_result(
                warmup.text,
                route_name=warmup.route,
            )
            logger.info(
                "EMBEDDING_WARMUP status=ok route=%s model=%s duration_ms=%d",
                warmup.route,
                result.descriptor.model,
                round((time.perf_counter() - started) * 1000),
            )
        except Exception as exc:  # noqa: BLE001 - scheduled warmup must be best-effort
            logger.warning(
                "EMBEDDING_WARMUP status=error route=%s duration_ms=%d "
                "error_type=%s error=%s",
                warmup.route,
                round((time.perf_counter() - started) * 1000),
                type(exc).__name__,
                str(exc),
            )

    # Produce session janitor job for Telegram presentation and delivery.
    async def session_janitor_job(context) -> None:
        # Recover a vanished schedule through the existing janitor, never start
        # a second active worker. Stream leases protect multi-process recovery.
        if container.settings.agent.persistence.enabled and not container.persistence_worker.running:
            if schedule_poll(context.application, persistence_worker_job, when=0, name="persistence-outbox"):
                logger.warning("PERSISTENCE_POLL_RECOVERED")
        try:
            inactivity = await container.segment_manager.close_inactive_sessions()
            stats = await container.sessions.run_janitor()
            stats.update(inactivity)
            if stats["lock_acquired"]:
                logger.info("Session janitor completed stats=%s", stats)
            else:
                logger.info("Session janitor skipped: lock is held by another instance")
        except Exception:
            logger.exception("Session janitor failed")

    # Produce persistence worker job for Telegram presentation and delivery.
    async def persistence_worker_job(context) -> None:
        try:
            stats = await container.persistence_worker.run_once()
            if stats["claimed"]:
                logger.info("Persistence outbox completed stats=%s", stats)
        except Exception:
            logger.exception("Persistence outbox worker failed")
        finally:
            job_queue = context.application.job_queue
            if context.application.running and job_queue is not None:
                schedule_poll(context.application,
                    persistence_worker_job,
                    when=(
                        container.settings.agent.persistence.worker_interval_seconds
                    ),
                    name="persistence-outbox",
                )

    # Produce weekly network discovery job for Telegram presentation and delivery.

    builder = Application.builder()
    if runtime_revision is not None:
        builder.application_class(
            _DeploymentReadinessApplication, {"runtime_revision": runtime_revision}
        )
    application = (
        builder
        .token(container.settings.bot_token.get_secret_value())
        .concurrent_updates(container.settings.telegram.concurrent_updates)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["container"] = container
    application.bot_data["telegram_runtime"] = TelegramRuntime()

    application.add_handler(CommandHandler("hello", hello_command, filters=authorized))
    application.add_handler(CommandHandler("persona", persona_command, filters=authorized))
    application.add_handler(CommandHandler("organization", organization_command, filters=authorized))
    application.add_handler(CommandHandler("chat_new", new_command, filters=authorized))
    application.add_handler(CommandHandler("chat_end", end_command, filters=authorized))
    application.add_handler(
        CommandHandler("chat_status", status_command, filters=authorized)
    )
    application.add_handler(
        CommandHandler("live_crit", live_crit_command, filters=authorized)
    )
    application.add_handler(
        CommandHandler("live_discovery", live_discovery_command, filters=authorized)
    )
    application.add_handler(
        CommandHandler("profiling", profile_command, filters=authorized)
    )
    application.add_handler(
        CommandHandler("graph2_dump", graph2_dump_command, filters=authorized)
    )
    # Keep the dispatcher pattern broad enough that a malformed/stale Nerdush
    # callback receives an explicit answer instead of being silently ignored.
    # The handler performs the strict validation before reading retained data.
    application.add_handler(
        CallbackQueryHandler(reply_page_callback, pattern=r"^nerdush:page:")
    )
    application.add_handler(CallbackQueryHandler(persona_callback, pattern=r"^nerdush:persona:"))
    application.add_handler(CallbackQueryHandler(organization_callback, pattern=r"^nerdush:organization:"))
    application.add_handler(
        MessageHandler(
            authorized
            & ~filters.COMMAND
            & (filters.TEXT | filters.PHOTO | filters.Document.ALL),
            handle_message,
        )
    )
    for handlers in application.handlers.values():
        for handler in handlers:
            handler.callback = scoped_handler(container.settings, handler.callback)
    application.add_error_handler(error_handler)
    return application

# Register Telegram commands, message handlers, and update concurrency.

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from datetime import time as wall_time
from zoneinfo import ZoneInfo

import httpx
from telegram.ext import Application, CommandHandler, MessageHandler, filters

from nerdush.bootstrap import Container

from .access import AuthorizedMessageFilter
from .handlers import (
    end_command,
    graph2_dump_command,
    handle_message,
    hello_command,
    live_crit_command,
    new_command,
    profile_command,
    resident_dump_command,
    set_commands,
    status_command,
)
from .runtime import TelegramRuntime

logger = logging.getLogger(__name__)


# Create the Telegram application and attach its commands and message handlers.
# Concurrency, access checks, and update handling are configured here before polling
# begins.
def build_telegram_application(container: Container) -> Application:
    authorized = AuthorizedMessageFilter(
        container.settings.telegram.allowed_user_ids,
        container.settings.telegram.allowed_chat_ids,
    )

    # Initialize application services after the Telegram client is ready.
    # Warm shared dependencies and register the operator-facing command list.
    async def post_init(application: Application) -> None:
        await container.redis.ping()
        await container.topology2.initialize()
        await container.topology_repository.initialize()
        card_refresh = container.settings.topology.host_card_refresh_seconds
        if application.job_queue is not None:
            application.job_queue.run_repeating(
                host_card_refresh_job,
                interval=card_refresh,
                first=card_refresh,
                name="host-card-refresh",
            )
        await container.agent.initialize()
        await container.conversation_segments.ensure_index()
        persistence = container.settings.agent.persistence
        if persistence.enabled:
            await container.persistence_worker.initialize()
        if not container.settings.session_lifecycle.retention_cleanup_enabled:
            # Remove legacy TTLs before the first scheduled janitor run so old
            # conversations cannot expire during the preservation rollout.
            await container.sessions.run_janitor()
        await set_commands(application)
        if persistence.enabled:
            if application.job_queue is None:
                raise RuntimeError(
                    "Telegram JobQueue is unavailable; install python-telegram-bot[job-queue]"
                )
            # The worker may spend several seconds summarizing a large closed
            # session. Schedule the next poll after completion instead of using
            # a fixed one-second interval that emits max_instances warnings.
            application.job_queue.run_once(
                persistence_worker_job,
                when=persistence.worker_first_run_seconds,
                name="persistence-outbox",
            )
            logger.info(
                "Persistence outbox scheduled interval_seconds=%s batch_size=%s",
                persistence.worker_interval_seconds,
                persistence.batch_size,
            )
        semantic_cache = container.settings.agent.context_broker.semantic_cache
        if semantic_cache.enabled and semantic_cache.background_validation_enabled:
            if application.job_queue is None:
                raise RuntimeError(
                    "Telegram JobQueue is unavailable; install "
                    "python-telegram-bot[job-queue]"
                )
            application.job_queue.run_repeating(
                understanding_cache_validation_job,
                interval=semantic_cache.validation_interval_seconds,
                first=semantic_cache.validation_first_run_seconds,
                name="understanding-cache-validation",
            )
            logger.info(
                "Understand cache validation scheduled interval_seconds=%s "
                "first_run_seconds=%s batch_size=%s",
                semantic_cache.validation_interval_seconds,
                semantic_cache.validation_first_run_seconds,
                semantic_cache.validation_batch_size,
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

        discovery_schedule = container.settings.topology
        if discovery_schedule.discovery_schedule_enabled:
            if application.job_queue is None:
                raise RuntimeError(
                    "Telegram JobQueue is unavailable; install "
                    "python-telegram-bot[job-queue]"
                )
            schedule_time = wall_time(
                hour=discovery_schedule.discovery_schedule_hour,
                minute=discovery_schedule.discovery_schedule_minute,
                tzinfo=ZoneInfo(discovery_schedule.discovery_schedule_timezone),
            )
            # python-telegram-bot uses Sunday=0, therefore Saturday=6.
            application.job_queue.run_daily(
                weekly_network_discovery_job,
                time=schedule_time,
                days=(6,),
                name="weekly-full-network-discovery",
            )
            logger.info(
                "Weekly full network discovery scheduled day=saturday time=%02d:%02d "
                "timezone=%s force=true",
                discovery_schedule.discovery_schedule_hour,
                discovery_schedule.discovery_schedule_minute,
                discovery_schedule.discovery_schedule_timezone,
            )

    # Produce post shutdown for Telegram presentation and delivery.
    async def post_shutdown(application: Application) -> None:
        await container.redis.close()

    # Produce error handler for Telegram presentation and delivery.
    async def error_handler(update: object, context) -> None:
        logger.error("Unhandled Telegram update error", exc_info=context.error)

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
    async def host_card_refresh_job(context) -> None:
        try:
            await container.topology_repository.refresh_host_cards()
        except Exception:
            logger.exception("Host card reconciliation failed")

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

    # Produce understanding cache validation job for Telegram presentation and delivery.
    async def understanding_cache_validation_job(context) -> None:
        try:
            stats = await container.understanding_cache.validate_pending()
            if stats["examined"]:
                logger.info("Understand cache validation completed stats=%s", stats)
        except Exception:
            logger.exception("Understand cache validation failed")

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
                job_queue.run_once(
                    persistence_worker_job,
                    when=(
                        container.settings.agent.persistence.worker_interval_seconds
                    ),
                    name="persistence-outbox",
                )

    # Produce weekly network discovery job for Telegram presentation and delivery.
    async def weekly_network_discovery_job(context) -> None:
        started = time.perf_counter()
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "nerdush.discovery",
                "run",
                "--mode",
                "full",
                "--force",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await process.communicate()
            output = stdout.decode("utf-8", errors="replace").strip()
            detail = stderr.decode("utf-8", errors="replace").strip()
            if process.returncode != 0:
                raise RuntimeError(detail or output or "discovery scheduler failed")
            payload = json.loads(output) if output else {}
            logger.info(
                "WEEKLY_NETWORK_DISCOVERY status=queued run_id=%s duration_ms=%d",
                payload.get("run_id"),
                round((time.perf_counter() - started) * 1000),
            )
        except Exception:
            logger.exception(
                "WEEKLY_NETWORK_DISCOVERY status=error duration_ms=%d",
                round((time.perf_counter() - started) * 1000),
            )

    application = (
        Application.builder()
        .token(container.settings.bot_token.get_secret_value())
        .concurrent_updates(container.settings.telegram.concurrent_updates)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["container"] = container
    application.bot_data["telegram_runtime"] = TelegramRuntime()

    application.add_handler(CommandHandler("hello", hello_command, filters=authorized))
    application.add_handler(CommandHandler("chat_new", new_command, filters=authorized))
    application.add_handler(CommandHandler("chat_end", end_command, filters=authorized))
    application.add_handler(
        CommandHandler("chat_status", status_command, filters=authorized)
    )
    application.add_handler(
        CommandHandler("live_crit", live_crit_command, filters=authorized)
    )
    application.add_handler(
        CommandHandler("profiling", profile_command, filters=authorized)
    )
    application.add_handler(
        CommandHandler("resident_dump", resident_dump_command, filters=authorized)
    )
    application.add_handler(
        CommandHandler("graph2_dump", graph2_dump_command, filters=authorized)
    )
    application.add_handler(
        MessageHandler(
            authorized
            & ~filters.COMMAND
            & (filters.TEXT | filters.PHOTO | filters.Document.ALL),
            handle_message,
        )
    )
    application.add_error_handler(error_handler)
    return application

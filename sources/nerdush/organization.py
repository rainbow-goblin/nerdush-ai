"""Trusted organization context for the existing application services.

Configuration owns the bindings. This module only carries an already-authorized
binding through asyncio/thread work and dispatches existing service instances.
It does not interpret user text, store inventory, or create another agent.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from inspect import getattr_static
import hashlib


_current_organization: ContextVar[str | None] = ContextVar("nerdush_organization", default=None)
_conversation_namespace: ContextVar[str] = ContextVar("nerdush_conversation_namespace", default="telegram")


def organization_id() -> str | None:
    return _current_organization.get()


@contextmanager
def organization_scope(value: str | None, namespace: str | None = None):
    current = organization_id()
    if current is not None and value != current:
        raise PermissionError("organization_scope_mismatch")
    token = _current_organization.set(value)
    namespace_token = _conversation_namespace.set(namespace or _conversation_namespace.get())
    try:
        yield
    finally:
        _current_organization.reset(token)
        _conversation_namespace.reset(namespace_token)


def conversation_namespace() -> str:
    return _conversation_namespace.get()


@contextmanager
def thread_scope(settings, thread_id: str):
    """Recover a trusted organization binding for requests and outbox retries."""
    if settings is None or not settings.organizations:
        yield
        return
    selected = settings.organization_for_thread(thread_id)
    if selected is None:
        raise PermissionError("organization_thread_not_bound")
    organization = settings.organizations[selected]
    with organization_scope(selected, organization.conversation_namespace or selected):
        yield


def scoped_job(settings, handler):
    """Reuse existing outbox payload identities, including pre-upgrade jobs."""
    @wraps(handler)
    async def run(payload):
        if payload.get("schema_version") != "v3":
            return await handler(payload)
        with thread_scope(settings, payload["thread_id"]):
            return await handler(payload)
    return run


def organization_request(handler):
    """Validate before request state is created, including direct agent callers."""
    @wraps(handler)
    async def run(self, thread_id, *args, **kwargs):
        settings = getattr(self, "organization_settings", None)
        if settings is not None and settings.organizations:
            settings.authorize_thread(thread_id)
        with thread_scope(settings, thread_id):
            return await handler(self, thread_id, *args, **kwargs)
    return run


@contextmanager
def operator_scope(settings, selected=None):
    """Local tools retain the single-organization default and reject ambiguity."""
    if selected is None and len(settings.organizations) == 1:
        selected = next(iter(settings.organizations))
    if settings.organizations and selected not in settings.organizations:
        raise ValueError("select a configured --organization for this operation")
    if selected is not None and selected not in settings.organizations:
        raise ValueError("unknown organization")
    with organization_scope(selected):
        yield


def cache_key(value: str, *, owner: str | None = None, domain: str | None = None) -> str:
    """Keep existing cache mechanics while separating identical source locators."""
    selected = owner or organization_id()
    value = f"nerdush:organization:{selected}:{value}" if selected else value
    return value + ":domain:" + hashlib.sha256(domain.encode()).hexdigest() if domain else value


class OrganizationService:
    """Dispatch one existing service interface within a bound organization."""

    def __init__(self, services: dict, attribute: str):
        self._services = services
        self._attribute = attribute

    def _selected(self):
        selected = organization_id()
        if selected is None and len(self._services) == 1:
            selected = next(iter(self._services))
        if selected not in self._services:
            raise PermissionError("organization_scope_required")
        return getattr(self._services[selected], self._attribute)

    def __getattr__(self, name):
        # Select the *call* in its request context. Capturing a bound method
        # here would permanently bind an NLP/tool callback to the first org.
        if name.startswith("__"):
            raise AttributeError(name)
        sample = getattr(next(iter(self._services.values())), self._attribute)
        # Inspect the interface without invoking properties or binding a
        # callback to an arbitrary organization's data.
        if callable(getattr_static(type(sample), name, None)):
            def dispatch(*args, **kwargs):
                return getattr(self._selected(), name)(*args, **kwargs)
            return dispatch
        return getattr(self._selected(), name)

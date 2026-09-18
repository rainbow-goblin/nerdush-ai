"""Process-local atomic publication; failed builds never replace a generation."""

from threading import Lock

from .runtime import RuntimeCatalog


class CatalogNotReady(RuntimeError):
    pass


class CatalogConflict(RuntimeError):
    pass


class CatalogStore:
    def __init__(self):
        self._lock = Lock()
        self._current: RuntimeCatalog | None = None

    def read(self) -> RuntimeCatalog:
        with self._lock:
            if self._current is None:
                raise CatalogNotReady("runtime catalog has not been published")
            return self._current

    def publish(self, candidate: RuntimeCatalog, *, expected_digest: str | None) -> RuntimeCatalog:
        if not isinstance(candidate, RuntimeCatalog):
            raise TypeError("only a fully compiled RuntimeCatalog can be published")
        with self._lock:
            actual = None if self._current is None else self._current.fingerprint
            if actual != expected_digest:
                raise CatalogConflict("catalog changed while the candidate was being compiled")
            if actual == candidate.fingerprint:
                return self._current
            self._current = candidate
            return candidate

"""Second-generation topology graph: declared records, fragment merge, one read entry.

This package is additive. Nothing in ``nerdush.topology`` is imported from here
and nothing here is imported by the existing runtime except the private
``/graph2_dump`` Telegram command.
"""

from .model import Fragment, Run, Snapshot
from .schema import Declaration, SchemaError, load_declaration

__all__ = ["Declaration", "Fragment", "Run", "SchemaError", "Snapshot", "load_declaration"]

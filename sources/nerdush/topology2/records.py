"""Public record names compiled from YAML/schema.yml; no fields are declared here."""

from .class_factory import (  # noqa: F401 - public conversion API
    RecordError, default_declaration, factory_for, from_mapping, to_mapping,
)

_FACTORY = factory_for(default_declaration())
globals().update(_FACTORY.classes)

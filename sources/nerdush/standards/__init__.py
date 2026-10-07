"""YAML-defined standards shared by models, infrastructure queries and delivery."""

from .interface import InterfaceStandard, load_standard

__all__ = ["InterfaceStandard", "load_standard"]

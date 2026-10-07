"""Execute deterministic NLP plans through the infrastructure query standard.

The compiled NLP router keeps its action IDs and slot grammar. This module
translates those slots using the configured YAML catalogue, then calls exactly
the same query service as the model. It never reaches source collectors or
performs calculations in the answer renderer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class ActionCatalog:
    """Load action declarations from an explicit configuration-owned path."""

    document: dict[str, Any]

    @classmethod
    def load(cls, path: str | Path, *, standard: Any = None) -> ActionCatalog:
        """Reject broken application declarations before serving user requests."""
        document = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise TypeError("Action catalogue must be a YAML mapping")
        for section in ("actions", "commands", "labels", "fragments", "host_selection", "combined_presentation"):
            if not isinstance(document.get(section), dict):
                raise TypeError(f"Action catalogue requires mapping: {section}")
        for section in ("actions", "commands"):
            for name, declaration in document[section].items():
                if not isinstance(declaration, dict) or not isinstance(
                    declaration.get("presentation"), dict
                ):
                    raise TypeError(f"{section} requires presentation declaration: {name}")
                if not isinstance(declaration.get("query"), str) and not isinstance(
                    declaration.get("selectors"), dict
                ):
                    raise TypeError(f"{section} requires query or selectors: {name}")
                if standard is not None:
                    standard.models["Presentation"].model_validate(declaration["presentation"])
        if standard is not None:
            standard.models["Presentation"].model_validate(document["combined_presentation"])
        return cls(document)

    def label(self, key: str, language: str, **values: Any) -> str:
        """Choose a configured translation while retaining source diagnostics."""
        translations = self.document["labels"][key]
        return translations.get(language, translations["en"]).format_map(values)


class InfrastructureActions:
    """Keep deterministic routing on the model's evidence and result pipeline."""

    def __init__(self, service: Any, action_catalog: ActionCatalog) -> None:
        """Reuse the registered source service and the configured action catalogue."""
        self.service = service
        self.catalog = action_catalog

    async def execute(
        self, plan: list[dict], *, language: str, scope: str
    ) -> Any:
        """Execute narrow declared queries and return a normalized standard answer.

        A failed source or unsupported collection stays an explicit evidence
        gap. Ambiguous references include the resolver's alternatives and never
        choose a host merely to continue execution.
        """
        references: list[str] = []
        caveats: list[str] = []
        presentations: list[dict] = []
        for item in plan:
            name = item.get("action_id")
            declaration = self.catalog.document["actions"].get(name)
            if declaration is None:
                caveats.append(self.catalog.label(
                    "unsupported_action", language, action=name
                ))
                continue
            slots = item.get("slots", {})
            query_template = declaration.get("query")
            if "selectors" in declaration:
                selector = str(slots.get(declaration["selector_slot"], ""))
                query_template = declaration["selectors"].get(selector)
                if query_template is None:
                    caveats.append(self.catalog.label(
                        "unsupported_selector", language, selector=selector
                    ))
                    continue
            names: list[str] = []
            resolved = True
            for slot in declaration.get("host_slots", []):
                if slot not in slots:
                    if slot in declaration.get("required_host_slots", []):
                        caveats.append(self.catalog.label(
                            "missing_host_slot", language, slot=slot
                        ))
                        resolved = False
                    continue
                selector = str(slots[slot])
                identity = await self.service.resolve_identity(selector)
                canonical = identity.get("canonical_name")
                if identity.get("status") != "verified" or not isinstance(canonical, str):
                    caveats.append(self._identity_note(identity, selector, language))
                    resolved = False
                    continue
                if "\n" in canonical or "\r" in canonical:
                    caveats.append(self.catalog.label(
                        "invalid_host_name", language, host=selector
                    ))
                    resolved = False
                    continue
                names.append(canonical)
            if not resolved:
                continue
            query = self._query(query_template, names)
            result = await self.service.query(query, scope=scope)
            reference = result.get("result_ref")
            if reference and reference not in references:
                references.append(reference)
            issues = result.get("issues", [])
            for issue in issues:
                if not isinstance(issue, dict):
                    continue
                message = str(issue.get("message") or issue.get("error") or issue.get("code"))
                caveats.append(self.catalog.label(
                    "source_issue", language,
                    source=issue.get("source", ""), message=message
                ))
            if result.get("error") and not issues:
                caveats.append(self.catalog.label(
                    "source_issue", language, source=result.get("source", ""),
                    message=str(result["error"])
                ))
            if self._incomplete(result) and not issues and not result.get("error"):
                caveats.append(self.catalog.label("incomplete_coverage", language))
            presentations.append(dict(declaration["presentation"]))
        presentation = (
            presentations[0] if len(presentations) == 1
            else dict(self.catalog.document["combined_presentation"])
        )
        presentation["result_refs"] = references
        presentation["language"] = language
        return self.service.standard.normalize_answer({
            "content": {"caveats": list(dict.fromkeys(caveats))},
            "presentation": presentation,
        })

    @staticmethod
    def _incomplete(result: dict) -> bool:
        """Check evidence coverage independently from bounded preview length."""
        if "execution_status" in result:
            coverage = result.get("coverage", {})
            return (
                result["execution_status"] != "complete"
                or any(coverage.get(key) != "complete"
                       for key in ("objects", "fields", "predicates"))
            )
        return not result.get("query_complete", False)

    def _query(self, template: str, names: list[str]) -> str:
        """Substitute declared query fragments and escaped identity selections."""
        selection = self.catalog.document["host_selection"]
        fields = dict(self.catalog.document["fragments"])
        fields["host_header"] = (
            selection["single"].format(host=names[0]) if len(names) == 1 else ""
        )
        filters = [
            selection["filter"].format(name=json.dumps(name, ensure_ascii=False))
            for name in names
        ]
        if len(filters) > 1:
            filters.append(selection["or"].format(count=len(filters)))
        fields["host_filters"] = "\n".join(filters)
        return "\n".join(line for line in template.format_map(fields).splitlines() if line)

    def _identity_note(self, identity: dict, selector: str, language: str) -> str:
        """Expose alternative identities or the specific resolver failure."""
        alternatives = identity.get("alternatives") or identity.get("candidates") or []
        labels = []
        for value in alternatives:
            if isinstance(value, dict):
                labels.append(str(
                    value.get("canonical_name") or value.get("name")
                    or value.get("asset_id") or value
                ))
            else:
                labels.append(str(value))
        if not labels:
            labels = [str(value) for value in identity.get("asset_ids", [])]
        if labels:
            return self.catalog.label(
                "ambiguous_identity", language, host=selector,
                alternatives=", ".join(labels)
            )
        return self.catalog.label(
            "unresolved_identity", language, host=selector,
            reason=identity.get("error") or identity.get("status")
        )

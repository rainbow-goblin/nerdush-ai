"""Load the operator-owned YAML NLP source tree.

The YAML files are the human-editable source of truth.  Compiled grammar data
is derived from these inputs and is never maintained independently.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

import yaml

from nerdush.contracts.base import digest
from nerdush.contracts.catalog_resources import (ActionSpec, NlpDatasetSpec,
                                                  NlpPhrasePolicy)

logger = logging.getLogger(__name__)


class _UniqueLoader(yaml.SafeLoader):
    """Reject duplicate YAML keys in operator-maintained NLP sources."""


def _mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ValueError("duplicate_nlp_source_key")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


@dataclass(frozen=True, slots=True)
class NlpSourceBundle:
    actions: Mapping[str, dict]
    datasets: tuple[NlpDatasetSpec, ...]
    fingerprint: str


def _read(path: Path) -> dict:
    try:
        value = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueLoader)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"nlp_source_invalid:{path.name}") from exc
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError(f"nlp_source_object_required:{path.name}")
    return value


def _files(directory: Path) -> tuple[Path, ...]:
    if not directory.is_dir():
        raise ValueError(f"nlp_source_directory_missing:{directory}")
    files = tuple(sorted(directory.glob("*.yml")))
    if not files:
        raise ValueError(f"nlp_source_directory_empty:{directory}")
    if any(path.is_symlink() or path.parent.resolve() != directory.resolve() for path in files):
        raise ValueError(f"nlp_source_path_not_regular:{directory}")
    return files


def _tool_catalog(path: Path) -> dict:
    value = _read(path)
    if set(value) != {"schema", "tools"} or value["schema"] != "nerdush-action-tool-catalog/v1":
        raise ValueError("nlp_tool_catalog_schema_invalid")
    tools = value["tools"]
    if not isinstance(tools, dict) or not tools:
        raise ValueError("nlp_tool_catalog_empty")
    return value


def _action_sources(directory: Path, tool_catalog: dict) -> dict[str, dict]:
    result = {}
    tools = tool_catalog["tools"]
    required = {"schema", "action_id", "description", "priority", "composable",
                "slots", "steps", "result", "limits", "policy"}
    for path in _files(directory):
        value = _read(path)
        if set(value) != required or value["schema"] != "nerdush-action/v2":
            raise ValueError(f"nlp_action_schema_invalid:{path.name}")
        action_id = value.get("action_id")
        if action_id != path.stem or action_id in result:
            raise ValueError(f"nlp_action_identity_invalid:{path.name}")
        if not isinstance(value["description"], str) or not value["description"].strip():
            raise ValueError(f"nlp_action_description_invalid:{action_id}")
        if not isinstance(value["slots"], dict) or not isinstance(value["steps"], list) or not value["steps"]:
            raise ValueError(f"nlp_action_structure_invalid:{action_id}")
        step_ids = set()
        for step in value["steps"]:
            if not isinstance(step, dict) or not isinstance(step.get("id"), str) or step["id"] in step_ids:
                raise ValueError(f"nlp_action_step_invalid:{action_id}")
            step_ids.add(step["id"])
            if step.get("type") != "tool":
                continue
            tool_id = step.get("tool")
            if tool_id not in tools:
                raise ValueError(f"nlp_action_tool_unknown:{action_id}:{tool_id}")
            arguments = step.get("arguments", {})
            declared = tools[tool_id].get("arguments", {})
            if not isinstance(arguments, dict) or not set(arguments) <= set(declared):
                raise ValueError(f"nlp_action_tool_arguments_invalid:{action_id}:{tool_id}")
            missing = {name for name, spec in declared.items()
                       if isinstance(spec, dict) and spec.get("required") is True} - set(arguments)
            if missing:
                raise ValueError(f"nlp_action_tool_arguments_missing:{action_id}:{tool_id}")
        result[action_id] = value
    return result


def _phrase(value, *, dataset_id: str) -> NlpPhrasePolicy:
    if isinstance(value, str):
        text = value
        allow_short_anchor = False
        match_scope = "full_utterance"
    elif isinstance(value, dict) and set(value) <= {"text", "allow_short_anchor", "match_scope"}:
        text = value.get("text")
        if value.get("allow_short_anchor") not in {None, True, False}:
            raise ValueError(f"nlp_phrase_option_invalid:{dataset_id}")
        if value.get("match_scope") not in {None, "full_clause", "full_utterance"}:
            raise ValueError(f"nlp_phrase_scope_invalid:{dataset_id}")
        allow_short_anchor = bool(value.get("allow_short_anchor", False))
        match_scope = value.get("match_scope") or "full_utterance"
    else:
        raise ValueError(f"nlp_phrase_invalid:{dataset_id}")
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f"nlp_phrase_empty:{dataset_id}")
    return NlpPhrasePolicy(text=text.strip(), allow_short_anchor=allow_short_anchor,
                           match_scope=match_scope)


def _action_datasets(directory: Path, actions: Mapping[str, dict],
                     languages: tuple[str, ...], tool_catalog: dict) -> tuple[NlpDatasetSpec, ...]:
    result = []
    expected_files = set(actions)
    for language in languages:
        language_dir = directory / language
        files = _files(language_dir)
        if {path.stem for path in files} != expected_files:
            raise ValueError(f"nlp_dataset_action_set_mismatch:{language}")
        for path in files:
            value = _read(path)
            required = {"schema", "action_id", "language", "source", "priority", "phrases"}
            if set(value) != required or value["schema"] != "nerdush-intent-dataset/v2":
                raise ValueError(f"nlp_dataset_schema_invalid:{language}:{path.name}")
            action_id = value.get("action_id")
            if action_id != path.stem or action_id not in actions or value.get("language") != language:
                raise ValueError(f"nlp_dataset_identity_invalid:{language}:{path.name}")
            raw_phrases = value.get("phrases")
            if not isinstance(raw_phrases, list) or not raw_phrases:
                raise ValueError(f"nlp_dataset_empty:{language}:{action_id}")
            dataset_id = f"monitoring.{action_id}:{language}"
            policies = tuple(_phrase(item, dataset_id=dataset_id) for item in raw_phrases)
            result.append(NlpDatasetSpec(dataset_id=dataset_id,
                group_id="monitoring." + action_id, language=language, kind="action",
                action_id="monitoring." + action_id,
                phrases=tuple(item.text for item in policies), phrase_policies=policies,
                source_digest=digest({"action": actions[action_id], "dataset": value,
                                      "tool_catalog": tool_catalog})))
    return tuple(result)


def _evidence_datasets(directory: Path, languages: tuple[str, ...]) -> tuple[NlpDatasetSpec, ...]:
    result = []
    expected = None
    for language in languages:
        files = _files(directory / language)
        stems = {path.stem for path in files}
        expected = stems if expected is None else expected
        if stems != expected:
            raise ValueError(f"nlp_evidence_set_mismatch:{language}")
        for path in files:
            value = _read(path)
            required = {"schema", "dataset_id", "language", "data_paths", "phrases"}
            if set(value) != required or value["schema"] != "nerdush-evidence-dataset/v1":
                raise ValueError(f"nlp_evidence_schema_invalid:{language}:{path.name}")
            dataset_id = value.get("dataset_id")
            if dataset_id != path.stem or value.get("language") != language:
                raise ValueError(f"nlp_evidence_identity_invalid:{language}:{path.name}")
            paths = value.get("data_paths")
            raw_phrases = value.get("phrases")
            if (not isinstance(paths, list) or not paths or any(not isinstance(item, str) for item in paths)
                    or not isinstance(raw_phrases, list) or not raw_phrases):
                raise ValueError(f"nlp_evidence_content_invalid:{language}:{path.name}")
            identity = f"monitoring.evidence.{dataset_id}:{language}"
            policies = tuple(_phrase(item, dataset_id=identity) for item in raw_phrases)
            result.append(NlpDatasetSpec(dataset_id=identity,
                group_id="monitoring.evidence." + dataset_id, language=language,
                kind="evidence", data_paths=tuple(paths),
                phrases=tuple(item.text for item in policies),
                source_digest=digest(value)))
    return tuple(result)


def _validate_action_contracts(sources: Mapping[str, dict], actions: tuple[ActionSpec, ...],
                               schemas: Mapping[str, dict]) -> None:
    enabled = {action.action_id.removeprefix("monitoring."): action
               for action in actions if action.nlp_enabled}
    if set(sources) != set(enabled):
        raise ValueError("nlp_action_runtime_set_mismatch")
    for source_id, source in sources.items():
        action = enabled[source_id]
        schema = schemas[action.input_schema]
        declared = source["slots"]
        if set(declared) != set(schema.get("properties", {})):
            raise ValueError(f"nlp_action_slot_set_mismatch:{source_id}")
        required = set(schema.get("required", ()))
        for name, slot in declared.items():
            if not isinstance(slot, dict) or set(slot) != {"type", "required", "max_tokens"}:
                raise ValueError(f"nlp_action_slot_invalid:{source_id}:{name}")
            runtime = schema["properties"][name].get("x-nerdush-slot", {})
            if slot["type"] != runtime.get("kind") or bool(slot["required"]) != (name in required):
                raise ValueError(f"nlp_action_slot_contract_mismatch:{source_id}:{name}")


def load_nlp_sources(*, actions_directory: Path, datasets_directory: Path,
                     evidence_directory: Path, tool_catalog_file: Path,
                     languages: tuple[str, ...], actions: tuple[ActionSpec, ...],
                     schemas: Mapping[str, dict]) -> NlpSourceBundle:
    """Load and cross-check the complete multilingual source tree."""
    tool_catalog = _tool_catalog(tool_catalog_file)
    action_sources = _action_sources(actions_directory, tool_catalog)
    _validate_action_contracts(action_sources, actions, schemas)
    datasets = (_action_datasets(datasets_directory, action_sources, languages, tool_catalog)
                + _evidence_datasets(evidence_directory, languages))
    material = {"actions": action_sources,
                "datasets": [item.model_dump(mode="json") for item in datasets],
                "tool_catalog": tool_catalog}
    fingerprint = digest(material)
    logger.info("NLP_SOURCES_READY actions=%s datasets=%s languages=%s fingerprint=%s",
                len(action_sources), len(datasets), len(languages), fingerprint)
    return NlpSourceBundle(MappingProxyType(action_sources), datasets, fingerprint)

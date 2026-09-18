"""One normalized UD analysis reference shared by action and evidence matching."""

from __future__ import annotations

from typing import Literal, Self
from pydantic import model_validator
from .base import Digest, FrozenValue, Identifier, NonNegative, Positive, Text, unique


class MorphFeature(FrozenValue):
    name: Identifier
    value: Text


class UDToken(FrozenValue):
    sentence: Positive
    index: Positive
    head: NonNegative
    text: Text
    lemma: str
    upos: Identifier
    deprel: Identifier
    start: NonNegative
    end: Positive
    features: tuple[MorphFeature, ...] = ()

    @model_validator(mode="after")
    def valid_token(self) -> Self:
        if self.end <= self.start or self.head == self.index:
            raise ValueError("invalid token offsets or self-headed token")
        if (self.head == 0) != (self.deprel == "root"):
            raise ValueError("root relation and head=0 must agree")
        unique(tuple(f.name for f in self.features), "UD features")
        return self


class UDAnalysis(FrozenValue):
    schema_id: Literal["nerdush.ud-analysis/v1"] = "nerdush.ud-analysis/v1"
    analysis_id: Identifier
    turn_id: Identifier
    input_digest: Digest
    analyzed_text_digest: Digest
    language: Identifier
    parser_revision: Identifier
    grammar_schema: Literal["nerdush-ud-grammar-frame/v5"] = "nerdush-ud-grammar-frame/v5"
    tokens: tuple[UDToken, ...]

    @model_validator(mode="after")
    def valid_document(self) -> Self:
        keys = tuple((t.sentence, t.index) for t in self.tokens)
        unique(keys, "UD token indices")
        if not keys or keys != tuple(sorted(keys)):
            raise ValueError("UD tokens must be nonempty and in sentence/index order")
        for sentence in {t.sentence for t in self.tokens}:
            items = [t for t in self.tokens if t.sentence == sentence]
            if sum(t.head == 0 for t in items) != 1:
                raise ValueError("a UD sentence must have exactly one root")
            heads = {t.index: t.head for t in items}
            for token in items:
                seen = set()
                current = token.index
                while current:
                    if current in seen or current not in heads:
                        raise ValueError("UD dependency cycle or missing head")
                    seen.add(current)
                    current = heads[current]
        return self

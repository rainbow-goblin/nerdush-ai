"""Convert one parser result into the canonical UD contract and matcher view."""

from nerdush.contracts.base import digest
from nerdush.contracts.input import TurnInput
from nerdush.contracts.linguistics import MorphFeature, UDAnalysis, UDToken
from .linguistic_backend import AnalyzedToken


def canonical_analysis(turn: TurnInput, document, parser_revision: str) -> UDAnalysis:
    values = []
    offsets = {}
    for global_index, token in enumerate(document.tokens):
        offsets.setdefault(token.sentence, global_index)
    for sentence, offset in offsets.items():
        rows = [(i, t) for i, t in enumerate(document.tokens) if t.sentence == sentence]
        roots = [i for i, t in rows if t.head == 0]
        if not roots:
            raise ValueError("parser_sentence_has_no_root")
        for i, t in rows:
            # Mirror v5's reviewed forest normalization within each sentence.
            head, relation = t.head, t.deprel.strip("'\"").lower()
            if head == 0 and i != roots[0]:
                head, relation = roots[0] + 1, "parataxis"
            elif head == 0:
                relation = "root"
            elif relation == "root":
                relation = "dep"
            features = tuple(MorphFeature(name=k, value=v) for k, v in sorted(
                piece.split("=", 1) for piece in t.feats.split("|") if "=" in piece))
            values.append(UDToken(sentence=sentence, index=i-offset+1, head=head-offset if head else 0,
                text=t.text, lemma=t.lemma, upos=t.upos, deprel=relation, start=t.start, end=t.end, features=features))
    return UDAnalysis(analysis_id="ud:" + digest((turn.fingerprint(), parser_revision)), turn_id=turn.turn_id,
        input_digest=turn.fingerprint(), analyzed_text_digest=digest(document.normalized_text),
        language=turn.language, parser_revision=parser_revision, tokens=tuple(values))


def matcher_tokens(analysis: UDAnalysis) -> tuple[AnalyzedToken, ...]:
    offsets = {}
    for i, token in enumerate(analysis.tokens):
        offsets.setdefault(token.sentence, i)
    return tuple(AnalyzedToken(text=t.text, lemma=t.lemma, upos=t.upos,
        feats="|".join(f.name + "=" + f.value for f in t.features),
        head=t.head + offsets[t.sentence] if t.head else 0, deprel=t.deprel,
        start=t.start, end=t.end, sentence=t.sentence) for t in analysis.tokens)

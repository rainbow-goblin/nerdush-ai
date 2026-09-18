import unittest

from nerdush.nlp.analysis import canonical_analysis, matcher_tokens
from nerdush.nlp.linguistic_backend import AnalysisDocument, AnalyzedToken, apply_lemma_overrides
from tests.contracts.fixtures import fixture


class AnalysisTests(unittest.TestCase):
    def document(self, tokens):
        return AnalysisDocument(language="en", text="Show A. Show B", normalized_text="Show A. Show B",
            backend="test", model="test", processors="test", tokens=tokens)

    def test_sentence_heads_roundtrip_to_one_shared_matcher_view(self):
        tokens = (
            AnalyzedToken(text="Show", lemma="show", upos="VERB", head=0, deprel="root", start=0, end=4),
            AnalyzedToken(text="A", lemma="A", upos="PROPN", head=1, deprel="obj", start=5, end=6),
            AnalyzedToken(text="Show", lemma="show", upos="VERB", head=0, deprel="root", start=8, end=12, sentence=2),
            AnalyzedToken(text="B", lemma="B", upos="PROPN", head=3, deprel="obj", start=13, end=14, sentence=2),
        )
        analysis = canonical_analysis(fixture().turn, self.document(tokens), "test-parser")
        self.assertEqual([(t.sentence, t.index, t.head) for t in analysis.tokens],
                         [(1, 1, 0), (1, 2, 1), (2, 1, 0), (2, 2, 1)])
        self.assertEqual([t.head for t in matcher_tokens(analysis)], [0, 1, 0, 3])
        self.assertEqual([t.sentence for t in matcher_tokens(analysis)], [1, 1, 2, 2])

    def test_forest_normalization_is_per_sentence_not_cross_sentence(self):
        tokens = (
            AnalyzedToken(text="Show", lemma="show", upos="VERB", head=0, deprel="root", start=0, end=4),
            AnalyzedToken(text="A", lemma="A", upos="PROPN", head=0, deprel="root", start=5, end=6),
            AnalyzedToken(text="Show", lemma="show", upos="VERB", head=0, deprel="root", start=8, end=12, sentence=2),
            AnalyzedToken(text="B", lemma="B", upos="PROPN", head=0, deprel="root", start=13, end=14, sentence=2),
        )
        analysis = canonical_analysis(fixture().turn, self.document(tokens), "test-parser")
        self.assertEqual([(t.head, t.deprel) for t in analysis.tokens],
                         [(0, "root"), (1, "parataxis"), (0, "root"), (1, "parataxis")])

    def test_morphology_is_preserved_and_stably_ordered(self):
        token = AnalyzedToken(text="Show", lemma="show", upos="VERB", head=0, deprel="root",
                              start=0, end=4, feats="VerbForm=Fin|Mood=Imp")
        analysis = canonical_analysis(fixture().turn, self.document((token,)), "test-parser")
        self.assertEqual(matcher_tokens(analysis)[0].feats, "Mood=Imp|VerbForm=Fin")

    def test_lemma_override_does_not_mutate_source_tokens(self):
        token = AnalyzedToken(text="Покажи", lemma="покажи", upos="VERB", head=0, deprel="root")
        corrected = apply_lemma_overrides((token,), {"покажи": "показать"})
        self.assertEqual(corrected[0].lemma, "показать")
        self.assertEqual(token.lemma, "покажи")

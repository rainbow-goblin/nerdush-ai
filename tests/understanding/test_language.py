from types import SimpleNamespace
from unittest import TestCase

from nerdush.nlp.language import LanguageDetector
from tests.understanding.fixtures import settings


class LanguageDetectionTests(TestCase):
    def test_real_v1_detector_recognizes_the_three_latin_script_languages(self):
        detector = LanguageDetector(settings())
        samples = {
            "en": "Show the current server health status and memory usage",
            "es": "Muestra el estado actual del servidor y el uso de memoria",
            "pt": "Mostra o estado atual do servidor e a utilização da memória",
        }
        for language, text in samples.items():
            with self.subTest(language=language):
                detected, confidence = detector.detect(text)
                self.assertEqual(detected, language)
                self.assertGreaterEqual(confidence, 0.8)

    def test_script_gates_restore_v1_short_text_detection(self):
        detector = LanguageDetector(settings(), detector=lambda text: ())
        self.assertEqual(detector.detect("память node1"), ("ru", 1.0))
        self.assertEqual(detector.detect("זיכרון node1"), ("he", 1.0))

    def test_seeded_detector_accepts_supported_confident_language(self):
        calls = []

        def detect(text):
            calls.append(text)
            return (SimpleNamespace(lang="es", prob=0.91234567),)

        detector = LanguageDetector(settings(), detector=detect)
        self.assertEqual(detector.detect("estado del servidor"), ("es", 0.912346))
        self.assertEqual(calls, ["estado del servidor"])

    def test_low_confidence_unsupported_failure_and_empty_use_v1_fallbacks(self):
        candidates = iter((
            (SimpleNamespace(lang="pt", prob=0.3),),
            (SimpleNamespace(lang="de", prob=0.99),),
        ))
        detector = LanguageDetector(settings(), detector=lambda text: next(candidates))
        self.assertEqual(detector.detect("ambiguous text"), ("en", None))
        self.assertEqual(detector.detect("deutscher text"), ("en", None))

        failing = LanguageDetector(settings(), detector=lambda text: 1 / 0)
        self.assertEqual(failing.detect("plain text"), ("en", None))
        self.assertEqual(failing.detect(""), ("xx", None))

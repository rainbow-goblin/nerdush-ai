import logging
import sys
from unittest import TestCase

from nerdush.observability import logging as runtime_logging
from nerdush.observability.logging import (COMPONENT_LOGGERS, configure_logging,
                                            diagnostics)


class LoggingConfigurationTests(TestCase):
    def test_component_levels_and_debug_switches_are_applied(self):
        root = logging.getLogger()
        old_handlers, old_root_level = tuple(root.handlers), root.level
        names = {name for values in COMPONENT_LOGGERS.values() for name in values}
        old_levels = {name: logging.getLogger(name).level for name in names}
        old_policy = diagnostics()

        def restore():
            root.handlers[:] = old_handlers
            root.setLevel(old_root_level)
            for name, level in old_levels.items():
                logging.getLogger(name).setLevel(level)
            runtime_logging._POLICY = old_policy

        self.addCleanup(restore)
        value = {
            "level": "WARNING",
            "format": "json",
            "components": {
                "telegram": "INFO", "lifecycle": "DEBUG", "memory": "OFF",
                "nlp": "DEBUG", "understanding": "INFO", "planning": "WARNING",
                "execution": "ERROR", "llm": "DEBUG", "cache": "INFO",
                "validation": "CRITICAL", "delivery": "WARNING",
            },
            "diagnostics": {
                "stage_events": True, "timings": True, "request_ids": False,
                "model_usage": True, "cache_usage": True,
                "exception_tracebacks": True, "user_text": False,
                "model_payloads": False,
            },
        }
        configure_logging(value)
        self.assertEqual(logging.getLogger().level, logging.WARNING)
        self.assertEqual(logging.getLogger("nerdush.nlp").level, logging.DEBUG)
        self.assertGreater(logging.getLogger("nerdush.memory").level,
                           logging.CRITICAL)
        self.assertTrue(diagnostics().exception_tracebacks)
        self.assertFalse(diagnostics().request_ids)
        self.assertFalse(diagnostics().user_text)
        self.assertFalse(diagnostics().model_payloads)

        try:
            raise ValueError("secret model response")
        except ValueError:
            record = logging.LogRecord("nerdush.models", logging.ERROR,
                __file__, 1, "MODEL_FAILED error_type=ValueError", (),
                sys.exc_info())
        rendered = logging.getLogger().handlers[0].formatter.format(record)
        self.assertIn("ValueError", rendered)
        self.assertIn("test_logging.py", rendered)
        self.assertNotIn("secret model response", rendered)

import logging
import sys
from unittest import TestCase

from nerdush.observability import logging as runtime_logging
from nerdush.observability.logging import (
    COMPONENT_LOGGERS,
    configure_logging,
    diagnostics,
    safe_diagnostic_payload,
)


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
                "execution": "ERROR", "tools": "DEBUG", "llm": "DEBUG", "cache": "INFO",
                "validation": "CRITICAL", "delivery": "WARNING",
            },
            "diagnostics": {
                "stage_events": True, "timings": True, "request_ids": False,
                "model_usage": True, "cache_usage": True,
                "tool_calls": True, "tool_arguments": False, "tool_results": False,
                "exception_tracebacks": True, "user_text": False,
                "model_payloads": False, "understanding_details": True,
                "payload_limit_chars": 2048,
            },
        }
        configure_logging(value)
        self.assertEqual(logging.getLogger().level, logging.WARNING)
        self.assertEqual(logging.getLogger("nerdush.nlp").level, logging.DEBUG)
        self.assertGreater(logging.getLogger("nerdush.memory").level,
                           logging.CRITICAL)
        self.assertEqual(logging.getLogger("nerdush.tools").level, logging.DEBUG)
        self.assertTrue(diagnostics().exception_tracebacks)
        self.assertFalse(diagnostics().request_ids)
        self.assertFalse(diagnostics().user_text)
        self.assertFalse(diagnostics().model_payloads)
        self.assertTrue(diagnostics().understanding_details)
        self.assertEqual(diagnostics().payload_limit_chars, 2048)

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

    def test_tool_payload_diagnostics_are_redacted_and_bounded(self):
        rendered = safe_diagnostic_payload({
            "host": "node1",
            "credentials": {"password": "do-not-log", "token": "also-secret"},
            "nested": [{"snmp_community": "public"}],
        })
        self.assertIn('"host":"node1"', rendered)
        self.assertNotIn("do-not-log", rendered)
        self.assertNotIn("also-secret", rendered)
        self.assertNotIn("public", rendered)
        self.assertEqual(rendered.count("[REDACTED]"), 2)

        bounded = safe_diagnostic_payload({"value": "x" * 4096}, limit=2048)
        self.assertTrue(bounded.endswith("...[TRUNCATED]"))
        self.assertLess(len(bounded), 2200)

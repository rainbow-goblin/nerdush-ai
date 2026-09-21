from unittest import TestCase

from nerdush.observability.progress import emit_progress, progress_scope


class ProgressTests(TestCase):
    def test_scope_delivers_bounded_progress_and_resets(self):
        events = []
        with progress_scope(events.append):
            emit_progress("request", "understand_turn", "started")
        emit_progress("outside", "persist_turn", "completed")
        self.assertEqual(len(events), 1)
        self.assertEqual(
            (events[0].request_key, events[0].phase, events[0].status),
            ("request", "understand_turn", "started"),
        )

    def test_callback_failure_is_advisory(self):
        def fail(_event):
            raise RuntimeError("indicator failed")

        with progress_scope(fail):
            emit_progress("request", "intake", "started")


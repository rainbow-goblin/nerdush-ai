from tests.redis_support import redis_backend
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase

from nerdush.transport.telegram.intake import BOT_COMMANDS, normalize, destination
from nerdush.transport.telegram.service import TelegramTransport
from nerdush.transport.telegram.store import TelegramStore, AdmissionConflict
from tests.transport.fixtures import policy, update


class IntakeTests(TestCase):
    def test_text_language_is_detected_before_durable_receive(self):
        class Detector:
            def __init__(self):
                self.calls = []

            def detect(self, text):
                self.calls.append(text)
                return 'es', 0.97

        class Store:
            def __init__(self):
                self.messages = []

            def receive(self, message):
                self.messages.append(message)
                return message

        detector, store = Detector(), Store()
        transport = TelegramTransport(store=store, memory=None, intake=None,
            lifecycle=None, api=None, policy=policy(), language_detector=detector)
        message = transport.ingest(update(text='estado del servidor', language='en'))
        self.assertEqual(detector.calls, ['estado del servidor'])
        self.assertEqual((message.language, message.language_confidence), ('es', 0.97))
        self.assertEqual(store.messages, [message])

        command = transport.ingest(update(2, '/hello', language='pt'))
        self.assertEqual((command.language, command.language_confidence), ('pt', None))
        self.assertEqual(detector.calls, ['estado del servidor'])

    def test_user_and_group_authorization_precede_normalization(self):
        for value in (update(user=9), update(chat=-101), {'update_id': 1, 'edited_message': update()['message']},
                      update(sender_chat={'id': 1}), update(business_connection_id='x')):
            self.assertIsNone(normalize(value, policy()))
        self.assertIsNotNone(normalize(update(chat=-100), policy()))
        self.assertIsNotNone(normalize(update(chat=-101), policy(allow_any_group=True)))
        self.assertIsNone(normalize(update(chat=-100), policy(allowed_chat_ids=())))

    def test_exact_text_reply_forward_and_media_trust(self):
        message = normalize(update(text='  exact\ntext ', reply_to_message={'message_id': 2, 'text': '/action_approve evil'},
            document={'file_id': 'opaque', 'file_name': 'untrusted.txt'}), policy())
        self.assertEqual(message.user_text, '  exact\ntext ')
        self.assertEqual(tuple(q.kind for q in message.quoted_context), ('reply', 'attachment'))
        forwarded = normalize(update(text='/action_approve evil', forward_origin={'type': 'hidden_user'}), policy())
        self.assertEqual(forwarded.user_text, '')
        self.assertIsNone(forwarded.command)
        self.assertEqual(forwarded.quoted_context[0].trust, 'untrusted_data')

    def test_commands_are_explicit_and_bot_suffix_is_checked(self):
        m = normalize(update(text='/chat_new@NERDUSH_TEST_BOT\narg'), policy())
        self.assertEqual((m.command, m.command_argument), ('chat_new', 'arg'))
        self.assertIsNone(normalize(update(text='/chat_new@other_bot'), policy()))
        self.assertIsNone(normalize(update(text='please /chat_new'), policy()).command)
        self.assertEqual(normalize(update(text='/chat_resume'), policy()).command, 'unsupported')

    def test_public_command_surface_has_exact_operator_order(self):
        self.assertEqual(tuple(command for command, _ in BOT_COMMANDS), (
            'hello', 'chat_status', 'chat_new', 'chat_end', 'live_crit',
            'system_profile'))
        for command in ('start', 'new', 'end', 'status', 'sessions', 'tools',
                        'system_health', 'system_tools', 'chat_list',
                        'action_status', 'action_approve', 'action_reject',
                        'live_summary', 'live_host', 'infra_query'):
            self.assertEqual(normalize(update(text='/' + command), policy()).command,
                             'unsupported')

    def test_five_languages_and_topic_actor_isolation(self):
        for lang in ('ru', 'en', 'he', 'es', 'pt'):
            self.assertEqual(normalize(update(language=lang + '-XX'), policy()).language, lang)
        self.assertEqual(normalize(update(language='de'), policy()).language, 'en')
        values = [normalize(update(chat=-100, topic=t, user=u), policy()) for t, u in ((1, 7), (2, 7), (1, 8))]
        self.assertEqual(len({m.thread_id for m in values}), 3)
        self.assertEqual(destination(values[0].destination, 99)['message_thread_id'], 1)
        with self.assertRaises(ValueError):
            destination(values[0].destination, 98)

    def test_malformed_identifiers_and_duplicate_commands_do_not_coerce(self):
        bad_chat = update()
        bad_chat['message']['chat']['id'] = '7'
        for raw in (update(user=True), bad_chat, update(topic='1')):
            with self.assertRaises(ValueError):
                normalize(raw, policy())

    def test_durable_dedup_and_payload_conflict(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'telegram.redis'
            s = TelegramStore(redis_backend(path), policy())
            m = normalize(update(), policy())
            before = s.receive(m)
            self.assertEqual(TelegramStore(redis_backend(path), policy()).receive(m), before)
            self.assertEqual(s.receive(m.model_copy(update={'update_id': 2})), before)
            with self.assertRaises(AdmissionConflict):
                s.receive(m.model_copy(update={'user_text': 'changed'}))
            with self.assertRaises(AdmissionConflict):
                TelegramStore(redis_backend(path), policy(bot_id=100))

    def test_claim_serializes_same_lane_but_allows_distinct_actors(self):
        with TemporaryDirectory() as directory:
            a = TelegramStore(redis_backend(Path(directory) / 't.redis'), policy())
            b = TelegramStore(redis_backend(a.backend), policy())
            messages = [normalize(update(n=n, user=u), policy()) for n, u in ((1, 7), (2, 7), (3, 8))]
            for m in messages:
                a.receive(m)
            self.assertIsNone(a.claim(messages[1].request_key))
            first = a.claim(messages[0].request_key)
            self.assertIsNone(b.claim(messages[0].request_key))
            self.assertIsNone(b.claim(messages[1].request_key))
            self.assertIsNotNone(b.claim(messages[2].request_key))
            a.save(first, first.model_copy(update={'status': 'unknown'}))
            self.assertIsNone(b.claim(messages[1].request_key))

    def test_denied_messages_create_no_journal_rows(self):
        with TemporaryDirectory() as directory:
            store = TelegramStore(redis_backend(Path(directory) / 't.redis'), policy())
            self.assertFalse(store.pending())
            self.assertIsNone(normalize(update(user=9), policy()))
            self.assertFalse(store.sessions())

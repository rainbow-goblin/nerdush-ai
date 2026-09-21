import json
from unittest import IsolatedAsyncioTestCase, TestCase

from nerdush.transport.telegram.intake import BOT_COMMANDS, normalize
from nerdush.transport.telegram.wire import (
    BotAPI,
    SendRejected,
    SendUnknown,
    WirePart,
    multipart,
    split_text,
)

from tests.transport.fixtures import policy, update


class WireTests(IsolatedAsyncioTestCase):
    async def test_commissioning_validates_identity_without_consuming_updates(self):
        calls = []
        def exchange(method, *_):
            calls.append(method)
            result = {'id': 99, 'is_bot': True, 'username': 'NERDUSH_TEST_BOT'} if method == 'getMe' else {'url': ''}
            return 200, json.dumps({'ok': True, 'result': result}).encode()
        api = BotAPI(token='99:fixture', policy=policy(), exchange=exchange)
        await api.verify_identity()
        self.assertEqual(calls, ['getMe', 'getWebhookInfo'])

    async def test_wrong_identity_and_active_webhook_are_not_silently_changed(self):
        for identity in ({'id': 98, 'is_bot': True, 'username': 'nerdush_test_bot'},
                         {'id': 99, 'is_bot': False, 'username': 'nerdush_test_bot'},
                         {'id': 99, 'is_bot': True, 'username': 'wrong_bot'}):
            api = BotAPI(token='99:fixture', policy=policy(), exchange=lambda *_: (200, json.dumps({'ok': True, 'result': identity}).encode()))
            with self.assertRaisesRegex(ValueError, 'identity_mismatch'):
                await api.verify_identity()
        calls = []
        def exchange(method, *_):
            calls.append(method)
            result = {'id': 99, 'is_bot': True, 'username': 'nerdush_test_bot'} if method == 'getMe' else {'url': 'https://private-webhook/secret'}
            return 200, json.dumps({'ok': True, 'result': result}).encode()
        api = BotAPI(token='99:fixture', policy=policy(), exchange=exchange)
        with self.assertRaisesRegex(ValueError, 'no_webhook') as caught:
            await api.verify_identity()
        self.assertEqual(calls, ['getMe', 'getWebhookInfo'])
        self.assertNotIn('secret', str(caught.exception))

    async def test_command_menu_is_exact_ordered_and_idempotent(self):
        calls = []
        def exchange(method, body, content_type):
            payload = json.loads(body)
            calls.append((method, payload))
            result = [] if method == 'getMyCommands' else True
            return 200, json.dumps({'ok': True, 'result': result}).encode()
        api = BotAPI(token='99:fixture', policy=policy(), exchange=exchange)
        self.assertTrue(await api.ensure_commands())
        desired = [{'command': command, 'description': description}
                   for command, description in BOT_COMMANDS]
        self.assertEqual(calls, [('getMyCommands', {}),
                                 ('setMyCommands', {'commands': desired})])

        calls.clear()
        api._exchange = lambda method, body, content_type: (
            calls.append(method) or (200, json.dumps({
                'ok': True, 'result': desired}).encode()))
        self.assertFalse(await api.ensure_commands())
        self.assertEqual(calls, ['getMyCommands'])

    async def test_exact_json_send_and_topic_ack(self):
        calls = []
        def exchange(method, body, content_type):
            calls.append((method, json.loads(body), content_type))
            return 200, b'{"ok":true,"result":{"message_id":55,"message_thread_id":3,"chat":{"id":-100}}}'
        api = BotAPI(token='99:fixture', policy=policy(), exchange=exchange)
        ack = await api.send('telegram:99:-100:3:1', WirePart(text='<literal> _text_'))
        self.assertEqual(ack, 'telegram:99:-100:55')
        self.assertEqual(calls[0][1]['text'], '<literal> _text_')
        self.assertNotIn('parse_mode', calls[0][1])
        self.assertEqual(calls[0][1]['reply_parameters']['message_id'], 1)
        self.assertTrue(calls[0][1]['link_preview_options']['is_disabled'])

    async def test_errors_are_classified_and_do_not_expose_sensitive_body(self):
        for status, data, expected in ((429, {'ok': False, 'error_code': 429, 'parameters': {'retry_after': 7}}, SendRejected),
                (400, {'ok': False, 'error_code': 400}, SendRejected), (503, {'ok': False, 'error_code': 503}, SendUnknown),
                (200, {'ok': True, 'result': {'message_id': 1, 'chat': {'id': 99}}}, SendUnknown)):
            api = BotAPI(token='99:fixture', policy=policy(), exchange=lambda *_: (status, json.dumps(data).encode()))
            with self.subTest(status=status), self.assertRaises(expected) as caught:
                await api.send('telegram:99:7:0:1', WirePart(text='secret content'))
            self.assertNotIn('secret', str(caught.exception))
            if status == 429:
                self.assertEqual(caught.exception.retry_after, 7)

    async def test_timeout_bad_json_and_duplicate_keys_stay_unknown_without_retry(self):
        for body in (b'garbage', b'{"ok":true,"ok":false,"result":1}'):
            calls = []
            api = BotAPI(token='99:fixture', policy=policy(), exchange=lambda *args: (calls.append(args) or (200, body)))
            with self.assertRaises(SendUnknown):
                await api.send('telegram:99:7:0:1', WirePart(text='text'))
            self.assertEqual(len(calls), 1)
        def fail(*_):
            raise TimeoutError('https://secret:token/path')
        api = BotAPI(token='99:fixture', policy=policy(), exchange=fail)
        with self.assertRaises(SendUnknown) as caught:
            await api.send('telegram:99:7:0:1', WirePart(text='text'))
        self.assertEqual(str(caught.exception), 'telegram_result_unknown')

    async def test_long_poll_requests_only_original_messages(self):
        seen = []
        api = BotAPI(token='99:fixture', policy=policy(), exchange=lambda m,b,c: (seen.append(json.loads(b)) or (200,b'{"ok":true,"result":[]}')))
        self.assertEqual(await api.updates(123), [])
        self.assertEqual(seen, [{'offset': 123, 'timeout': 20, 'allowed_updates': ['message']}])

    async def test_multipart_attachment_retains_full_bytes(self):
        seen = []
        api = BotAPI(token='99:fixture', policy=policy(), exchange=lambda m,b,c: (seen.append((m,b,c)) or
            (200, b'{"ok":true,"result":{"message_id":8,"chat":{"id":7}}}')))
        part = WirePart(filename='attachment-1.json', data='{"data":"שלום"}'.encode())
        await api.send('telegram:99:7:0:1', part)
        self.assertEqual(seen[0][0], 'sendDocument')
        self.assertIn(part.data, seen[0][1])
        self.assertIn('multipart/form-data', seen[0][2])

    async def test_private_progress_reuses_one_message_draft(self):
        calls = []

        def exchange(method, body, _content_type):
            calls.append((method, json.loads(body)))
            return 200, b'{"ok":true,"result":true}'

        api = BotAPI(token='99:fixture', policy=policy(), exchange=exchange)
        message = normalize(update(), policy())
        handle = await api.begin_progress(message, '⏳ Processing request')
        self.assertTrue(await api.update_progress(message, handle, '🧭 Understanding request'))
        await api.end_progress(message, handle)
        self.assertEqual([method for method, _ in calls], ['sendMessageDraft', 'sendMessageDraft'])
        self.assertEqual(calls[0][1]['draft_id'], calls[1][1]['draft_id'])
        self.assertNotEqual(calls[0][1]['text'], calls[1][1]['text'])

    async def test_group_progress_is_user_scoped_updated_and_removed(self):
        calls = []

        def exchange(method, body, _content_type):
            calls.append((method, json.loads(body)))
            result = {'ephemeral_message_id': 55} if method == 'sendMessage' else True
            return 200, json.dumps({'ok': True, 'result': result}).encode()

        api = BotAPI(token='99:fixture', policy=policy(), exchange=exchange)
        message = normalize(update(chat=-100, topic=3), policy())
        handle = await api.begin_progress(message, '⏳ Processing request')
        self.assertTrue(await api.update_progress(message, handle, '🔎 Collecting data'))
        await api.end_progress(message, handle)
        self.assertEqual(
            [method for method, _ in calls],
            ['sendMessage', 'editEphemeralMessageText', 'deleteEphemeralMessage'],
        )
        self.assertEqual(
            calls[0][1]['ephemeral_message_parameters'],
            {'receiver_user_id': 7},
        )
        self.assertEqual(calls[0][1]['message_thread_id'], 3)
        self.assertEqual(calls[1][1]['ephemeral_message_id'], 55)
        self.assertEqual(calls[2][1]['ephemeral_message_id'], 55)


class TextTests(TestCase):
    def test_split_preserves_all_text_unicode_and_whitespace(self):
        text = ('Привет שלום olá 😀\n' * 1100) + '  trailing\n'
        parts = split_text(text)
        self.assertEqual(''.join(parts), text)
        self.assertGreater(len(parts), 4)
        self.assertTrue(all(len(p.encode('utf-16-le')) // 2 <= 4096 for p in parts))
        self.assertEqual(split_text('a'*4096), ('a'*4096,))
        self.assertEqual(split_text('a'*4095+'😀'), ('a'*4095, '😀'))

    def test_no_token_identity_redirect_or_path_injection(self):
        for token in ('98:fixture', '99:abc/path', '99:abc\nheader'):
            with self.assertRaises(ValueError):
                BotAPI(token=token, policy=policy())
        with self.assertRaises(ValueError):
            multipart({}, WirePart(filename='bad\r\nname.json', data=b'{}'))

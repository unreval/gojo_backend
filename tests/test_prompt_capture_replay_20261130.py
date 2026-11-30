"""Optional prompt capture and offline replay checks. No network."""
import copy
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, 'gojo_backend')
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import ai_client
import prompt_replay
import route_chat


def _response(text, model='claude-test-response'):
    return types.SimpleNamespace(
        content=[types.SimpleNamespace(type='text', text=text)],
        model=model,
        stop_reason='end_turn',
        usage=types.SimpleNamespace(input_tokens=11, output_tokens=7),
    )


class _RecordingClient:
    def __init__(self, bucket):
        self.calls = bucket
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs))
        return _response('{"messages":[{"jp":"はい","zh":"嗯"}]}')


class PromptCaptureTests(unittest.TestCase):
    def setUp(self):
        self._saved_env = {
            key: os.environ.get(key)
            for key in ('PROMPT_CAPTURE_DIR', 'PROMPT_CAPTURE_KEEP')
        }
        os.environ.pop('PROMPT_CAPTURE_DIR', None)
        os.environ.pop('PROMPT_CAPTURE_KEEP', None)
        self.tmp = tempfile.TemporaryDirectory()
        self._fold = ai_client.FOLD_SYSTEM_INTO_MESSAGES
        self.model = 'claude-prompt-capture'
        route_chat._schema_unavailable_models.discard(self.model)

    def tearDown(self):
        ai_client.FOLD_SYSTEM_INTO_MESSAGES = self._fold
        route_chat._schema_unavailable_models.discard(self.model)
        self.tmp.cleanup()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _create(self, system, messages, text):
        with patch.object(route_chat, 'GENERATION_JSON_SCHEMA', False), \
                patch.object(route_chat, 'get_anthropic') as factory:
            provider = factory.return_value.messages.create
            provider.return_value = _response(text)
            raw, response = route_chat._create_json(
                self.model, 120, system, messages)
        return raw, response, provider

    def test_unset_writes_nothing_and_return_is_unchanged(self):
        system = [{'type': 'text', 'text': '人设'}]
        messages = [{'role': 'user', 'content': '你好'}]
        with patch('route_chat.os.makedirs') as makedirs, \
                patch('route_chat.os.replace') as replace:
            raw, response, _provider = self._create(
                system, messages, '回复原文')
        self.assertEqual(raw, '回复原文')
        self.assertEqual(response.stop_reason, 'end_turn')
        makedirs.assert_not_called()
        replace.assert_not_called()
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

    def test_capture_stores_prefold_system_and_fold_flag(self):
        os.environ['PROMPT_CAPTURE_DIR'] = self.tmp.name
        system = [{'type': 'text', 'text': '人设正文', 'cache_control': {'type': 'ephemeral'}}]
        messages = [{'role': 'user', 'content': '用户原话'}]
        expected_system = copy.deepcopy(system)
        expected_messages = copy.deepcopy(messages)
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                ai_client.FOLD_SYSTEM_INTO_MESSAGES = enabled
                before = {path.name for path in Path(self.tmp.name).glob('*.json')}
                raw, _response_obj, provider = self._create(
                    system, messages, '模型回复')
                self.assertEqual(raw, '模型回复')
                sent = provider.call_args.kwargs
                if enabled:
                    self.assertIsNone(sent['system'])
                    self.assertEqual(sent['messages'][1]['content'], '了解。')
                else:
                    self.assertEqual(sent['system'], system)
                    self.assertEqual(sent['messages'], messages)
                created = [
                    path for path in Path(self.tmp.name).glob('*.json')
                    if path.name not in before
                ]
                self.assertEqual(len(created), 1)
                document = json.loads(created[0].read_text(encoding='utf-8'))
                self.assertEqual(document['system_blocks'], expected_system)
                self.assertEqual(document['messages'], expected_messages)
                self.assertIs(document['fold_system_into_messages'], enabled)
                self.assertEqual(document['model'], self.model)
                self.assertEqual(document['max_tokens'], 120)
                self.assertEqual(document['raw'], '模型回复')
                self.assertIn('T', document['captured_at'])

    def test_write_failure_still_returns_generation(self):
        blocker = os.path.join(self.tmp.name, 'not-a-directory')
        with open(blocker, 'w', encoding='utf-8') as handle:
            handle.write('x')
        os.environ['PROMPT_CAPTURE_DIR'] = blocker
        ai_client.FOLD_SYSTEM_INTO_MESSAGES = True
        system = [{'type': 'text', 'text': 'SECRET-PERSONA'}]
        messages = [{'role': 'user', 'content': 'SECRET-USER'}]
        with patch('builtins.print') as logged:
            raw, _response_obj, _provider = self._create(
                system, messages, '正常回复')
        self.assertEqual(raw, '正常回复')
        texts = [
            call.args[0] for call in logged.call_args_list
            if call.args and isinstance(call.args[0], str)
        ]
        self.assertTrue(any(
            text.startswith('[prompt_capture] failed') for text in texts))
        self.assertFalse(any('SECRET' in text for text in texts))

    def test_keep_deletes_oldest(self):
        os.environ['PROMPT_CAPTURE_DIR'] = self.tmp.name
        os.environ['PROMPT_CAPTURE_KEEP'] = '2'
        ai_client.FOLD_SYSTEM_INTO_MESSAGES = False
        system = [{'type': 'text', 'text': '人设'}]
        messages = [{'role': 'user', 'content': '你好'}]
        for index in range(3):
            self._create(system, messages, f'reply-{index}-unique')
            time.sleep(0.05)
        files = list(Path(self.tmp.name).glob('*.json'))
        self.assertEqual(len(files), 2)
        raws = {json.loads(path.read_text(encoding='utf-8'))['raw'] for path in files}
        self.assertNotIn('reply-0-unique', raws)
        self.assertEqual(raws, {'reply-1-unique', 'reply-2-unique'})


class RoughCheckTests(unittest.TestCase):
    def test_valid_fenced_json(self):
        text = '```json\n{"messages":[{"jp":"そうだね","zh":"是啊"}]}\n```'
        result = prompt_replay.rough_check(text)
        self.assertEqual(result, {
            'json_ok': True,
            'has_messages': True,
            'fields_ok': True,
            'jp_has_kana': True,
        })

    def test_bad_json(self):
        result = prompt_replay.rough_check('{"messages":')
        self.assertFalse(result['json_ok'])
        self.assertFalse(result['has_messages'])

    def test_missing_messages(self):
        result = prompt_replay.rough_check('{"emotion":"平静"}')
        self.assertTrue(result['json_ok'])
        self.assertFalse(result['has_messages'])
        self.assertFalse(result['fields_ok'])

    def test_jp_without_kana(self):
        text = json.dumps(
            {'messages': [{'jp': 'hello', 'zh': '你好'}]},
            ensure_ascii=False,
        )
        result = prompt_replay.rough_check(text)
        self.assertTrue(result['json_ok'])
        self.assertTrue(result['has_messages'])
        self.assertTrue(result['fields_ok'])
        self.assertFalse(result['jp_has_kana'])


class ReplayRequestTests(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get('PROMPT_CAPTURE_DIR')
        self.tmp = tempfile.TemporaryDirectory()
        os.environ['PROMPT_CAPTURE_DIR'] = self.tmp.name
        self._fold = ai_client.FOLD_SYSTEM_INTO_MESSAGES

    def tearDown(self):
        ai_client.FOLD_SYSTEM_INTO_MESSAGES = self._fold
        self.tmp.cleanup()
        if self._saved is None:
            os.environ.pop('PROMPT_CAPTURE_DIR', None)
        else:
            os.environ['PROMPT_CAPTURE_DIR'] = self._saved

    def test_openrouter_body_differs_only_by_model_and_provider_lock(self):
        capture = {
            'captured_at': '2026-11-30T00:00:00+00:00',
            'model': 'claude-replay',
            'max_tokens': 180,
            'system_blocks': [{'type': 'text', 'text': '人设'}],
            'messages': [{'role': 'user', 'content': '今天怎么样'}],
            'fold_system_into_messages': True,
            'output_config': {'format': {
                'type': 'json_schema',
                'schema': {'type': 'object'},
            }},
            'raw': '原来的回复',
        }
        path = Path(self.tmp.name) / 'case.json'
        path.write_text(json.dumps(capture, ensure_ascii=False), encoding='utf-8')
        recorded = {name: [] for name in ('A', 'B', 'C')}
        clients = {name: _RecordingClient(recorded[name]) for name in recorded}
        openrouter_model = 'anthropic/claude-opus-4.6'
        prompt_replay.replay_case(
            str(path), runs=1, relay_model=None,
            openrouter_model=openrouter_model,
            assume_yes=True, clients=clients)
        self.assertEqual(len(recorded['A']), 1)
        self.assertEqual(len(recorded['B']), 1)
        self.assertEqual(len(recorded['C']), 1)
        folded_a = recorded['A'][0]
        folded_b = recorded['B'][0]
        self.assertNotIn('extra_body', folded_a)
        self.assertEqual(folded_b['extra_body'], {
            'provider': {'only': ['anthropic'], 'allow_fallbacks': False},
        })
        self.assertEqual(folded_a['model'], capture['model'])
        self.assertEqual(folded_b['model'], openrouter_model)
        self.assertNotEqual(folded_a['model'], folded_b['model'])
        without_transport = dict(folded_a)
        without_transport.pop('model')
        other = dict(folded_b)
        other.pop('model')
        other.pop('extra_body')
        self.assertEqual(without_transport, other)
        self.assertIsNone(folded_a['system'])
        self.assertEqual(folded_a['messages'][1]['content'], '了解。')
        self.assertNotIn('temperature', folded_a)
        self.assertEqual(folded_a['output_config'], capture['output_config'])
        unfolded = recorded['C'][0]
        self.assertTrue(unfolded['system'])
        self.assertEqual(unfolded['system'], capture['system_blocks'])
        self.assertEqual(unfolded['messages'], capture['messages'])
        self.assertNotIn('了解。', json.dumps(unfolded['messages'], ensure_ascii=False))
        self.assertEqual(unfolded['model'], openrouter_model)
        self.assertEqual(unfolded['extra_body'], folded_b['extra_body'])
        self.assertNotIn('temperature', unfolded)
        report = next(Path(self.tmp.name).glob('replay_*.md')).read_text(encoding='utf-8')
        self.assertIn('OpenRouter（Anthropic）', report)
        self.assertNotIn('官方', report)

    def test_missing_openrouter_model_exits(self):
        with self.assertRaises(SystemExit) as caught:
            prompt_replay.main(['--case', 'unused.json', '--yes'])
        self.assertIn('openrouter-model', str(caught.exception))


class _Rejected(Exception):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


class ProviderLockTests(unittest.TestCase):
    def test_provider_field_error_retries_once_without_lock(self):
        calls = []

        class _Client:
            def __init__(self):
                self.messages = self

            def create(self, **kwargs):
                calls.append(copy.deepcopy(kwargs))
                if 'extra_body' in kwargs:
                    raise _Rejected('unknown field provider allow_fallbacks', 400)
                return _response('{"messages":[{"jp":"はい","zh":"嗯"}]}', model='anthropic/claude-opus-4.6')

        outcome = prompt_replay._call_once(_Client(), {
            'model': 'anthropic/claude-opus-4.6',
            'max_tokens': 20,
            'system': None,
            'messages': [{'role': 'user', 'content': 'hi'}],
            'extra_body': {'provider': {'only': ['anthropic'], 'allow_fallbacks': False}},
        })
        self.assertEqual(len(calls), 2)
        self.assertIn('extra_body', calls[0])
        self.assertNotIn('extra_body', calls[1])
        self.assertTrue(outcome['provider_unlocked'])
        self.assertEqual(outcome['response_model'], 'anthropic/claude-opus-4.6')


class OpenRouterHeaderTests(unittest.TestCase):
    def setUp(self):
        self._saved_env = {
            key: os.environ.get(key)
            for key in ('ANTHROPIC_KEY', 'ANTHROPIC_BASE_URL', 'OPENROUTER_API_KEY')
        }
        self._saved_module_key = ai_client.ANTHROPIC_KEY
        self._saved_client = ai_client._anthropic_client
        self.relay_secret = 'relay-secret-do-not-send'
        self.openrouter_secret = 'openrouter-secret-bearer'
        os.environ['ANTHROPIC_KEY'] = self.relay_secret
        os.environ['ANTHROPIC_BASE_URL'] = 'https://relay.example'
        os.environ.pop('OPENROUTER_API_KEY', None)
        ai_client.ANTHROPIC_KEY = self.relay_secret
        ai_client._anthropic_client = None

    def tearDown(self):
        current = ai_client._anthropic_client
        ai_client._anthropic_client = self._saved_client
        ai_client.ANTHROPIC_KEY = self._saved_module_key
        if current is not None and current is not self._saved_client:
            current.close()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _mock(self, sdk_client, bucket, provider='Anthropic'):
        import httpx2

        def handler(request):
            bucket.append(request)
            body = json.dumps({
                'id': 'msg_test',
                'type': 'message',
                'role': 'assistant',
                'model': 'anthropic/claude-opus-4.6',
                'provider': provider,
                'content': [{'type': 'text', 'text': '{"messages":[{"jp":"はい","zh":"嗯"}]}'}],
                'stop_reason': 'end_turn',
                'usage': {'input_tokens': 3, 'output_tokens': 2},
            })
            return httpx2.Response(
                200,
                content=body.encode('utf-8'),
                headers={'content-type': 'application/json'},
            )

        sdk_client._client = httpx2.Client(transport=httpx2.MockTransport(handler))

    def test_openrouter_headers_exclude_relay_key_and_relay_excludes_openrouter_key(self):
        relay = prompt_replay._relay_client()
        openrouter = prompt_replay._openrouter_client(self.openrouter_secret)
        relay_requests = []
        openrouter_requests = []
        self._mock(relay, relay_requests)
        self._mock(openrouter, openrouter_requests)
        self.addCleanup(openrouter.close)
        payload = {
            'model': 'anthropic/claude-opus-4.6',
            'max_tokens': 16,
            'messages': [{'role': 'user', 'content': 'hi'}],
        }
        prompt_replay._call_once(relay, payload)
        locked = dict(payload)
        locked['extra_body'] = {
            'provider': {'only': ['anthropic'], 'allow_fallbacks': False},
        }
        outcome = prompt_replay._call_once(openrouter, locked)
        self.assertEqual(len(relay_requests), 1)
        self.assertEqual(len(openrouter_requests), 1)
        relay_headers = {key.lower(): value for key, value in relay_requests[0].headers.items()}
        openrouter_headers = {
            key.lower(): value for key, value in openrouter_requests[0].headers.items()
        }
        relay_blob = str(relay_requests[0].url) + relay_requests[0].content.decode('utf-8')
        openrouter_blob = (
            str(openrouter_requests[0].url)
            + openrouter_requests[0].content.decode('utf-8')
            + json.dumps(openrouter_headers, ensure_ascii=False)
        )
        self.assertEqual(relay_headers.get('x-api-key'), self.relay_secret)
        self.assertNotIn(self.openrouter_secret, json.dumps(relay_headers))
        self.assertNotIn(self.openrouter_secret, relay_blob)
        self.assertNotIn('x-api-key', openrouter_headers)
        self.assertEqual(
            openrouter_headers.get('authorization'),
            f'Bearer {self.openrouter_secret}',
        )
        self.assertNotIn(self.relay_secret, openrouter_blob)
        self.assertTrue(str(openrouter_requests[0].url).startswith('https://openrouter.ai/api'))
        self.assertNotIn('relay.example', str(openrouter_requests[0].url))
        sent = json.loads(openrouter_requests[0].content.decode('utf-8'))
        self.assertEqual(sent['provider'], {'only': ['anthropic'], 'allow_fallbacks': False})
        self.assertEqual(outcome['response_provider'], 'Anthropic')
        self.assertEqual(outcome['response_model'], 'anthropic/claude-opus-4.6')


if __name__ == '__main__':
    unittest.main()

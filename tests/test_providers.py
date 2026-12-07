"""Offline provider integration tests. No real credentials or API calls."""
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import urllib.error

from claude_light import cli, sessions, tools
from claude_light.agent import run_turn
from claude_light.cache import CacheState, CodexCacheState
from claude_light.messages import repair
from claude_light.providers import anthropic, codex, codex_auth
from claude_light.providers.base import ApiError


def response(output, **extra):
    return {"output": output, "status": "completed", "usage": {
        "input_tokens": 100, "input_tokens_details": {"cached_tokens": 40},
        "output_tokens": 10}, **extra}


def text_item(text):
    return {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def call_item(name="bash", arguments=None):
    return {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": name,
            "arguments": json.dumps(arguments or {"command": "printf 'tool works'"}), "status": "completed"}


class WireResponse(io.BytesIO):
    def __init__(self, data, sse=True):
        if sse:
            data = 'data: ' + json.dumps({"type": "response.completed", "response": data}) + '\n\n'
        else:
            data = json.dumps(data)
        super().__init__(data.encode())
        self.headers = {"Content-Type": "text/event-stream" if sse else "application/json"}


class AgentIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.session_dir = patch.object(sessions, "SESSION_DIR", self.root / '.claude-light')
        self.session_dir.start()
        self.addCleanup(self.session_dir.stop)
        self.stdout = contextlib.redirect_stdout(io.StringIO())
        self.stdout.__enter__()
        self.addCleanup(self.stdout.__exit__, None, None, None)

    def test_codex_tool_loop_resume_and_branch(self):
        reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"}
        requests = []
        outputs = iter([response([reasoning, call_item()]), response([text_item('done')])])
        def transport(request, **kwargs):
            requests.append(json.loads(request.data))
            self.assertEqual(request.full_url, codex.CHATGPT_URL)
            self.assertEqual(request.get_header('Chatgpt-account-id'), 'account')
            return WireResponse(next(outputs))
        session = sessions.Session.new()
        session.provider, session.model = 'codex', codex.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": "run a command"})
        with patch.object(codex, 'credentials', return_value=('token', 'account', True)), patch.object(codex.urllib.request, 'urlopen', side_effect=transport):
            cache = CodexCacheState()
            run_turn([{"type": "text", "text": "system"}], session, cache, codex)
        self.assertEqual(len(requests), 2)
        replay = requests[1]['input']
        self.assertEqual(replay[1], reasoning)
        self.assertEqual(replay[2]['call_id'], 'call_1')
        self.assertEqual(replay[3], {"type": "function_call_output", "call_id": "call_1", "output": "tool works"})
        self.assertIsNone(cache.keepalive_in())
        self.assertEqual(cache.context, 110)
        loaded = sessions.Session.load(str(session.path))
        self.assertEqual(loaded.provider, 'codex')
        self.assertEqual(codex.response_input(loaded.messages), replay + [text_item('done')])
        original_nodes = len(loaded.nodes)
        loaded.move(None)
        loaded.messages.append({"role": "user", "content": "branch"})
        loaded.save()
        self.assertEqual(len(loaded.nodes), original_nodes + 1)
        self.assertEqual(len(sessions.turn_tree(loaded)[1]), 3)

    def test_anthropic_still_runs_tools_and_preserves_cache(self):
        outputs = [
            {"content": [{"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "printf 'claude works'"}}], "stop_reason": "tool_use"},
            {"content": [{"type": "text", "text": "done"}], "stop_reason": "end_turn"},
        ]
        requests = []
        def transport(request, **kwargs):
            body = json.loads(request.data)
            requests.append(body)
            self.assertEqual(request.full_url, anthropic.API_URL)
            result = outputs.pop(0)
            result['usage'] = {"input_tokens": 30, "cache_read_input_tokens": 100, "output_tokens": 10}
            return WireResponse(result, sse=False)
        session = sessions.Session.new()
        session.model = anthropic.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": "run"})
        with patch.object(anthropic, 'load_token', return_value='fake'), patch.object(anthropic.urllib.request, 'urlopen', side_effect=transport):
            cache = CacheState('1h')
            run_turn([{"type": "text", "text": anthropic.IDENTITY}], session, cache, anthropic)
        self.assertEqual(requests[1]['messages'][-1]['content'][0]['content'], 'claude works')
        self.assertTrue(cache.cached)
        self.assertNotIn('cache_control', session.messages[0])

    def test_cli_selects_provider_and_resumes_it(self):
        args = ['claude-light', '--provider', 'codex', '--model', 'custom', 'hello']
        with patch('sys.argv', args), patch.object(codex, 'authenticate'), patch.object(codex, 'post', return_value=response([text_item('hello')])):
            cli.main()
        saved = sessions.Session.load()
        self.assertEqual((saved.provider, saved.model), ('codex', 'custom'))
        with patch('sys.argv', ['claude-light', '-c', 'again']), patch.object(codex, 'authenticate'), patch.object(codex, 'post', return_value=response([text_item('again')])):
            cli.main()
        saved = sessions.Session.load()
        self.assertEqual(len(saved.messages), 4)
        with patch('sys.argv', ['claude-light', '-c', '--provider', 'claude']), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            cli.main()
        self.assertEqual(error.exception.code, 2)

    def test_legacy_session_and_interrupted_codex_call(self):
        path = self.root / 'old.json'
        path.write_text(json.dumps({"model": "old", "messages": [{"role": "user", "content": "hello"}]}))
        self.assertEqual(sessions.Session.load(str(path)).provider, 'claude')
        path.write_text(json.dumps({"version": 2, "model": "old", "nodes": [{"parent": None, "message": {"role": "user", "content": "hello"}}], "head": 0}))
        self.assertEqual(sessions.Session.load(str(path)).provider, 'claude')
        messages = [{"role": "assistant", "content": codex.normalize(response([call_item()]))['content']}]
        repair(messages)
        replay = codex.response_input(messages)
        self.assertEqual(replay[1]['call_id'], 'call_1')
        self.assertIn('interrupted', replay[1]['output'])

    def test_image_result_encoding_and_failed_read(self):
        path = self.root / 'test.png'
        path.write_bytes(b'\x89PNG\r\n\x1a\nimage')
        output, error = tools.view_image(str(path))
        self.assertFalse(error)
        items = codex.response_input([{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "image_1", "content": output}]}])
        image = items[0]['output'][1]
        self.assertEqual(image['type'], 'input_image')
        self.assertTrue(image['image_url'].startswith('data:image/png;base64,'))
        self.assertTrue(tools.view_image(str(self.root / 'missing'))[1])


class TransportTests(unittest.TestCase):
    def test_sse_with_missing_or_misleading_content_type(self):
        for headers in ({}, {"Content-Type": "text/plain"},
                        {"Content-Type": "application/json"},
                        {"Content-Type": "Text/Event-Stream; charset=UTF-8"}):
            with self.subTest(headers=headers):
                stream = WireResponse(response([text_item('hello')]))
                stream.headers = headers
                self.assertEqual(codex.read_response(stream)['output'][0], text_item('hello'))

    def test_invalid_response_becomes_api_error(self):
        for payload in (b'', b'<html>Bad gateway</html>', b'{broken',
                        b'data: {broken\n\n', b'null', b'[]', b'{}'):
            with self.subTest(payload=payload), self.assertRaises(ApiError):
                stream = io.BytesIO(payload)
                stream.headers = {"Content-Type": "text/plain"}
                codex.read_response(stream)

    def test_truncated_failed_and_incomplete_streams(self):
        for kind in ('response.failed', 'response.incomplete', 'error', 'response.output_item.done'):
            stream = WireResponse({})
            stream = io.BytesIO(('data: ' + json.dumps({"type": kind}) + '\n\n').encode())
            stream.headers = {"Content-Type": "text/event-stream"}
            with self.subTest(kind=kind), self.assertRaises(ApiError):
                codex.read_response(stream)

    def test_sse_crlf_and_multiline(self):
        payload = json.dumps({"type": "response.completed", "response": response([text_item('日本語')])})
        split = payload.index('"response":')
        stream = io.BytesIO((': keepalive\r\nevent: response.completed\r\ndata: ' + payload[:split] + '\r\ndata: ' + payload[split:] + '\r\n\r\n').encode())
        stream.headers = {"Content-Type": "text/event-stream; charset=utf-8"}
        self.assertEqual(codex.read_response(stream)['output'][0], text_item('日本語'))

    def test_unauthorized_refreshes_once(self):
        error = urllib.error.HTTPError('url', 401, 'unauthorized', {}, io.BytesIO(b'failure'))
        with patch.object(codex, 'credentials', return_value=('fake', 'account', True)) as auth, patch.object(codex.urllib.request, 'urlopen', side_effect=[error, WireResponse(response([]))]):
            codex.post({})
        self.assertEqual([call.kwargs for call in auth.call_args_list], [{'force_refresh': False}, {'force_refresh': True}])

    def test_api_key_does_not_refresh(self):
        error = urllib.error.HTTPError('url', 401, 'unauthorized', {}, io.BytesIO(b'failure'))
        with patch.object(codex, 'credentials', return_value=('fake', None, False)) as auth, patch.object(codex.urllib.request, 'urlopen', side_effect=error), self.assertRaises(ApiError):
            codex.post({})
        self.assertEqual(auth.call_count, 1)


class AuthTests(unittest.TestCase):
    def test_environment_api_key(self):
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'test'}):
            self.assertEqual(codex_auth.credentials(), ('test', None, False))

    def test_expired_token_refresh_is_persisted_privately(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'CODEX_HOME': tmp, 'OPENAI_API_KEY': ''}):
            path = Path(tmp) / 'auth.json'
            path.write_text(json.dumps({'tokens': {'access_token': 'expired', 'refresh_token': 'refresh', 'account_id': 'account'}, 'other': 'preserved'}))
            with patch.object(codex_auth.urllib.request, 'urlopen', return_value=WireResponse({'access_token': 'new', 'refresh_token': 'rotated'}, sse=False)):
                self.assertEqual(codex_auth.credentials(), ('new', 'account', True))
            saved = json.loads(path.read_text())
            self.assertEqual(saved['tokens']['refresh_token'], 'rotated')
            self.assertEqual(saved['other'], 'preserved')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_unexpired_token_and_missing_credentials(self):
        payload = base64.urlsafe_b64encode(json.dumps({'exp': time.time() + 3600}).encode()).decode().rstrip('=')
        token = 'header.' + payload + '.signature'
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'CODEX_HOME': tmp, 'OPENAI_API_KEY': ''}):
            path = Path(tmp) / 'auth.json'
            with self.assertRaisesRegex(ValueError, 'codex login'):
                codex_auth.credentials()
            path.write_text(json.dumps({'tokens': {'access_token': token, 'account_id': 'account'}}))
            with patch.object(codex_auth.urllib.request, 'urlopen') as request:
                self.assertEqual(codex_auth.credentials(), (token, 'account', True))
                request.assert_not_called()


if __name__ == '__main__':
    unittest.main()

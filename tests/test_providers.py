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
from claude_light.cache import AutoCacheState, CacheState
from claude_light.messages import repair
from claude_light.providers import agy, agy_auth, anthropic, codex, codex_auth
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
            cache = AutoCacheState('Codex')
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


def agy_stream(*chunks, finish="STOP", usage=None):
    """An Antigravity SSE body: one event per list of parts, the last one finishing."""
    events = []
    for i, parts in enumerate(chunks):
        candidate = {"content": {"role": "model", "parts": parts}}
        response = {"candidates": [candidate]}
        if i == len(chunks) - 1:
            candidate["finishReason"] = finish
            response["usageMetadata"] = usage or {"promptTokenCount": 100, "cachedContentTokenCount": 40,
                                                  "candidatesTokenCount": 7, "thoughtsTokenCount": 3}
        events.append("data: " + json.dumps({"response": response, "traceId": "t"}) + "\r\n\r\n")
    stream = io.BytesIO("".join(events).encode())
    stream.headers = {"Content-Type": "text/event-stream"}
    return stream


AGY_MODELS = {"models": {"gemini-4-hydrogen-sonar": {}, "gemini-3.8-flash-tiered": {},
                         "claude-opus-5-5-disabled": {}}}


class AgyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name, value in (("SESSION_DIR", self.root / '.claude-light'),):
            p = patch.object(sessions, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name in ("_project", "_models"):
            p = patch.object(agy, name, None)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(agy, "access_token", return_value="token")
        self.token = p.start()
        self.addCleanup(p.stop)
        self.stdout = contextlib.redirect_stdout(io.StringIO())
        self.stdout.__enter__()
        self.addCleanup(self.stdout.__exit__, None, None, None)

    def transport(self, generations):
        """urlopen stand-in: answers project/model lookups, records generate bodies."""
        self.requests = []
        generations = iter(generations)

        def urlopen(request, timeout=None):
            self.assertEqual(request.get_header('User-agent'), 'antigravity')
            method = request.full_url.removeprefix(agy.API)
            body = json.loads(request.data)
            if method == 'loadCodeAssist':
                return WireResponse({"cloudaicompanionProject": "proj"}, sse=False)
            if method == 'fetchAvailableModels':
                self.assertEqual(body, {"project": "proj"})
                return WireResponse(AGY_MODELS, sse=False)
            self.assertEqual(method, 'streamGenerateContent?alt=sse')
            self.requests.append(body)
            result = next(generations)
            if isinstance(result, Exception):
                raise result
            return result
        return patch.object(agy.urllib.request, 'urlopen', side_effect=urlopen)

    def test_tool_loop_signatures_images_and_resume(self):
        image = self.root / 'x.png'
        image.write_bytes(b'\x89PNG\r\n\x1a\nimage')
        first = agy_stream(
            [{"thoughtSignature": "sig", "functionCall": {"name": "bash", "args": {"command": "printf ok"}, "id": "c1"}}],
            [{"functionCall": {"name": "view_image", "args": {"path": str(image)}}}])
        second = agy_stream([{"text": "all "}], [{"text": "done"}, {"thoughtSignature": "sig2", "text": ""}])
        session = sessions.Session.new()
        session.provider, session.model = 'agy', agy.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": "go"})
        cache = AutoCacheState('Antigravity')
        with self.transport([first, second]):
            run_turn([{"type": "text", "text": agy.IDENTITY}], session, cache, agy)
        first_req, second_req = self.requests
        self.assertEqual(first_req['project'], 'proj')
        self.assertEqual(first_req['model'], 'gemini-4-hydrogen-sonar')
        self.assertEqual(first_req['request']['generationConfig'], {"thinkingConfig": {"thinkingLevel": "medium"}})
        self.assertEqual(first_req['request']['systemInstruction'], {"parts": [{"text": agy.IDENTITY}]})
        model_turn, results = second_req['request']['contents'][1:]
        # Replayed exactly, signature included, and the missing id is not invented.
        self.assertEqual(model_turn['parts'][0]['thoughtSignature'], 'sig')
        self.assertNotIn('id', model_turn['parts'][1]['functionCall'])
        bash, view = (p['functionResponse'] for p in results['parts'])
        self.assertEqual(bash, {"name": "bash", "id": "c1", "response": {"output": "ok"}})
        self.assertNotIn('id', view)
        self.assertEqual(view['name'], 'view_image')
        self.assertEqual(view['parts'][0]['inlineData']['mimeType'], 'image/png')
        self.assertEqual(cache.context, 110)
        self.assertIsNone(cache.keepalive_in())
        # Text chunks are joined; the saved session replays the same way.
        texts = [b['text'] for b in session.messages[-1]['content'] if b['type'] == 'text']
        self.assertEqual(texts, ['all done'])
        saved = sessions.Session.load()
        self.assertEqual(agy.contents(saved.messages), agy.contents(session.messages))

    def test_model_resolution(self):
        with self.transport([]):
            self.assertEqual(agy.resolve('gemini-4-hydrogen-high'), ('gemini-4-hydrogen-sonar', 'high'))
            self.assertEqual(agy.resolve('gemini-3.8-flash-low'), ('gemini-3.8-flash-tiered', 'low'))
            self.assertEqual(agy.resolve('gemini-4-hydrogen-sonar'), ('gemini-4-hydrogen-sonar', None))
            with self.assertRaisesRegex(ApiError, 'available: gemini-3.8-flash-tiered, gemini-4-hydrogen-sonar'):
                agy.resolve('claude-opus-5-5-medium')

    def test_unavailable_retries_once_then_errors_are_reported(self):
        busy = lambda: urllib.error.HTTPError('url', 503, 'busy', {}, io.BytesIO(
            json.dumps({"error": {"code": 503, "message": "No capacity"}}).encode()))
        session = [{"role": "user", "content": "hi"}]
        with self.transport([busy(), agy_stream([{"text": "hi"}])]), patch.object(agy.time, 'sleep') as sleep:
            result = agy.call_api('gemini-4-hydrogen-low', [{"type": "text", "text": "s"}], session, AutoCacheState('A'))
        sleep.assert_called_once()
        self.assertEqual(result['stop_reason'], 'end_turn')
        with self.transport([busy(), busy()]), patch.object(agy.time, 'sleep'), self.assertRaisesRegex(ApiError, 'No capacity'):
            agy.call_api('gemini-4-hydrogen-low', [{"type": "text", "text": "s"}], session, AutoCacheState('A'))
        for body in (b'', b'data: {broken\n\n', b'data: {"error": {"code": 429, "message": "quota"}}\n\n'):
            stream = io.BytesIO(body)
            with self.subTest(body=body), self.assertRaises(ApiError):
                agy.read_stream(stream)
        with self.assertRaisesRegex(ApiError, 'SAFETY'):
            agy.normalize(*agy.read_stream(agy_stream([], finish="SAFETY")))

    def test_unauthorized_refreshes_once(self):
        error = urllib.error.HTTPError('url', 401, 'unauthorized', {}, io.BytesIO(b'{}'))
        with patch.object(agy.urllib.request, 'urlopen', side_effect=[error, WireResponse({"cloudaicompanionProject": "p"}, sse=False)]):
            self.assertEqual(agy.authenticate(), 'p')
        self.assertEqual([c.kwargs for c in self.token.call_args_list], [{'force_refresh': False}, {'force_refresh': True}])

    def test_interrupted_call_and_cli(self):
        messages = [{"role": "assistant", "content": agy.normalize(
            [{"functionCall": {"name": "bash", "args": {"command": "sleep 9"}, "id": "c1"}}], {}, "STOP")['content']}]
        repair(messages)
        reply = agy.contents(messages)[1]['parts'][0]['functionResponse']
        self.assertEqual(reply['response'], {"error": "(interrupted by user)"})
        with patch('sys.argv', ['claude-light', '--provider', 'agy', 'hello']), self.transport([agy_stream([{"text": "hello"}])]):
            cli.main()
        saved = sessions.Session.load()
        self.assertEqual((saved.provider, saved.model), ('agy', agy.DEFAULT_MODEL))


class AgyAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'antigravity-oauth-token'
        for p in (patch.object(agy_auth, 'token_path', return_value=self.path),
                  patch.object(agy_auth, 'client_secrets', return_value=['secret']),
                  patch.object(agy_auth, '_known_secret', None)):
            p.start()
            self.addCleanup(p.stop)

    def write(self, expiry):
        self.path.write_text(json.dumps({"token": {"access_token": "old", "token_type": "Bearer",
            "refresh_token": "refresh", "expiry": expiry, "expires_in": 3599}, "auth_method": "consumer"}))

    def test_valid_expired_and_missing(self):
        with self.assertRaisesRegex(ValueError, 'agy'):
            agy_auth.access_token()
        self.write('2999-01-01T00:00:00.123456789+09:00')
        with patch.object(agy_auth.urllib.request, 'urlopen') as request:
            self.assertEqual(agy_auth.access_token(), 'old')
            request.assert_not_called()
        self.write('2000-01-01T00:00:00.123456789+09:00')
        with patch.object(agy_auth.urllib.request, 'urlopen', return_value=WireResponse(
                {"access_token": "new", "expires_in": 3599}, sse=False)) as request:
            self.assertEqual(agy_auth.access_token(), 'new')
        sent = request.call_args.args[0]
        self.assertIn(b'grant_type=refresh_token', sent.data)
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved['token']['refresh_token'], 'refresh')
        self.assertEqual(saved['auth_method'], 'consumer')
        self.assertGreater(agy_auth.expiry_time(saved['token']['expiry']), time.time() + 3000)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_wrong_secret_is_skipped(self):
        self.write('2000-01-01T00:00:00+09:00')
        wrong = urllib.error.HTTPError(agy_auth.TOKEN_URL, 401, 'Unauthorized', {},
                                       io.BytesIO(b'{"error": "invalid_client"}'))
        with patch.object(agy_auth, 'client_secrets', return_value=['bad', 'good']), \
                patch.object(agy_auth.urllib.request, 'urlopen', side_effect=[
                    wrong, WireResponse({"access_token": "new"}, sse=False)]) as request:
            self.assertEqual(agy_auth.access_token(), 'new')
        self.assertIn(b'client_secret=good', request.call_args.args[0].data)
        self.assertEqual(agy_auth._known_secret, 'good')


if __name__ == '__main__':
    unittest.main()

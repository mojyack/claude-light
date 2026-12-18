"""Offline provider integration tests. No real credentials or API calls."""
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import urllib.error

from claude_light import cli, sessions, tools
from claude_light.agent import run_turn
from claude_light.cache import AutoCacheState, CacheState
from claude_light.messages import repair
from claude_light.providers import agy, agy_auth, anthropic, codex, codex_auth, muse_chat, muse_gateway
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
        self.assertEqual(requests[0]['model'], 'gpt-6.1-sol')
        self.assertEqual(requests[0]['reasoning'], {"effort": "medium"})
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

    def test_codex_apply_patch_is_a_freeform_tool(self):
        # (with the enable-edit-tool tweak)
        (self.root / "f.txt").write_text("old\n")
        patch_text = f"*** Begin Patch\n*** Update File: {self.root}/f.txt\n-old\n+new\n*** End Patch\n"
        call = {"type": "custom_tool_call", "id": "ctc_1", "call_id": "call_p",
                "name": "apply_patch", "input": patch_text, "status": "completed"}
        requests = []
        outputs = iter([response([call]), response([text_item('done')])])
        def transport(request, **kwargs):
            requests.append(json.loads(request.data))
            return WireResponse(next(outputs))
        session = sessions.Session.new()
        session.provider, session.model = 'codex', codex.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": "edit"})
        with patch.object(codex, 'credentials', return_value=('token', 'account', True)), \
                patch.object(codex.urllib.request, 'urlopen', side_effect=transport), \
                patch.object(tools, 'EDIT_TOOL_ON', True):
            run_turn([{"type": "text", "text": "system"}], session, AutoCacheState('Codex'), codex)
        self.assertEqual((self.root / "f.txt").read_text(), "new\n")
        tool = next(t for t in requests[0]['tools'] if t['name'] == 'apply_patch')
        self.assertEqual((tool['type'], tool['format']['syntax']), ('custom', 'lark'))
        self.assertEqual(requests[1]['input'][1:], [call, {
            "type": "custom_tool_call_output", "call_id": "call_p",
            "output": f"Success. Updated the following files:\nM {self.root}/f.txt"}])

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
        self.assertEqual(requests[0]['model'], 'claude-opus-5-5')
        self.assertEqual(requests[0]['thinking'], {"type": "adaptive"})
        self.assertEqual(requests[0]['output_config'], {"effort": "high"})
        self.assertEqual((requests[0]['max_tokens'], requests[0]['stream']), (64000, True))
        self.assertEqual(requests[1]['messages'][-1]['content'][0]['content'], 'claude works')
        self.assertTrue(cache.cached)
        self.assertNotIn('cache_control', session.messages[0])

    def test_anthropic_streamed_reply_is_assembled(self):
        events = [
            {"type": "message_start", "message": {"id": "m", "role": "assistant", "content": [],
                                                  "stop_reason": None, "usage": {"input_tokens": 5, "output_tokens": 1}}},
            {"type": "ping"},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hm"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "he"}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "llo"}},
            {"type": "content_block_stop", "index": 1},
            {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "t1", "name": "bash", "input": {}}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"comm'}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": 'and": "ls"}'}},
            {"type": "content_block_stop", "index": 2},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 42}},
            {"type": "message_stop"},
        ]
        wire = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        message = anthropic.read_stream(io.BytesIO(wire))
        self.assertEqual(message["content"], [
            {"type": "thinking", "thinking": "hm", "signature": "sig"},
            {"type": "text", "text": "hello"},
            {"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "ls"}}])
        self.assertEqual(message["stop_reason"], "tool_use")
        self.assertEqual(message["usage"], {"input_tokens": 5, "output_tokens": 42})
        error = f"data: {json.dumps({'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'busy'}})}\n\n"
        with self.assertRaises(ApiError) as cm:
            anthropic.read_stream(io.BytesIO(error.encode()))
        self.assertEqual(cm.exception.code, 529)
        with self.assertRaises(ApiError):
            anthropic.read_stream(io.BytesIO(wire[:len(wire) // 2]))

    def anthropic_transport(self, outputs):
        def transport(request, **kwargs):
            result = outputs.pop(0)
            result['usage'] = {"input_tokens": 30, "output_tokens": 10}
            return WireResponse(result, sse=False)
        return patch.object(anthropic.urllib.request, 'urlopen', side_effect=transport)

    def test_anthropic_streamed_web_search_is_assembled(self):
        result = {"type": "web_search_tool_result", "tool_use_id": "s1",
                  "content": [{"type": "web_search_result", "url": "https://a.example/x",
                               "title": "A", "encrypted_content": "E"}]}
        cite = {"type": "web_search_result_location", "url": "https://a.example/x",
                "title": "A", "cited_text": "c", "encrypted_index": "I"}
        events = [
            {"type": "message_start", "message": {"role": "assistant", "content": [], "usage": {}}},
            {"type": "content_block_start", "index": 0, "content_block":
                {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"query": "q"}'}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": result},
            {"type": "content_block_stop", "index": 1},
            {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "citations_delta", "citation": cite}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "cited"}},
            {"type": "content_block_stop", "index": 2},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {}},
            {"type": "message_stop"},
        ]
        wire = "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()
        message = anthropic.read_stream(io.BytesIO(wire))
        self.assertEqual(message["content"], [
            {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}},
            result, {"type": "text", "text": "cited", "citations": [cite]}])

    def test_anthropic_web_search_pauses_and_continues(self):
        use = {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "python release"}}
        result = {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [
            {"type": "web_search_result", "url": "https://www.python.org/downloads/", "title": "P", "encrypted_content": "E"}]}
        cite = {"type": "web_search_result_location", "url": "https://www.python.org/downloads/",
                "title": "P", "cited_text": "3.15", "encrypted_index": "I"}
        outputs = [
            {"content": [use], "stop_reason": "pause_turn"},
            {"content": [result, {"type": "text", "text": "It is "},
                         {"type": "text", "text": "3.15", "citations": [cite]},
                         {"type": "text", "text": "."}],
             "stop_reason": "end_turn"},
        ]
        requests = []
        def transport(request, **kwargs):
            requests.append(json.loads(request.data))
            out = outputs.pop(0)
            out['usage'] = {"input_tokens": 1, "output_tokens": 1,
                            "server_tool_use": {"web_search_requests": 1}}
            return WireResponse(out, sse=False)
        session = sessions.Session.new()
        session.model = anthropic.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": "latest python?"})
        # A finished background job must not be reported in the middle of
        # the paused reply.
        notices = iter([None, "[event] job done"])
        with patch.object(tools, 'WEB_SEARCH_ON', True), patch.object(anthropic, 'load_token', return_value='fake'), \
                patch.object(anthropic.urllib.request, 'urlopen', side_effect=transport), \
                patch('claude_light.agent.collect_events', side_effect=lambda **kw: next(notices, None)):
            stop = run_turn([{"type": "text", "text": anthropic.IDENTITY}], session, CacheState('1h'), anthropic)
        self.assertEqual(stop, 'end_turn')
        self.assertIn(tools.WEB_SEARCH_TOOL, requests[0]['tools'])
        # The paused reply goes back as it is, last, with the cache marker.
        self.assertEqual(requests[1]['messages'][-1],
                         {"role": "assistant", "content": [dict(use, cache_control={"type": "ephemeral", "ttl": "1h"})]})
        self.assertEqual([m["role"] for m in session.messages], ["user", "assistant", "assistant"])
        self.assertNotIn("job done", json.dumps(session.messages))
        out = sys.stdout.getvalue()
        self.assertIn("[web_search] python release", out)
        self.assertIn("(1 result: www.python.org)", out)
        self.assertIn("It is 3.15.\n", out)
        self.assertIn("[source] https://www.python.org/downloads/", out)
        self.assertIn("| 2 web searches |", out)
        # Both halves answer each other: repair leaves them alone.
        before = json.dumps(session.messages)
        repair(session.messages)
        self.assertEqual(json.dumps(session.messages), before)

    def test_web_search_answered_after_tool_results_is_kept(self):
        # The search runs alongside a tool call; its result comes in the
        # reply after the tool_result.
        use = {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}}
        call = {"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "true"}}
        result = {"type": "web_search_tool_result", "tool_use_id": "s1", "content": []}
        outputs = [{"content": [call, use], "stop_reason": "tool_use"},
                   {"content": [result, {"type": "text", "text": "done"}], "stop_reason": "end_turn"}]
        session = sessions.Session.new()
        session.model = anthropic.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": "go"})
        with patch.object(tools, 'WEB_SEARCH_ON', True), patch.object(anthropic, 'load_token', return_value='fake'), \
                self.anthropic_transport(outputs), \
                patch('claude_light.agent.run_bash', return_value=("ok", False, None)):
            run_turn([{"type": "text", "text": anthropic.IDENTITY}], session, CacheState('1h'), anthropic)
        self.assertEqual(session.messages[1]["content"], [call, use])
        self.assertEqual(session.messages[3]["content"][0], result)

    def test_unanswered_web_searches_are_dropped(self):
        use = {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}}
        messages = [{"role": "user", "content": "hi"},
                    {"role": "assistant", "content": [{"type": "text", "text": "looking"}, use]},
                    {"role": "user", "content": "never mind"},
                    {"role": "assistant", "content": [dict(use, id="s2")]}]
        repair(messages)
        self.assertEqual(messages[1]["content"], [{"type": "text", "text": "looking"}])
        self.assertEqual(messages[3]["content"], [{"type": "text", "text": "(interrupted by user)"}])
        # ...and so is one of a cut-off reply.
        outputs = [{"content": [{"type": "text", "text": "partial"}, use], "stop_reason": "max_tokens"}]
        session = sessions.Session.new()
        session.model = anthropic.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": "go"})
        with patch.object(anthropic, 'load_token', return_value='fake'), self.anthropic_transport(outputs):
            run_turn([{"type": "text", "text": anthropic.IDENTITY}], session, CacheState('1h'), anthropic)
        self.assertEqual(session.messages[-1], {"role": "assistant", "content": [{"type": "text", "text": "partial"}]})

    def test_web_search_tweak_gives_each_provider_its_tool(self):
        def tools_of(call):
            body = {}
            def capture(b):
                body.update(b)
                raise ApiError(500, "stop")
            with self.assertRaises(ApiError):
                call(capture)
            return body["tools"]
        anthropic_tools = lambda post: (patch.object(anthropic, 'post', side_effect=post),)
        for on in (False, True):
            with self.subTest(on=on), patch.object(tools, 'WEB_SEARCH_ON', on):
                def claude(post):
                    with patch.object(anthropic, 'post', side_effect=post):
                        anthropic.call_api(anthropic.DEFAULT_MODEL, [{"type": "text", "text": "s"}],
                                           [{"role": "user", "content": "hi"}], CacheState('1h'))
                def gpt(post):
                    with patch.object(codex, 'post', side_effect=post):
                        codex.call_api(codex.DEFAULT_MODEL, [{"type": "text", "text": "s"}],
                                       [{"role": "user", "content": "hi"}], AutoCacheState('Codex'))
                self.assertEqual(tools.WEB_SEARCH_TOOL in tools_of(claude), on)
                self.assertEqual({"type": "web_search"} in tools_of(gpt), on)
        # The tweak is accepted for every provider.
        bodies = []
        def transport(request, **kwargs):
            bodies.append(json.loads(request.data))
            return WireResponse({"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                 "usage": {"input_tokens": 1, "output_tokens": 1}}, sse=False)
        with patch('sys.argv', ['claude-light', '-T', 'enable-web-search', 'hi']), \
                patch.object(anthropic, 'load_token', return_value='fake'), \
                patch.object(anthropic.urllib.request, 'urlopen', side_effect=transport), \
                patch.object(tools, 'WEB_SEARCH_ON', False):
            cli.main()
            self.assertTrue(tools.WEB_SEARCH_ON)
        self.assertIn(tools.WEB_SEARCH_TOOL, bodies[0]['tools'])
        with patch('sys.argv', ['claude-light', '-p', 'codex', '-T', 'enable-web-search', 'hi']), \
                patch.object(codex, 'authenticate'), patch.object(codex, 'post', return_value=response([text_item('hi')])), \
                patch.object(tools, 'WEB_SEARCH_ON', False):
            cli.main()
            self.assertTrue(tools.WEB_SEARCH_ON)

    def test_codex_web_search_is_shown_and_replayed(self):
        search = {"type": "web_search_call", "id": "ws_1", "status": "completed",
                  "action": {"type": "search", "query": "python release"}}
        page = {"type": "web_search_call", "id": "ws_2", "status": "completed",
                "action": {"type": "open_page", "url": "https://www.python.org/downloads/"}}
        failed = {"type": "web_search_call", "id": "ws_3", "status": "failed", "action": {"type": "search", "query": "x"}}
        answer = text_item("It is 3.15.")
        answer["content"][0]["annotations"] = [
            {"type": "url_citation", "start_index": 6, "end_index": 10,
             "url": "https://www.python.org/downloads/", "title": "Python"}]
        requests = []
        outputs = iter([response([search, page, failed, answer]), response([text_item('ok')])])
        def transport(request, **kwargs):
            requests.append(json.loads(request.data))
            return WireResponse(next(outputs))
        session = sessions.Session.new()
        session.provider, session.model = 'codex', codex.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": "latest python?"})
        with patch.object(tools, 'WEB_SEARCH_ON', True), \
                patch.object(codex, 'credentials', return_value=('token', 'account', True)), \
                patch.object(codex.urllib.request, 'urlopen', side_effect=transport):
            run_turn([{"type": "text", "text": "system"}], session, AutoCacheState('Codex'), codex)
            session.messages.append({"role": "user", "content": "thanks"})
            run_turn([{"type": "text", "text": "system"}], session, AutoCacheState('Codex'), codex)
        out = sys.stdout.getvalue()
        self.assertIn("[web_search] python release\n", out)
        self.assertIn("[web_search] open https://www.python.org/downloads/\n", out)
        self.assertIn("(search failed: failed)", out)
        self.assertIn("It is 3.15.\n[source] https://www.python.org/downloads/\n", out)
        self.assertIn("| 2 web searches |", out)  # ws_1 and ws_3; opening a page is not one
        # The items go back as they came; the display blocks do not.
        self.assertEqual(requests[1]['input'][1:5], [search, page, failed, answer])
        self.assertNotIn('"type": "web_search"', json.dumps(requests[1]['input']))
        # A resumed session shows them again.
        sys.stdout.seek(0)
        sys.stdout.truncate()
        from claude_light.agent import show_history
        show_history(sessions.Session.load(str(session.path)).messages)
        self.assertIn("[web_search] python release\n", sys.stdout.getvalue())

    def test_session_dir_is_outside_the_working_directory(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / 'state')}):
            d = sessions.session_dir(Path('/work/my project'))
        self.assertEqual(d, self.root / 'state/claude-light/sessions/%2Fwork%2Fmy%20project')
        self.assertNotEqual(sessions.session_dir(Path('/a-b')), sessions.session_dir(Path('/a/b')))

    def test_refused_reply_is_reported_and_its_tool_calls_not_run(self):
        marker = self.root / 'ran'
        outputs = [{"content": [{"type": "thinking", "thinking": "", "signature": "s"},
                                {"type": "tool_use", "id": "t1", "name": "bash",
                                 "input": {"command": f"touch {marker}"}}],
                    "stop_reason": "refusal"}]
        session = sessions.Session.new()
        session.model = anthropic.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": "run"})
        with patch.object(anthropic, 'load_token', return_value='fake'), self.anthropic_transport(outputs):
            stop = run_turn([{"type": "text", "text": anthropic.IDENTITY}], session, CacheState('1h'), anthropic)
        self.assertEqual(stop, 'refusal')
        self.assertFalse(marker.exists())
        # No empty or tool-call-only assistant message is left behind.
        self.assertEqual(session.messages, [{"role": "user", "content": "run"}])
        self.assertIn('[stopped] refusal: ', sys.stdout.getvalue())

    def test_cut_off_reply_keeps_its_text_and_fails_a_one_shot_run(self):
        outputs = [{"content": [{"type": "text", "text": "partial"},
                                {"type": "tool_use", "id": "t1", "name": "bash", "input": {}}],
                    "stop_reason": "max_tokens"}]
        with patch('sys.argv', ['claude-light', 'go']), patch.object(anthropic, 'load_token', return_value='fake'), \
                self.anthropic_transport(outputs), self.assertRaises(SystemExit) as error:
            cli.main()
        self.assertEqual(error.exception.code, 1)
        saved = sessions.Session.load()
        self.assertEqual(saved.messages[-1], {"role": "assistant", "content": [{"type": "text", "text": "partial"}]})

    def test_cli_tells_the_model_the_working_directory(self):
        bodies = []
        def transport(request, **kwargs):
            bodies.append(json.loads(request.data))
            return WireResponse({"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                 "usage": {"input_tokens": 1, "output_tokens": 1}}, sse=False)
        with patch('sys.argv', ['claude-light', 'hi']), patch.object(anthropic, 'load_token', return_value='fake'), \
                patch.object(anthropic.urllib.request, 'urlopen', side_effect=transport):
            cli.main()
        texts = [b['text'] for b in bodies[0]['system']]
        self.assertEqual(texts, [anthropic.IDENTITY, f"Working directory: {os.getcwd()}"])

    def test_empty_reply_is_not_saved(self):
        outputs = [{"content": [], "stop_reason": "end_turn"}]
        session = sessions.Session.new()
        session.model = anthropic.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": "hi"})
        with patch.object(anthropic, 'load_token', return_value='fake'), self.anthropic_transport(outputs):
            stop = run_turn([{"type": "text", "text": anthropic.IDENTITY}], session, CacheState('1h'), anthropic)
        self.assertEqual(stop, 'end_turn')
        self.assertEqual(len(session.messages), 1)

    def test_codex_and_agy_report_refusals_and_filters(self):
        refusal = {"type": "message", "id": "m", "role": "assistant", "status": "completed",
                   "content": [{"type": "refusal", "refusal": "no"}]}
        self.assertEqual(codex.normalize(response([refusal]))['stop_reason'], 'refusal')
        self.assertEqual(codex.normalize(response([text_item('ok')]))['stop_reason'], 'end_turn')
        self.assertEqual(agy.normalize([{"text": "x"}], {}, "SAFETY")['stop_reason'], 'safety')
        self.assertEqual(agy.normalize([{"text": "x"}], {}, "MAX_TOKENS")['stop_reason'], 'max_tokens')
        self.assertEqual(agy.normalize([{"text": "x"}], {}, "STOP")['stop_reason'], 'end_turn')

    def test_cli_selects_provider_and_resumes_it(self):
        args = ['claude-light', '--provider', 'codex', '--model', 'gpt-6.1-terra-high', 'hello']
        with patch('sys.argv', args), patch.object(codex, 'authenticate'), patch.object(codex, 'post', return_value=response([text_item('hello')])):
            cli.main()
        saved = sessions.Session.load()
        self.assertEqual((saved.provider, saved.model), ('codex', 'gpt-6.1-terra-high'))
        with patch('sys.argv', ['claude-light', '-c', 'again']), patch.object(codex, 'authenticate'), patch.object(codex, 'post', return_value=response([text_item('again')])):
            cli.main()
        saved = sessions.Session.load()
        self.assertEqual(len(saved.messages), 4)
        with patch('sys.argv', ['claude-light', '-c', '--provider', 'claude']), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            cli.main()
        self.assertEqual(error.exception.code, 2)

    def test_cli_models_lists_model_effort_ids_and_exits(self):
        for argv, provider in ((['claude-light', '--models'], anthropic),
                               (['claude-light', '--provider', 'codex', '--models'], codex)):
            out = io.StringIO()
            with patch('sys.argv', argv), contextlib.redirect_stdout(out):
                cli.main()
            self.assertEqual(out.getvalue().splitlines(), provider.model_ids())
        self.assertIn('claude-opus-5-5-high', anthropic.model_ids())
        with patch('sys.argv', ['claude-light', '--provider', 'codex', '--model', 'gpt-6.1-sol', 'hi']), \
                patch.object(codex, 'authenticate'), self.assertRaises(SystemExit):
            cli.main()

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


class DeleteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.session_dir = patch.object(sessions, "SESSION_DIR", Path(self.tmp.name))
        self.session_dir.start()
        self.addCleanup(self.session_dir.stop)
        self.out = io.StringIO()
        self.stdout = contextlib.redirect_stdout(self.out)
        self.stdout.__enter__()
        self.addCleanup(self.stdout.__exit__, None, None, None)

    def tree(self):
        """[0] one, then [1] two / [2] three, [3] two' / [4] three',
        [5] two'' (here): turns 2-5 are /tree's numbers 2-6."""
        user = lambda t: {"role": "user", "content": t}
        reply = lambda t: {"role": "assistant", "content": [{"type": "text", "text": t}]}
        session = sessions.Session.new()
        session.messages += [user("one"), reply("1"), user("two"), reply("2"), user("three"), reply("3")]
        session.save()
        for branch in (["two'", "three'"], ["two''"]):
            session.move(session.path_ids[1])
            for t in branch:
                session.messages += [user(t), reply(t)]
            session.save()
        return session

    def command(self, line, session, answer="y"):
        self.out.seek(0)
        self.out.truncate()
        with patch.object(cli, "ask", return_value=answer) as asked:
            self.assertTrue(cli.slash_command(line, None, session))
        return self.out.getvalue(), asked

    def texts(self, messages):
        return [sessions.message_text(m) for m in messages]

    def test_deletes_a_branch_and_renumbers(self):
        session = self.tree()
        out, asked = self.command("/delete 4", session)
        self.assertIn("delete turn 4 and the 1 turn after it (4 messages)?", asked.call_args[0][0])
        self.assertIn("[deleted turn 4", out)
        self.assertIn("[4] two''  <- here", out)  # the tree after renumbering
        loaded = sessions.Session.load(str(session.path))
        self.assertEqual(len(loaded.nodes), 8)
        self.assertNotIn("two'", self.texts(n["message"] for n in loaded.nodes))
        self.assertEqual(self.texts(loaded.messages), ["one", "1", "two''", "two''"])
        self.assertEqual(len(sessions.turn_tree(loaded)[1]), 5)
        # The rest of the tree still works: go to the other branch.
        self.command("/goto 3", loaded)
        self.assertEqual(loaded.messages[4]["content"], "three")

    def test_refuses_the_current_path_and_asks_first(self):
        session = self.tree()
        before = session.path.read_text()
        for line, error in [("/delete 1", "leads to where you are"), ("/delete 6", "leads to where you are"),
                            ("/delete 0", "usage: /delete N (1-6"), ("/delete 7", "usage"), ("/delete x", "usage")]:
            out, asked = self.command(line, session)
            self.assertIn(error, out)
            asked.assert_not_called()
        out, _ = self.command("/delete 2", session, answer="")
        self.assertIn("[not deleted]", out)
        self.assertEqual(session.path.read_text(), before)
        with self.assertRaises(ValueError):
            session.delete(session.path_ids[2])

    def test_goto_returns_the_next_input(self):
        # Here is two'' (turn 6); going back offers the turn left behind.
        session = self.tree()
        self.assertEqual(cli.slash_command("/goto 1", None, session), "two''")
        # From turn 1 again (not on the path now): the newest turn after it.
        self.assertEqual(cli.slash_command("/goto 1", None, session), "two''")
        # Along a path: the turn it went on with, not the newest.
        cli.slash_command("/goto 3", None, session)
        self.assertEqual(cli.slash_command("/goto 1", None, session), "two")
        self.assertEqual(cli.slash_command("/goto 0", None, session), "one")
        # Nothing after a branch's last turn; a job event is not offered.
        self.assertIs(cli.slash_command("/goto 3", None, session), True)
        session.messages += [{"role": "user", "content": "[event] job 1 exited"}]
        session.save()
        self.assertIs(cli.slash_command("/goto 3", None, session), True)

    def test_goto_back_from_here(self):
        # Here is two'' (one -> two''): -1 redoes two'', -2 goes to the start.
        session = self.tree()
        self.assertEqual(cli.slash_command("/goto -1", None, session), "two''")
        self.assertEqual(self.texts(session.messages), ["one", "1"])
        cli.slash_command("/goto 3", None, session)  # one -> two -> three
        self.assertEqual(cli.slash_command("/goto -2", None, session), "two")
        self.assertEqual(self.texts(session.messages), ["one", "1"])
        cli.slash_command("/goto 3", None, session)
        self.assertEqual(cli.slash_command("/goto -3", None, session), "one")
        self.assertEqual(session.messages, [])
        cli.slash_command("/goto 3", None, session)
        for line, error in [("/goto -4", "cannot go back 4 turns: 3"), ("/goto -0", "usage: /goto -N"),
                            ("/goto -x", "usage: /goto N")]:
            out, _ = self.command(line, session)
            self.assertIn(error, out)
        self.assertEqual(len(session.messages), 6)

    def test_goto_ahead_from_here(self):
        # one -> {two -> three, two' -> three', two''}
        session = self.tree()
        cli.slash_command("/goto 0", None, session)
        self.assertEqual(cli.slash_command("/goto +1", None, session), "two''")
        self.assertEqual(self.texts(session.messages), ["one", "1"])
        out, _ = self.command("/goto +2", session)
        self.assertIn("[the way forks right here: /goto 2 or /goto 4 or /goto 6 (see /tree)]", out)
        self.assertEqual(len(session.messages), 2)
        cli.slash_command("/goto 0", None, session)
        out, _ = self.command("/goto +3", session)
        self.assertIn("[the way forks after 1 turn: /goto 2", out)
        self.assertEqual(session.messages, [])
        cli.slash_command("/goto 2", None, session)
        self.assertIs(cli.slash_command("/goto +1", None, session), True)
        self.assertEqual(self.texts(session.messages)[-1], "3")
        for line, error in [("/goto +1", "cannot go forward 1 turn: 0 ahead"), ("/goto +0", "usage: /goto +N"),
                            ("/goto +x", "usage: /goto N")]:
            out, _ = self.command(line, session)
            self.assertIn(error, out)
        cli.slash_command("/goto 2", None, session)
        out, _ = self.command("/goto +2", session)
        self.assertIn("cannot go forward 2 turns: 1 ahead", out)
        self.assertEqual(self.texts(session.messages)[-1], "2")

    def test_deleting_everything_from_the_start_removes_the_file(self):
        session = self.tree()
        self.command("/goto 0", session)
        self.command("/delete 1", session)
        self.assertEqual((session.nodes, session.messages), ([], []))
        self.assertFalse(session.path.exists())
        out, _ = self.command("/delete 1", session)
        self.assertIn("[no turns to delete]", out)
        session.messages.append({"role": "user", "content": "again"})
        session.save()
        self.assertEqual(len(sessions.Session.load(str(session.path)).nodes), 1)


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

    def test_empty_completed_output_takes_the_done_items(self):
        # The ChatGPT backend leaves response.completed's output empty
        # when the reply ran a web search.
        search = {"type": "web_search_call", "status": "completed",
                  "action": {"type": "search", "query": "q"}}
        events = [{"type": "response.output_item.done", "output_index": 1, "item": text_item('hi')},
                  {"type": "response.output_item.done", "output_index": 0, "item": search},
                  {"type": "response.completed", "response": response([])}]
        stream = io.BytesIO(''.join('data: ' + json.dumps(e) + '\n\n' for e in events).encode())
        stream.headers = {"Content-Type": "text/event-stream"}
        self.assertEqual(codex.read_response(stream)['output'], [search, text_item('hi')])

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
        self.assertEqual([call.kwargs for call in auth.call_args_list], [{'rejected': None}, {'rejected': 'fake'}])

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


AGY_MODELS = {"models": {"gemini-4-hydrogen-sonar": {"supportsThinking": True},
                         "gemini-3.8-flash-tiered": {"supportsThinking": True},
                         "tab_flash_lite_preview": {},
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
            self.assertEqual(agy.model_ids(), [f'gemini-3.8-flash-{e}' for e in agy.LEVELS]
                             + [f'gemini-4-hydrogen-{e}' for e in agy.LEVELS])
            for bare in ('gemini-4-hydrogen', 'gemini-4-hydrogen-sonar', 'claude-opus-5-5-medium'):
                with self.assertRaisesRegex(ApiError, 'available: gemini-3.8-flash-minimal, gemini-3.8-flash-low'):
                    agy.resolve(bare)

    def test_cli_models(self):
        out = io.StringIO()
        with patch('sys.argv', ['claude-light', '--provider', 'agy', '--models']), self.transport([]), \
                contextlib.redirect_stdout(out):
            cli.main()
        self.assertEqual(out.getvalue().splitlines(), agy.model_ids())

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
        self.assertEqual([c.kwargs for c in self.token.call_args_list], [{'rejected': None}, {'rejected': 'token'}])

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


    def test_web_search_is_a_grounded_request_of_its_own(self):
        call = {"functionCall": {"name": "google_web_search", "args": {"query": "日本 首都"}, "id": "c1"}}
        # The answer's grounding: offsets are of its UTF-8 bytes.
        answer = "首都は東京です。人口は多い。"
        first_end = len("首都は東京です。".encode())
        grounded = agy_stream([{"text": "首都は"}, {"text": answer[3:]}])
        event = json.loads(grounded.getvalue().decode().removeprefix("data: "))
        event["response"]["candidates"][0]["groundingMetadata"] = {
            "webSearchQueries": ["日本 首都"],
            "groundingChunks": [{"web": {"uri": "https://redirect/1", "title": "example.jp"}},
                                {"web": {"uri": "https://redirect/2", "title": ""}}],
            "groundingSupports": [
                {"segment": {"endIndex": first_end}, "groundingChunkIndices": [0]},
                {"segment": {"endIndex": len(answer.encode())}, "groundingChunkIndices": [0, 1]}]}
        grounded = io.BytesIO(("data: " + json.dumps(event) + "\r\n\r\n").encode())
        session = sessions.Session.new()
        session.provider, session.model = 'agy', 'gemini-4-hydrogen-low'
        session.messages.append({"role": "user", "content": "日本の首都は?"})
        with patch.object(tools, 'WEB_SEARCH_ON', True), patch.object(tools, 'EDIT_TOOL_ON', True), \
                self.transport([agy_stream([call]), grounded, agy_stream([{"text": "東京です。"}])]):
            run_turn([{"type": "text", "text": "system"}], session, AutoCacheState('Antigravity'), agy)
        decls = self.requests[0]["request"]["tools"][0]["functionDeclarations"]
        self.assertIn("google_web_search", [d["name"] for d in decls])
        self.assertTrue(next(d for d in decls if d["name"] == "google_web_search")["description"])
        # Every tool defined with a description is sent with it.
        self.assertEqual([d["name"] for d in decls if "description" in d],
                         ["replace", "write_file", "google_web_search"])
        search = self.requests[1]
        self.assertEqual(search["model"], "gemini-4-hydrogen-sonar")
        self.assertEqual(search["request"]["tools"], [{"googleSearch": {}}])
        self.assertEqual(search["request"]["contents"], [{"role": "user", "parts": [{"text": "日本 首都"}]}])
        self.assertEqual(search["request"]["generationConfig"], {"thinkingConfig": {"thinkingLevel": "low"}})
        result = self.requests[2]["request"]["contents"][-1]["parts"][0]["functionResponse"]
        self.assertEqual(result["name"], "google_web_search")
        self.assertEqual(result["response"]["output"],
                         'Web search results for "日本 首都":\n\n首都は東京です。[1]人口は多い。[1][2]\n\n'
                         'Sources:\n[1] example.jp (https://redirect/1)\n[2] redirect (https://redirect/2)')
        out = sys.stdout.getvalue()
        self.assertIn("[web_search] 日本 首都\n(2 results: example.jp, redirect)\n", out)
        self.assertIn("| 1 web search |", out)

    def test_failed_or_empty_web_search(self):
        with self.transport([urllib.error.HTTPError(agy.API, 500, "boom", {}, io.BytesIO(b"{}")),
                             agy_stream([{"text": ""}])]):
            text, is_error, names = agy.web_search('gemini-4-hydrogen-low', 'q')
            self.assertTrue(is_error)
            self.assertIn("web search failed: API error 500", text)
            text, is_error, names = agy.web_search('gemini-4-hydrogen-low', 'q')
            self.assertEqual((is_error, names), (False, []))
            self.assertIn('No search results', text)
        self.assertTrue(agy.web_search('gemini-4-hydrogen-low', ' ')[1])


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


class FakeMuse:
    """Stand-in for muse_gateway.Gateway: scripted turns, recorded requests.

    Each item of `turns` answers one /chat/stream: Muse's reply text, or a
    dict with "text" and "extra" (more events), or "interrupt" (the user
    presses Ctrl-C once the message is delivered)."""

    def __init__(self, turns, history=None):
        self.turns = list(turns)
        self.history = history if history is not None else []
        self.sent, self.calls = [], []
        self.streams = {}
        self.next_id = 1
        self.seq = 100
        self.sub = None
        self.queued = []
        self.interrupt = False

    def _stream(self):
        sid = self.next_id
        self.next_id += 1
        self.streams[sid] = muse_gateway.Stream()
        return sid

    def _push(self, sid, events):
        for ev in events:
            self.seq += 1
            ev.setdefault("seq", self.seq)
            self.streams[sid].buf += json.dumps(ev).encode() + b"\n"

    def _turn(self, body):
        chat = body["session_id"]
        self.sent.append(body)
        turn = self.turns.pop(0)
        payload = lambda **kw: {"session_id": chat, **kw}
        events = [{"event": "task.status", "payload": payload(task_id="root", root_agent_id="root", status="running")},
                  {"event": "message.user", "payload": payload(message_id="u")}]
        if turn == "interrupt":
            self.interrupt = True
            return events
        if isinstance(turn, str):
            turn = {"text": turn}
        self.seq += 1
        mid, seq = f"m{self.seq}", self.seq
        text = turn["text"] + "\n\n[usage] context_tokens=1000 response_tokens=10 source=provider"
        events += turn.get("extra", []) + [
            {"event": "delta.message_start", "payload": payload(message_id=mid, message_seq=seq)},
            {"event": "delta.text_append", "payload": payload(message_id=mid, text=turn["text"][:3])},
            {"event": "delta.message_done", "payload": payload(message_id=mid, message_seq=seq, transcript={
                "messages": [{"role": "assistant", "content": [{"type": "text", "text": text}]}]})},
            {"event": "task.status", "payload": payload(task_id="root", root_agent_id="root", status="completed")}]
        if turn.get("late"):  # the final text after the end of the turn
            events[-2], events[-1] = events[-1], events[-2]
        return events

    def request(self, verb, path, body=None):
        sid = self._stream()
        if path == "/chat/subscribe":
            self.sub = sid
            self._push(sid, [{"payload": {"subscribed": True}},
                             {"event": "model_lock.updated", "payload": {"locked": False}}] + self.queued)
            self.queued = []
        elif path == "/chat/stream":
            self._push(self.sub, self._turn(body))
            self.streams[sid].status, self.streams[sid].done = 200, True
            self.streams[sid].buf = b"{}"
        return sid

    def call(self, verb, path, body=None, timeout=60):
        self.calls.append((path, body))
        if path == "/model":
            return {"selected_model": "auto/auto", "available_models": [{"id": "auto/auto"}]}
        if path.startswith("/chat/history"):
            return {"chat_events": self.history, "has_more": False}
        if path == "/chat/stream":
            self.queued = self._turn(body)
            return {"session_id": body["session_id"]}
        return {}

    def reset(self, sid):
        self.streams.pop(sid, None)

    def pump(self, timeout=None):
        if self.interrupt and timeout:
            self.interrupt = False
            raise KeyboardInterrupt
        raise TimeoutError

    lines = muse_gateway.Gateway.lines

    def close(self):
        pass


class MuseChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patches = [patch.object(sessions, "SESSION_DIR", self.root / '.claude-light'),
                   patch.object(muse_chat, "TURN_TIMEOUT", 1),
                   patch.object(muse_chat, "_heads", {}), patch.object(muse_chat, "_interrupted", {}),
                   patch.object(muse_chat, "_reprime", set())]
        for name in ("_gw", "_sub", "_model_ok"):
            patches.append(patch.object(muse_chat, name, None))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.stdout = contextlib.redirect_stdout(io.StringIO())
        self.stdout.__enter__()
        self.addCleanup(self.stdout.__exit__, None, None, None)

    def connect(self, fake):
        return patch.object(muse_gateway, "connect", return_value=(fake, "node"))

    def restart(self):
        """What a new claude-light process knows: nothing in memory."""
        muse_chat._heads.clear()
        muse_chat._gw = muse_chat._sub = None

    def text(self, body):
        return body["items"][0]["text"]

    def session(self, text="go"):
        session = sessions.Session.new()
        session.provider, session.model = 'muse-chat', muse_chat.DEFAULT_MODEL
        session.messages.append({"role": "user", "content": text})
        return session

    def turn(self, session, text=None, cache=None):
        if text is not None:
            session.messages.append({"role": "user", "content": text})
        run_turn([{"type": "text", "text": muse_chat.IDENTITY}], session, cache or AutoCacheState('Muse'), muse_chat)

    def test_tool_loop_in_a_new_side_chat(self):
        fake = FakeMuse(['Let me look.\n<bash timeout="5">\nprintf ok\n</bash>', 'done'])
        session = self.session()
        cache = AutoCacheState('Muse')
        with self.connect(fake):
            self.turn(session, cache=cache)
        first, second = fake.sent
        self.assertTrue(self.text(first).startswith(muse_chat.PROTOCOL))
        self.assertIn(muse_chat.IDENTITY, self.text(first))
        self.assertTrue(self.text(first).endswith("\n\ngo"))
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertEqual(self.text(second), '<result tool="bash" error="false">\nok\n</result>')
        self.assertIn(("/session/rename", {"session_id": first["session_id"],
                                           "title": f"claude-light: {Path.cwd().name}"}), fake.calls)
        call = session.messages[1]["content"]
        self.assertEqual([b["type"] for b in call], ["muse_ref", "text", "tool_use"])
        self.assertEqual(call[1]["text"], "Let me look.")
        self.assertEqual(call[2]["input"], {"command": "printf ok", "timeout": 5})
        self.assertEqual(session.messages[-1]["content"][1], {"type": "text", "text": "done"})
        self.assertEqual(cache.context, 1010)
        self.assertIn("-- in 2,000 / out 20 |", self.stdout.__enter__().getvalue())

    def test_resume_reuses_the_side_chat_and_a_moved_one_is_replayed(self):
        fake = FakeMuse(['<bash>\nprintf ok\n</bash>', 'done', 'again', 'replayed'])
        session = self.session()
        with self.connect(fake):
            self.turn(session)
            chat = fake.sent[0]["session_id"]
            self.restart()
            self.turn(session, "more")
            self.assertEqual((fake.sent[2]["session_id"], self.text(fake.sent[2])), (chat, "more"))
            # The side chat went on without us (another branch, the web UI).
            self.restart()
            fake.history = [{"event_name": "message.user", "seq": 999, "payload": {}}]
            self.turn(session, "and now")
        replay = self.text(fake.sent[3])
        self.assertNotEqual(fake.sent[3]["session_id"], chat)
        self.assertTrue(replay.startswith(muse_chat.PROTOCOL))
        self.assertIn("<user>\ngo\n</user>\n\n<assistant>\n<bash>\nprintf ok\n</bash>\n</assistant>", replay)
        self.assertIn('<result tool="bash" error="false">\nok\n</result>', replay)
        self.assertTrue(replay.endswith("<assistant>\nagain\n</assistant>\n\nNew messages:\n\nand now"))

    def test_interrupted_turn_stays_in_the_side_chat(self):
        fake = FakeMuse(['hi', 'interrupt', 'ok'])
        session = self.session()
        with self.connect(fake):
            self.turn(session)
            chat = fake.sent[0]["session_id"]
            with self.assertRaises(KeyboardInterrupt):
                self.turn(session, "long task")
            self.assertIn(("/chat/cancel", {"session_id": chat}), fake.calls)
            # The server has "long task" and part of a reply after "hi".
            fake.history = [{"event_name": "message.user", "seq": 200, "payload": {}},
                            {"event_name": "message.assistant", "seq": 201, "payload": {}}]
            self.turn(session, "never mind")
        self.assertEqual((fake.sent[2]["session_id"], self.text(fake.sent[2])), (chat, "never mind"))

    def test_compaction_resends_the_protocol_and_images_are_attached(self):
        image = self.root / 'x.png'
        image.write_bytes(b'\x89PNG\r\n\x1a\nimage')
        compacting = {"event": "agent.status", "payload": {"activity_code": "compacting"}}
        fake = FakeMuse([{"text": f'<view_image path="{image}"/>', "extra": [compacting]}, 'red'])
        session = self.session("look")
        with self.connect(fake):
            self.turn(session)
        second = fake.sent[1]
        self.assertTrue(self.text(second).startswith(muse_chat.PROTOCOL))
        self.assertTrue(self.text(second).endswith(
            f'<result tool="view_image" error="false">\n{image} (image/png, 13 bytes)\n(attached as image 1)\n</result>'))
        self.assertEqual(second["items"][1], {"type": "image", "mime_type": "image/png", "filename": "image1.png",
                                              "data_base64": base64.b64encode(image.read_bytes()).decode()})
        self.assertNotIn(second["session_id"], muse_chat._reprime)

    def test_final_text_after_the_end_of_the_turn(self):
        fake = FakeMuse([{"text": "complete answer", "late": True}])
        session = self.session()
        with self.connect(fake):
            self.turn(session)
        self.assertEqual(session.messages[-1]["content"][1]["text"], "complete answer")
        self.assertIn("-- in 1,000 / out 10 |", self.stdout.__enter__().getvalue())

    def test_delete_removes_side_chats_no_other_turn_refers_to(self):
        ref = lambda chat, seq: {"role": "assistant", "content": [
            {"type": "muse_ref", "session_id": chat, "seq": seq, "text": "ok"}, {"type": "text", "text": "ok"}]}
        session = self.session()  # [1] go: side chat A
        session.messages.append(ref("A", 1))
        session.save()
        for text, chat in [("same chat", "A"), ("own chat", "C"), ("here", "B")]:
            session.move(session.path_ids[1])
            session.messages += [{"role": "user", "content": text}, ref(chat, 2)]
            session.save()
        muse_chat._heads.update(A=2, B=2, C=2)
        fake = FakeMuse([])
        with self.connect(fake), patch.object(cli, "ask", return_value="y") as asked:
            cli.slash_command("/delete 2", None, session)  # A is still turn 1's
            self.assertNotIn("side chat", asked.call_args[0][0])
            cli.slash_command("/delete 2", None, session)  # C is only its own
            self.assertIn("(2 messages, 1 Muse side chat)?", asked.call_args[0][0])
        self.assertEqual([c for c in fake.calls if c[0] == "/session/delete"],
                         [("/session/delete", {"session_id": "C", "method": "/api/session/delete"})])
        self.assertEqual(muse_chat._heads, {"A": 2, "B": 2})
        self.assertEqual(len(session.nodes), 4)
        # A failed deletion is reported; the turns are deleted all the same.
        session.move(session.path_ids[1])
        session.messages += [{"role": "user", "content": "more"}, ref("D", 3)]
        session.save()
        session.move(session.path_ids[1])
        fake.call = lambda *a, **k: (_ for _ in ()).throw(ApiError(500, "boom"))
        with self.connect(fake), patch.object(cli, "ask", return_value="y"):
            cli.slash_command("/delete 3", None, session)
        self.assertIn("could not delete Muse side chat D: API error 500: boom",
                      self.stdout.__enter__().getvalue())
        self.assertEqual(len(session.nodes), 4)

    def test_unclosed_bash_tag_is_sent_back_without_running(self):
        marker = self.root / "ran"
        bad = f'Writing it.\n<bash>\ntouch {marker}\n</atem>'
        fake = FakeMuse([bad, '<bash>\nprintf ok\n</bash>', 'done', 'after'])
        session = self.session()
        with self.connect(fake):
            self.turn(session)
        self.assertFalse(marker.exists())
        first, second, third = fake.sent
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertEqual(self.text(second), muse_chat.UNCLOSED_NOTE)
        self.assertEqual(self.text(third), '<result tool="bash" error="false">\nok\n</result>')
        reply = session.messages[1]["content"]
        self.assertEqual([b["type"] for b in reply], ["muse_ref", "text", "text"])
        self.assertEqual(reply[1]["text"], "Writing it.")
        self.assertIn("asking it to resend", self.stdout.__enter__().getvalue())
        # Replayed into a new side chat, the note stays between the replies.
        self.restart()
        fake.history = [{"event_name": "message.user", "seq": 999, "payload": {}}]
        with self.connect(fake):
            self.turn(session, "more")
        self.assertIn(f"</atem>\n</assistant>\n\n<user>\n{muse_chat.UNCLOSED_NOTE}\n</user>\n\n"
                      "<assistant>\n<bash>", self.text(fake.sent[3]))

    def test_unclosed_bash_tags_in_a_row_end_the_turn(self):
        fake = FakeMuse(['<bash>\nls\n</bsh>'] * 3 + ['next'])
        session = self.session()
        with self.connect(fake):
            self.turn(session)
        self.assertEqual(len(fake.sent), 1 + muse_chat.MAX_RESENDS)
        self.assertEqual(session.messages[-1]["role"], "assistant")
        self.assertIn("unclosed 3 times in a row", self.stdout.__enter__().getvalue())
        with self.connect(fake):
            self.turn(session, "try again")
        self.assertEqual(self.text(fake.sent[-1]), "try again")

    def test_unclosed(self):
        for raw, off in [("<bash>\nls\n</bash>", None),
                         ("say `<bash>` and `</bash>`", None),
                         ("no tags", None),
                         ("a\n<bash>\nls\n</atem>", 2),
                         ("<bash>\nls\n</bash>\n<bash timeout=\"5\">\nmake", 18),
                         ("x\n<bash>\nls\n</atem>\n<bash>\npwd\n</bash>", 2),
                         ("we use <bash> tags\n<bash>\nls", 19)]:
            self.assertEqual(muse_chat.unclosed(raw), off, raw)

    def test_parse_and_clean(self):
        raw = ('Checking.\n```\n<bash background="true" timeout="x">\nmake\n</bash>\n```\n'
               '<view_image path="a b.png"></view_image> [[hatch_widget:w-1]]')
        text, usage = muse_chat.clean(raw + "\n\n[usage] context_tokens=5 response_tokens=2 cost=unavailable")
        self.assertEqual(usage["context_tokens"], "5")
        blocks = muse_chat.parse(text, 7)
        self.assertEqual(blocks, [
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "muse-7-0", "name": "bash", "input": {"command": "make", "background": True}},
            {"type": "tool_use", "id": "muse-7-1", "name": "view_image", "input": {"path": "a b.png"}}])
        message = {"role": "assistant", "content": blocks}
        self.assertEqual(muse_chat.assistant_text(message),
                         'Checking.\n\n<bash background="true">\nmake\n</bash>\n\n<view_image path="a b.png"/>')

    def test_web_search_lets_muse_use_its_own_tools(self):
        system = [{"type": "text", "text": "s"}]
        self.assertNotIn(muse_chat.WEB_HELP, muse_chat.protocol(system))
        with patch.object(tools, 'WEB_SEARCH_ON', True):
            text = muse_chat.protocol(system)
        self.assertIn("do not use them unless the user asks you to. The exception is the web", text)

    def test_cli_and_model_check(self):
        fake = FakeMuse(['hello'])
        with patch('sys.argv', ['claude-light', '--provider', 'muse-chat', 'hi']), self.connect(fake):
            cli.main()
        saved = sessions.Session.load()
        self.assertEqual((saved.provider, saved.model), ('muse-chat', 'auto/auto-high'))
        with self.connect(FakeMuse([])):
            self.assertEqual(muse_chat.model_ids(), ['auto/auto-high'])
            for bad in ("other", "auto/auto"):  # unknown, and bare without effort
                with self.assertRaises(ApiError) as error:
                    muse_chat.check_model(bad)
                self.assertEqual(error.exception.code, 404)

    def test_cli_models(self):
        out = io.StringIO()
        with patch('sys.argv', ['claude-light', '--provider', 'muse-chat', '--models']), \
                self.connect(FakeMuse([])), contextlib.redirect_stdout(out):
            cli.main()
        self.assertEqual(out.getvalue().splitlines(), ['auto/auto-high'])

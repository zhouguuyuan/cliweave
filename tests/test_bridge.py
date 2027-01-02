"""Bridge history continuation, image conversion, and lost-session boundaries without real model requests."""
import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest

from cliweave.bridge import ClaudeBridgeSession, _mcp_content, importable_history


def test_compact_history_preserves_tool_order_and_text():
    from cliweave.rpc_bridge import history_prompt

    messages = [{"role": "assistant", "content": [{"type": "tool_use", "id": "call", "input": {"q": "a, b: c"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call", "content": "中文  \n🚀"}]}]
    body = {"messages": messages, "tool_choice": {"type": "none"}, "system": "原文", "max_tokens": 2048}
    prompt = history_prompt(body)
    expected = {"system": "原文", "messages": messages, "tool_choice": {"type": "none"}, "max_output_tokens_hint": 2048}
    assert json.loads(prompt) == expected
    assert len(prompt.encode()) < len(json.dumps(expected, ensure_ascii=False).encode())


def test_history_prompt_ignores_foreign_thinking_blocks():
    from cliweave.rpc_bridge import history_prompt

    messages = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "private", "signature": "signed"},
            {"type": "redacted_thinking", "data": "cipher"},
            {"type": "text", "text": "working"},
            {"type": "tool_use", "id": "call", "name": "probe", "input": {"q": 1}},
        ]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call", "content": "done"}]},
    ]
    prompt = json.loads(history_prompt({"messages": messages}))
    assert [b["type"] for b in prompt["messages"][1]["content"]] == ["text", "tool_use"]
    assert prompt["messages"][0] == messages[0] and prompt["messages"][2]["content"] == messages[2]["content"]
    assert "private" not in json.dumps(prompt) and "cipher" not in json.dumps(prompt)


def test_history_prompt_still_rejects_unsupported_blocks():
    from cliweave.rpc_bridge import history_prompt

    with pytest.raises(ValueError, match="text, thinking, and client tool history"):
        history_prompt({"messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}]})


@pytest.mark.parametrize('kind,keys', [('none', []), ('tool', ['cw_Lookup_47']),
    ('auto', sorted(f'cw_Lookup_{i}' for i in range(48)))])
def test_model_mapping_filters_tools_before_adapting_without_renumbering(kind, keys):
    adapted = []
    tools = [{'name': f'Lookup_{i}', 'input_schema': {'type': 'object'}} for i in range(48)]
    session = ClaudeBridgeSession(SimpleNamespace(model='fixture'), tool_adapter=lambda t: adapted.append(t) or t)
    choice = {'type': kind, 'name': 'Lookup_47'} if kind == 'tool' else {'type': kind}
    session._configure_tools({'tools': tools, 'tool_choice': choice})
    assert session.tools == tools and session.choice == choice
    assert list(session._names) == keys
    assert adapted == list(session._names.values())
    assert {k: v['name'] for k, v in session._names.items()} == {key: key.removeprefix("cw_") for key in keys}


@pytest.mark.parametrize('role,block', [
    ('user', {'type': 'image'}),
    ('user', {'type': 'image', 'source': {'type': 'url', 'url': 'https://example.invalid/a.png'}}),
    ('user', {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'bad!'}}),
    ('user', {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/svg+xml', 'data': 'YQ=='}}),
    ('assistant', {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'YQ=='}}),
    ('user', {'type': 'tool_result', 'content': [{'type': 'image'}]}),
    ('user', {'type': 'tool_result', 'content': [{'type': 'image', 'source': {'type': 'url', 'url': 'file:///x'}}]}),
    ('user', {'type': 'tool_result', 'content': [{'type': 'document'}]}),
    ('user', {'type': 'tool_result', 'content': [{'type': 'tool_result'}]}),
    ('assistant', {'type': 'tool_result', 'content': [{'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'YQ=='}}]}),
    ('user', {'type': 'document'}), ('user', {'type': 'video'}), ('user', {'type': 'audio'}),
])
def test_invalid_native_media_fails_before_session_preparation(role, block):
    host = SimpleNamespace(prepare_session=pytest.fail, session_status=pytest.fail)
    session = ClaudeBridgeSession(SimpleNamespace(model='fixture'), connection=host)
    result = asyncio.run(session.start({'messages': [{'role': role, 'content': [block]}]}))
    assert result['error']['code'] == 'unsupported_native_content'
    assert not session.runner_started()


def test_claude_preserves_tool_image_history_and_attachment_order():
    from cliweave.bridge import _claude_input

    images = [{'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': data}}
              for data in ('YQ==', 'Yg==', 'Yw==')]
    call = {'type': 'tool_use', 'id': 'r', 'name': 'read', 'input': {'type': 'image', 'path': 'x'}}
    result = {'type': 'tool_result', 'tool_use_id': 'r', 'is_error': False,
              'content': [{'type': 'text', 'text': 'file'}, images[1]]}
    body = {'messages': [{'role': 'user', 'content': [images[0]]}, {'role': 'assistant', 'content': [call]},
                         {'role': 'user', 'content': [result]}, {'role': 'assistant', 'content': 'done'},
                         {'role': 'user', 'content': [images[2]]}]}
    original = json.dumps(body)
    raw, structured = _claude_input(body)
    assert structured and json.dumps(body) == original
    blocks = json.loads(raw)['message']['content']
    assert blocks[:-1] == images
    messages = json.loads(blocks[-1]['text'])['messages']
    assert messages[1]['content'] == [call]
    assert messages[2]['content'] == [{**result, 'content': [result['content'][0], {'type': 'image', 'attachment': 2}]}]
    assert messages[-1]['content'] == [{'type': 'image', 'attachment': 3}]
    assert not any(image['source']['data'] in blocks[-1]['text'] for image in images)


def test_history_cache_is_append_stable_and_preserves_exact_caller_json(monkeypatch):
    from cliweave import bridge

    body = {'messages': [{'role': 'user', 'content': 'first'},
                         {'role': 'assistant', 'content': [{'type': 'thinking', 'thinking': 'hidden'},
                                                           {'type': 'text', 'text': 'answer'}]},
                         {'role': 'user', 'content': '长文本\\n"' * 3000}], 'tool_choice': {'type': 'none'}}

    def chunks():
        plain, structured = bridge._claude_input(body)
        assert not structured
        cached, structured = bridge._claude_input(body, history_cache=True)
        assert structured
        blocks = json.loads(cached)['message']['content']
        assert ''.join(b['text'] for b in blocks).encode() == plain
        assert [b['cache_control'] for b in blocks if 'cache_control' in b] == [{'type': 'ephemeral'}]
        return [b['text'] for b in blocks]

    earlier = chunks()
    assert len(earlier) == 3
    body['messages'].extend([{'role': 'assistant', 'content': 'ok'}, {'role': 'user', 'content': 'more' * 3000}])
    assert chunks()[:-2] == earlier[:-1]
    body['messages'][0]['content'] = 'changed'
    assert chunks()[0] != earlier[0]
    plain = bridge._claude_input(body)
    monkeypatch.setattr(bridge, 'LIMIT', len(plain[0]))
    assert bridge._claude_input(body, history_cache=True) == plain


def test_image_turn_limit_includes_history_and_framing(monkeypatch):
    from cliweave import bridge

    image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/webp', 'data': 'YQ=='}}
    body = {'messages': [{'role': 'user', 'content': [image]}]}
    raw, structured = bridge._claude_input(body)
    assert structured
    monkeypatch.setattr(bridge, 'LIMIT', len(raw))
    assert bridge._claude_input(body)[0] == raw
    assert bridge._claude_input(body, history_cache=True) == (raw, True)
    body['messages'].append({'role': 'user', 'content': 'What is shown?'})
    with pytest.raises(ValueError, match='exceeds'):
        bridge._claude_input(body)


@pytest.mark.parametrize('with_images', [False, True])
@pytest.mark.parametrize('kind', ['none', 'tool'])
def test_native_start_exposes_only_effective_mapping(kind, with_images, tmp_path, monkeypatch):
    # An explicit native cache opt-out still wins over the server's history optimization.
    monkeypatch.setenv('CLIWEAVE_CLAUDE_HISTORY_CACHE', '5m')
    monkeypatch.setenv('DISABLE_PROMPT_CACHING', '1')

    async def run():
        source = '''import json,os,sys
from pathlib import Path
args=sys.argv[1:]
raw=sys.stdin.read()
if '--input-format' in args:
    assert raw.endswith(chr(10)) and raw.count(chr(10)) == 1
Path('capture.json').write_text(json.dumps([args,Path(args[args.index('--system-prompt-file')+1]).read_text(),json.loads(raw)]))
Path('env.txt').write_text(os.environ.get('CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', 'unset'))
print(json.dumps({'type':'result','subtype':'success','is_error':False}))'''
        native = SimpleNamespace(cwd=tmp_path, environment=dict(os.environ), settings={}, command=lambda *args: [sys.executable, '-c', source, *args])
        host = SimpleNamespace(prepare_session=lambda *args: native, session_status=lambda session: ({}, 0))
        session = ClaudeBridgeSession(SimpleNamespace(model='fixture'), connection=host, timeout=3)
        tools = [{'name': name, 'input_schema': {}} for name in ['Unused', 'Selected']]
        choice = {'type': 'none'} if kind == 'none' else {'type': 'tool', 'name': 'Selected'}
        try:
            messages = [{'role': 'user', 'content': '测试'}, {'role': 'assistant', 'content': [
                {'type': 'thinking', 'signature': 'secret'}, {'type': 'redacted_thinking', 'data': 'hidden'},
                {'type': 'text', 'text': 'visible'}]}]
            images = [{'type': 'image', 'source': {'type': 'base64', 'media_type': mime, 'data': data}}
                      for mime, data in [('image/jpeg', '/9j/2Q=='), ('image/png', 'iVBORw0KGgo=')]]
            if with_images:
                messages.append({'role': 'user', 'content': [images[0], {'type': 'text', 'text': '比较\n两图'}, images[1]]})
            original = json.dumps(messages)
            await session.start({'messages': messages, 'tools': tools, 'tool_choice': choice})
            args, system, prompt = json.loads((tmp_path / 'capture.json').read_text())
            assert json.dumps(messages) == original
            if with_images:
                assert args[args.index('--input-format') + 1] == 'stream-json'
                assert prompt['type'] == 'user' and prompt['message']['role'] == 'user'
                blocks = prompt['message']['content']
                assert blocks[:-1] == images and blocks[-1]['type'] == 'text'
                assert all(i['source']['data'] not in blocks[-1]['text'] + system + str(args) for i in images)
                prompt = json.loads(blocks[-1]['text'])
                assert prompt['messages'][-1]['content'] == [
                    {'type': 'image', 'attachment': 1}, {'type': 'text', 'text': '比较\n两图'},
                    {'type': 'image', 'attachment': 2}]
            else:
                assert '--input-format' not in args
            assert prompt['tool_choice'] == choice
            assert 'never replay' in system and 'Never claim' in system
            assert prompt['messages'][1]['content'] == [{'type': 'text', 'text': 'visible'}]
            assert len(messages[1]['content']) == 3
            assert '--strict-mcp-config' in args and args[args.index('--tools')+1] == ''
            assert native.settings == {'disableAllHooks': True}
            assert (tmp_path / 'env.txt').read_text() == '1' and 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC' not in native.environment
            servers = json.loads(args[args.index('--mcp-config')+1])['mcpServers']
            assert 'Unused' not in system
            if kind == 'none':
                assert not servers and session._server is None and '--allowedTools' not in args
                assert 'Selected' not in system
            else:
                assert list(servers) == ['cliweave'] and 'mcp__cliweave__' in system
                assert 'Tool mappings' not in system
                assert args[args.index('--allowedTools')+1] == 'mcp__cliweave__cw_Selected'
        finally:
            await session.close()
    asyncio.run(run())


def test_mixed_user_message_is_preserved_in_tool_continuation():
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="claude-opus-5-6"))
        session.continuation({"messages": [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "call"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call", "content": "Result"},
                                           {"type": "text", "text": "New reminder in the same message"}]},
            {"role": "user", "content": "Follow-up context"}]})
        future = asyncio.get_running_loop().create_future()
        session._waiters["call"] = future
        await session.send({"id": "call", "content": [{"type": "text", "text": "Result"}]})
        result = await future
        text = json.dumps(result, ensure_ascii=False)
        assert "New reminder in the same message" in text and "Follow-up context" in text
        assert "tool_result" not in result["content"][1]["text"]
        assert not session._continuation
        await session.close()
    asyncio.run(run())


def test_anthropic_tool_image_is_converted_to_real_mcp_image():
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "c3ludGhldGlj"}}
    assert _mcp_content([image]) == [{"type": "image", "mimeType": "image/png", "data": "c3ludGhldGlj"}]
    with pytest.raises(ValueError):
        _mcp_content([{"type": "image", "source": {"type": "url", "url": "https://example.invalid/image"}}])
    assert "tool_reference" in _mcp_content([{"type": "tool_reference", "tool_name": "Read"}])[0]["text"]


@pytest.mark.parametrize("call_id,expected", [("external_completed", True), ("toolu_cw_lost", False)])
def test_import_does_not_restart_lost_native_tools(call_id, expected):
    result = {"type": "tool_result", "tool_use_id": call_id}
    body = {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": call_id}]}]}
    assert importable_history(body, [result]) is expected
    assert not importable_history(body, [{**result, "tool_use_id": "other"}])


def test_schema_external_ref_never_fetches_or_hands_out_tool(monkeypatch):
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="claude-opus-5-6"))
        session._names = {"t0": {"name": "Read", "input_schema": {"$ref": "https://example.invalid/schema"}}}
        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("Schema must not access the network"))
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps({"id": 1, "method": "tools/call", "params": {"name": "t0", "arguments": {}}}).encode() + b"\n")
        reader.feed_eof()
        output = []
        async def noop():
            pass
        writer = SimpleNamespace(write=output.append, drain=noop, close=lambda: None, wait_closed=noop)
        await asyncio.create_task(session._rpc(reader, writer))
        assert "error" in json.loads(output[0]) and not session._waiters and session._queue.empty()
        await session.close()
    asyncio.run(run())


def test_message_start_cache_usage_survives_missing_terminal_usage():
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"), timeout=3)
        source = ('import json; print(json.dumps({"type":"stream_event","event":{"type":"message_start",'
                  '"message":{"model":"native","usage":{"input_tokens":11,"cache_read_input_tokens":7,'
                  '"cache_creation_input_tokens":3}}}}),flush=True); '
                  'print(json.dumps({"type":"result","subtype":"success","is_error":False}),flush=True)')
        session.process = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", source,
            stdout=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            await session._pump()
            event = session._queue.get_nowait()
            assert event["type"] == "done" and event["usage"] == {
                "input_tokens": 11, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 3}
        finally:
            await session.close()
    asyncio.run(run())


@pytest.mark.parametrize("total", [True, False])
def test_tool_calls_share_one_message_and_terminal_usage_is_incremental(total):
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"))
        session._configure_tools({"tools": [{"name": "Read", "input_schema": {"type": "object"}}]})
        first = {"input_tokens": 11, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 3, "output_tokens": 5}
        last = {"input_tokens": 2, "cache_read_input_tokens": 18, "cache_creation_input_tokens": 0, "output_tokens": 4}
        stdout = asyncio.StreamReader()

        async def noop():
            pass

        session.process = SimpleNamespace(stdout=stdout, returncode=0, wait=noop)
        def emit(**row):
            stdout.feed_data((json.dumps(row) + "\n").encode())

        def message(usage):
            emit(type="stream_event", event={"type": "message_start", "message": {"usage": {**usage, "output_tokens": 1}}})
            emit(type="stream_event", event={"type": "message_delta", "usage": {"output_tokens": usage["output_tokens"]}})

        message(first)
        pump = asyncio.create_task(session._pump())
        await asyncio.sleep(0)
        for expected in (first, None):
            reader = asyncio.StreamReader()
            reader.feed_data(b'{"id":1,"method":"tools/call","params":{"name":"cw_Read","arguments":{}}}\n')
            output = []
            writer = SimpleNamespace(write=output.append, drain=noop, close=lambda: None, wait_closed=noop)
            task = asyncio.create_task(session._rpc(reader, writer))
            event = await asyncio.wait_for(session._queue.get(), 2)
            await session.send({"id": event["id"], "content": [{"type": "text", "text": "ok"}]})
            await task
            assert event["type"] == "tool" and event["usage"] == expected
            assert json.loads(output[0])["result"]["content"][0]["text"] == "ok"
        message(last)
        emit(type="result", subtype="success", is_error=False, usage={k: first[k] + last[k] for k in first} if total else None)
        stdout.feed_eof()
        await pump
        done = session._queue.get_nowait()
        assert done["type"] == "done" and done["usage"] == last
        session.process = None
        await session.close()
    asyncio.run(run())


def test_successful_result_can_wait_longer_than_five_seconds_for_real_exit():
    async def run():
        session = ClaudeBridgeSession(SimpleNamespace(model="synthetic"), timeout=8)
        source = ('import json,time; print(json.dumps({"type":"result","subtype":"success","is_error":False}),flush=True); '
                  'time.sleep(5.2)')
        session.process = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", source,
            stdout=asyncio.subprocess.PIPE, start_new_session=True)
        try:
            await session._pump()
            event = session._queue.get_nowait()
            assert event["type"] == "done", event
            assert session.completed(event) and session.process.returncode == 0
        finally:
            await session.close()
    asyncio.run(run())


def test_success_requires_real_process_and_success_event():
    session = ClaudeBridgeSession(SimpleNamespace(model="claude-opus-5-6"))
    event = {"type": "done", "status": "success", "native_exit_code": 0}
    assert not session.completed(event)
    session.process = SimpleNamespace(returncode=1)
    assert not session.completed(event)
    session.process.returncode = 0
    assert session.completed(event)
    session._failed = True
    assert not session.completed(event)

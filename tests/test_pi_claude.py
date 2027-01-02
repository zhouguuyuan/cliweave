"""Opt-in: installed Pi → local Messages server → installed Claude Code → loopback fixture."""
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager

import pytest

from cliweave import native, server
from cliweave.accounts import Store

pytestmark = pytest.mark.skipif(os.getenv('CLIWEAVE_TEST_PI_CLAUDE') != '1', reason='requires Pi and Claude Code')


@contextmanager
def listening(app):
    import uvicorn

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        runner = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False, loop='asyncio'))
        thread = threading.Thread(target=runner.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not runner.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            yield f'http://127.0.0.1:{sock.getsockname()[1]}'
        finally:
            runner.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


def reply(model, read):
    # A single read call, then final text. No user-controlled path or tool name.
    block = {'type': 'tool_use', 'id': 'toolu_picture', 'name': 'mcp__cliweave__cw_read', 'input': {}} if read else {
        'type': 'text', 'text': ''}
    delta = {'type': 'input_json_delta', 'partial_json': '{"path":"pixel.png"}'} if read else {
        'type': 'text_delta', 'text': 'fixture 完成'}
    events = [
        {'type': 'message_start', 'message': {'type': 'message', 'id': 'msg_' + uuid.uuid4().hex, 'role': 'assistant',
            'model': model, 'content': [], 'stop_reason': None, 'usage': {
                'input_tokens': 17, 'output_tokens': 1, 'cache_creation_input_tokens': 13 if read else 9,
                'cache_creation': {'ephemeral_5m_input_tokens': 2, 'ephemeral_1h_input_tokens': 11 if read else 7}}}},
        {'type': 'content_block_start', 'index': 0, 'content_block': block},
        {'type': 'content_block_delta', 'index': 0, 'delta': delta}, {'type': 'content_block_stop', 'index': 0},
        {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use' if read else 'end_turn', 'stop_sequence': None},
         'usage': {'output_tokens': 5, 'output_tokens_details': {'thinking_tokens': 2}}}, {'type': 'message_stop'},
    ]
    return ''.join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


@pytest.mark.parametrize('history_cache', [False, True])
def test_pi_reads_image_and_continues_with_real_clis(tmp_path, monkeypatch, history_cache):
    from fastapi import FastAPI, Request, Response

    assert shutil.which('pi') and shutil.which('claude')
    if history_cache:
        monkeypatch.setenv('CLIWEAVE_CLAUDE_HISTORY_CACHE', '5m')
    else:
        monkeypatch.delenv('CLIWEAVE_CLAUDE_HISTORY_CACHE', raising=False)
    home = tmp_path / 'home'
    (home / '.claude').mkdir(parents=True)
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'pixel.png').write_bytes(base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='))
    env = {'HOME': str(home), 'PATH': os.environ['PATH'], 'PI_CODING_AGENT_DIR': str(home / 'pi'), 'PI_OFFLINE': '1',
           'CLAUDE_CODE_PROMPT_CACHE_TTL': '1h'}
    store = Store(tmp_path / 'state')
    store.add_account('fixture', 'claude', str(home / '.claude'))
    store.route('claude-official', 'fixture', 'claude-opus-5-6')
    app = server.create_app(store=store, api_key=store.key('client'), management_key=store.key('management'), timeout=20)
    upstream = FastAPI()
    requests = []

    @upstream.post('/v1/messages')
    async def messages(request: Request):
        body = await request.json()
        requests.append(body)
        return Response(reply(body['model'], len(requests) == 1), media_type='text/event-stream')

    with listening(upstream) as url, listening(app) as gateway:
        # Synthetic connection only: no native user profile, subscription, proxy or real provider URL.
        def prepare(channel, cwd, model):
            binding = {'ANTHROPIC_BASE_URL': url, 'ANTHROPIC_API_KEY': 'fixture-only'}
            settings = {'env': binding, 'claudeMdExcludes': ['**/CLAUDE.md', '**/CLAUDE.local.md', '**/.claude/rules/**']}
            return native.SuperSession(channel, cwd, model, shutil.which('claude'), settings, {**env, **binding})

        monkeypatch.setattr(native, 'prepare_session', prepare)
        monkeypatch.setattr(native, 'session_status', lambda session: ({}, 0))
        command = [sys.executable, '-m', 'cliweave', 'front', '--client', 'pi', '--home', str(store.home),
                   '--cwd', str(project), '--model', 'claude-official', '--url', gateway, '--print']

        def ask(prompt, *args):
            proc = subprocess.run([*command, *args, '--prompt', prompt], stdin=subprocess.DEVNULL, env=env,
                                  capture_output=True, timeout=40)
            events = [json.loads(line) for line in proc.stdout.split(b'\n') if line]
            answers = [e['message'] for e in events if e['type'] == 'message_end' and e['message']['role'] == 'assistant']
            assert proc.returncode == 0 and answers and answers[-1]['stopReason'] == 'stop', (
                proc.returncode, proc.stderr[-300:], [a.get('errorMessage', '')[:300] for a in answers])
            assert answers[-1]['content'][-1]['text'] == 'fixture 完成'
            for answer in answers:
                usage = answer['usage']
                written = 13 if answer['stopReason'] == 'toolUse' else 9
                assert usage['cacheWrite'] == written
                assert usage['cacheWrite1h'] == written - 2
                assert usage['reasoning'] == 2
                assert usage['totalTokens'] == 17 + written + 5
            return events

        first = ask('Read pixel.png once')
        assert [(e['toolName'], e['isError']) for e in first if e['type'] == 'tool_execution_end'] == [('read', False)]
        assert len(requests) == 2
        result = next(b for b in requests[1]['messages'][-1]['content'] if b['type'] == 'tool_result')
        assert any(b['type'] == 'image' for b in result['content'])
        second = ask('Explain the earlier image\n' + 'context ' * 1200, '--session-id', first[0]['id'])
        assert not any(e['type'] == 'tool_execution_start' for e in second)
        assert len(requests) == 3
        # Claude Code can append a system environment message after the last user message.
        blocks = next(m['content'] for m in reversed(requests[-1]['messages']) if m['role'] == 'user')
        assert sum(b['type'] == 'image' for b in blocks) == 1
        assert any('"attachment":1' in b.get('text', '') and 'Explain the earlier image' in b['text'] for b in blocks)
        assert requests[0]['system'][-1] == requests[2]['system'][-1]
        if not history_cache:
            assert not any('cache_control' in b for b in blocks)
            return
        ask('Continue after the long history', '--session-id', first[0]['id'])
        assert len(requests) == 4
        follow = next(m['content'] for m in requests[-1]['messages'] if m['role'] == 'user')
        checkpoint, = [i for i, b in enumerate(blocks) if 'cache_control' in b]
        assert 'Explain the earlier image' in blocks[checkpoint]['text']
        assert blocks[:checkpoint + 1] == follow[:checkpoint + 1]
        assert any('Continue after the long history' in b.get('text', '') for b in follow[checkpoint + 1:])
        for request in requests:
            native_blocks = [*request['system'], *request['tools'], *(b for m in request['messages']
                             if isinstance(m['content'], list) for b in m['content'])]
            controls = [b['cache_control'] for b in native_blocks if 'cache_control' in b]
            assert len(controls) <= 4
            assert all(c.get('ttl', '5m') == '5m' for c in controls)

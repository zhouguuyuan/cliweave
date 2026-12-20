"""Exercise tool handoffs across wire formats, not only same-protocol round trips."""
import asyncio
import json
from itertools import permutations

import pytest
from test_interoperability import endpoint, request_body
from test_server import FakeSession, client

from cliweave.protocols import ProtocolError, normalize

pytest_plugins = ('test_interoperability',)


def follow(protocol, call_id):
    body = request_body(protocol, 'codex', tools=True)
    args = {'path': 'file'}
    if protocol == 'messages':
        body['messages'] += [
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': call_id, 'name': 'Read', 'input': args}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call_id, 'content': 'approved'}]}]
    elif protocol == 'responses':
        body['input'] += [
            {'type': 'function_call', 'id': 'fc_item_not_call_id', 'call_id': call_id, 'name': 'Read', 'arguments': json.dumps(args)},
            {'type': 'function_call_output', 'call_id': call_id, 'status': 'completed', 'output': 'approved'}]
    else:
        body['messages'] += [
            {'role': 'assistant', 'content': None, 'tool_calls': [{'type': 'function', 'id': call_id,
                'function': {'name': 'Read', 'arguments': json.dumps(args)}}]},
            {'role': 'tool', 'tool_call_id': call_id, 'content': 'approved'}]
    return body


@pytest.mark.parametrize('source,dest', list(permutations(('messages', 'responses', 'chat'), 2)))
@pytest.mark.parametrize('stream', [False, True])
def test_live_handoff_preserves_process_and_omitted_limit(gateway, source, dest, stream):
    app, store = gateway
    FakeSession.mode = 'tool'

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client-secret', 'x-session-id': 'same'}) as c:
            body = request_body(source, 'codex', tools=True)
            body[{'messages': 'max_tokens', 'responses': 'max_output_tokens', 'chat': 'max_completion_tokens'}[source]] = 64
            first = (await c.post(endpoint(source), json=body)).json()
            if source == 'messages':
                call_id = first['content'][0]['id']
            elif source == 'responses':
                call_id = first['output'][0]['call_id']
            else:
                call_id = first['choices'][0]['message']['tool_calls'][0]['id']
            session = FakeSession.instances[0]
            next_body = {**follow(dest, call_id), 'stream': stream}
            changed = await c.post(endpoint(dest), json={**next_body, 'max_tokens': 32})
            assert changed.status_code == 400 and changed.json()['error']['type'] == 'continuation_control_changed'
            assert not session.sent and not session.closed
            answer = await c.post(endpoint(dest), json=next_body)
            assert answer.status_code == 200 and 'Results received' in answer.text, answer.text
            assert len(FakeSession.instances) == 1 and session.closed
            assert session.continued['max_tokens'] == 64
            assert session.sent == [{'id': call_id, 'content': [{'type': 'text', 'text': 'approved'}], 'is_error': False}]
            assert not app.state.sessions and sum(r['uses'] for r in store.routes()) == 1
    asyncio.run(run())


@pytest.mark.parametrize('change', ['in_progress', 'incomplete', 'missing_output', 'partial_batch'])
def test_unfinished_outputs_never_consume_a_live_call(gateway, change):
    app, _ = gateway
    FakeSession.mode = 'tool'

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client-secret'}) as c:
            first = await c.post('/v1/responses', json=request_body('responses', 'codex', tools=True))
            call_id = first.json()['output'][0]['call_id']
            session = FakeSession.instances[0]
            body = follow('responses', call_id)
            if change == 'partial_batch':
                body['input'].insert(-1, {**body['input'][-2], 'id': 'fc_2', 'call_id': 'other'})
            elif change == 'missing_output':
                del body['input'][-1]['output']
            else:
                body['input'][-1]['status'] = change
            bad = await c.post('/v1/responses', json=body)
            assert bad.status_code == (409 if change == 'partial_batch' else 400), bad.text
            assert not session.sent and not session.closed and session.pending == {call_id}
            good = await c.post('/v1/responses', json=follow('responses', call_id))
            assert good.status_code == 200 and len(session.sent) == 1
    asyncio.run(run())


@pytest.mark.parametrize('dest', ['messages', 'responses', 'chat'])
def test_changed_call_cannot_consume_or_replace_waiter(gateway, dest):
    app, store = gateway
    FakeSession.mode = 'tool'

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client-secret'}) as c:
            first = await c.post('/v1/responses', json={**request_body('responses', 'codex', tools=True), 'max_output_tokens': 64})
            call_id = first.json()['output'][0]['call_id']
            session, = FakeSession.instances
            timer = session.timer
            for change in ('name', 'arguments', 'catalog'):
                body = follow(dest, call_id)
                name = 'Write' if change == 'name' else 'Read'
                args = {'path': 'file' if change == 'name' else 'other'}
                if dest == 'messages':
                    body['messages'][-2]['content'][0].update(name=name, input=args)
                elif dest == 'responses':
                    body['input'][-2].update(name=name, arguments=json.dumps(args))
                else:
                    body['messages'][-2]['tool_calls'][0]['function'].update(name=name, arguments=json.dumps(args))
                if change == 'catalog':
                    body['tools'] = []
                bad = await c.post(endpoint(dest), json=body)
                assert bad.status_code == 409 and bad.json()['error']['type'] == 'invalid_tool_result'
                assert session.timer is timer and not timer.cancelled() and not session.lock.locked()
                assert not session.sent and not session.closed and session.pending == {call_id}
            assert len(FakeSession.instances) == 1 and sum(r['uses'] for r in store.routes()) == 1
            good = await c.post(endpoint(dest), json=follow(dest, call_id))
            assert good.status_code == 200 and len(session.sent) == 1 and session.closed
    asyncio.run(run())


@pytest.mark.parametrize('custom', [False, True])
def test_id_only_result_matches_original_wire_identity(gateway, monkeypatch, custom):
    app, _ = gateway
    FakeSession.mode = 'tool'
    start = FakeSession.start

    async def namespaced(self, body):
        ready = await start(self, body)
        call = self.queue.get_nowait()
        self.queue.put_nowait({**call, 'name': 'files/read', 'input': {'input': 'raw'} if custom else {'path': 'file'}})
        return ready

    monkeypatch.setattr(FakeSession, 'start', namespaced)

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client-secret'}) as c:
            tool = {'type': 'custom' if custom else 'function', 'name': 'read'}
            tools = [{'type': 'namespace', 'name': 'files', 'tools': [tool]}]
            first = await c.post('/v1/responses', json={'model': 'codex', 'input': 'read', 'tools': tools})
            call, = first.json()['output']
            session, = FakeSession.instances
            result = {'call_id': call['call_id'], 'type': call['type'] + '_output', 'output': ''}
            body = {'model': 'codex', 'tools': tools}
            for items in ([{**result, 'type': 'function_call_output' if custom else 'custom_tool_call_output'}],
                          [{**result, 'name': 'write'}], [{**result, 'namespace': 'wrong'}],
                          [{**call, 'name': 'files/read', 'namespace': None}, result]):
                bad = await c.post('/v1/responses', json={**body, 'input': items, 'stream': True})
                assert bad.status_code == 409 and not session.sent and not session.closed
            if not custom:
                result.update(name='read', namespace='files')
            good = await c.post('/v1/responses', json={**body, 'input': [result]})
            assert good.status_code == 200 and len(session.sent) == 1
    asyncio.run(run())


@pytest.mark.parametrize('path', ['recovery', 'snapshot', 'earlier'])
def test_imported_results_match_calls_before_routing(gateway, path):
    app, store = gateway
    first = {'type': 'function_call', 'call_id': 'a', 'name': 'read', 'namespace': 'files', 'arguments': '{}'}
    second = {'type': 'custom_tool_call', 'call_id': 'b', 'name': 'patch', 'namespace': 'files', 'input': 'raw'}
    read = {'type': 'function_call_output', 'call_id': 'a', 'name': 'read', 'namespace': 'files', 'output': 'ok'}
    patch = {'type': 'custom_tool_call_output', 'call_id': 'b', 'output': ''}
    tail = {'recovery': [], 'snapshot': [{'role': 'user', 'content': 'new question'}],
            'earlier': [{'role': 'assistant', 'content': 'done'}, {'role': 'user', 'content': 'next'}]}[path]

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client-secret'}) as c:
            async def post(outputs, stream=False):
                items = [{'role': 'user', 'content': 'task'}, first, second, *outputs, *tail]
                return await c.post('/v1/responses', json={'model': 'codex', 'input': items, 'store': True, 'stream': stream})

            for outputs in ([{**patch, 'type': 'function_call_output'}, read],
                            [patch, {**read, 'type': 'custom_tool_call_output'}],
                            [patch, {**read, 'name': 'files/read'}], [patch, {**read, 'namespace': 'wrong'}]):
                bad = await post(outputs, stream=True)
                assert bad.status_code == 409 and bad.json()['error']['type'] == 'invalid_tool_result', bad.text[:160]
            assert not FakeSession.instances and not app.state.response_history.entries
            assert sum(r['uses'] for r in store.routes()) == 0
            good = await post([patch, read])
            assert good.status_code == 200 and good.json()['store'], good.text
            session, = FakeSession.instances
            assert session.closed and not session.sent
            blocks = session.started['messages'][2]['content']
            assert [b['tool_use_id'] for b in blocks] == ['b', 'a']
    asyncio.run(run())


def test_responses_import_visible_history_only(gateway):
    app, _ = gateway

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client-secret'}) as c:
            body = follow('responses', 'external')
            body['store'] = True
            body['input'].insert(1, {'type': 'reasoning', 'id': 'rs_private', 'encrypted_content': 'opaque-secret',
                'content': [{'type': 'reasoning_text', 'text': 'internal-secret'}],
                'summary': [{'type': 'summary_text', 'text': 'visible summary'}]})
            answer = await c.post('/v1/responses', json=body)
            assert answer.status_code == 200, answer.text
            saved = app.state.response_history.expand({'previous_response_id': answer.json()['id'], 'input': 'next'}, None)
            for data in (saved, FakeSession.instances[0].started):
                text = json.dumps(data)
                assert 'visible summary' in text and 'secret' not in text and 'rs_private' not in text
            blocks = FakeSession.instances[0].started['messages'][1]['content']
            assert [b['type'] for b in blocks] == ['text', 'tool_use']
            assert blocks[-1]['id'] == 'external'
    asyncio.run(run())


def test_hidden_item_is_not_a_user_request():
    with pytest.raises(ProtocolError):
        normalize({'model': 'm', 'input': [{'type': 'reasoning', 'summary': [], 'encrypted_content': 'opaque'}]}, 'responses')


@pytest.mark.parametrize('effort,expected', [('minimal', 'codex'), ('high', 'claude')])
def test_pool_skips_incompatible_native_controls_before_accounting(gateway, effort, expected):
    app, store = gateway
    for provider in ('agy', 'claude', 'codex'):
        store.route('pool', provider, 'fixture')

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client-secret'}) as c:
            body = {**follow('responses', 'external'), 'model': 'pool', 'reasoning': {'effort': effort}}
            answer = await c.post('/v1/responses', json=body)
            assert answer.status_code == 200 and answer.headers['x-cliweave-account'] == expected
            assert FakeSession.instances[0].started['output_config']['effort'] == effort
            rejected = await c.post('/v1/responses', json={**body, 'model': 'agy'})
            assert rejected.status_code == 400 and rejected.json()['error']['type'] == 'unsupported_request_option'
            assert [r['account_id'] for r in store.routes() if r['uses']] == [expected]
            assert len(FakeSession.instances) == 1
    asyncio.run(run())

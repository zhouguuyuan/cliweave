"""Synthetic Codex/ACP protocol tests using actual subprocesses without consuming model quota."""
import asyncio
import os
import sys
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from cliweave.agy_bridge import AgyBridgeSession
from cliweave.codex_bridge import CodexBridgeSession

SCRIPT = r'''
import json,sys,socket,threading
provider,mode=sys.argv[1:3]
session_id='session-fixture'
relay=None
prompt_id=None
lock=threading.Lock()
def send(row):
 with lock: print(json.dumps(row),flush=True)
def reply(i,r): send({'jsonrpc':'2.0','id':i,'result':r})
def done():
 if provider=='codex':
  send({'method':'item/agentMessage/delta','params':{'delta':'Done'}})
  send({'method':'turn/completed','params':{'turn':{'status':'failed' if mode=='failure' else 'completed'}}})
 else:
  send({'method':'session/update','params':{'sessionId':session_id,'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'Done'}}}})
  reply(prompt_id,{'stopReason':'cancelled' if mode=='failure' else 'end_turn'})
def relay_call():
 c=socket.socket(socket.AF_UNIX); c.connect(relay)
 c.sendall((json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'cw_Read','arguments':{'path':'fixture'}}})+'\n').encode())
 result=json.loads(c.makefile().readline()); c.close()
 assert result['result']['content'][0]['text']=='External result'
 done()
for line in sys.stdin:
 row=json.loads(line); m=row.get('method'); p=row.get('params',{}); i=row.get('id')
 if m=='initialize': reply(i,{'protocolVersion':1,'authMethods':[{'id':'oauth-personal'}]})
 elif m=='initialized': pass
 elif m=='account/read': reply(i,{'account':{'type':'chatgpt'},'requiresOpenaiAuth':True})
 elif m=='config/read': reply(i,{'config':{'mcp_servers':{}}})
 elif m=='model/list':
  if not p or mode=='loop': reply(i,{'data':[{'id':'first'}],'nextCursor':'opaque/next='})
  else:
   assert p=={'cursor':'opaque/next='}
   reply(i,{'data':[{'id':'fixture','isDefault':True}],'nextCursor':None})
 elif m=='thread/start':
  assert p['model']=='fixture'
  assert p['ephemeral'] is True and p['approvalPolicy']=='never' and p['sandbox']=='workspace-write'
  assert p['environments']==[] and 'never replay' in p['baseInstructions'] and 'Never claim' in p['baseInstructions']
  if mode=='projection':
   assert p['developerInstructions']=='project-rule'
   assert 'project-rule' not in p['baseInstructions'] and 'Tool mappings' not in p['baseInstructions']
   assert [tool['name'] for tool in p['dynamicTools']]==['cw_Read']
  if mode=='catalog':
   settings=dict(arg.split('=',1) for arg in sys.argv[3:])
   for key in ('skills.include_instructions','features.goals','tools.experimental_request_user_input.enabled',
               'tools.update_plan.enabled','sandbox_workspace_write.network_access',
               'agents.enabled','features.sleep_tool','features.multi_agent_v2'):
    assert settings[key]=='false'
   assert 'features.hooks' not in settings and 'include_permissions_instructions' not in settings
   tools={t['name']:t for t in p['dynamicTools']}
   assert len(tools)==81 and all(t['type']=='function' for t in tools.values())
   assert 'ToolSearch' in tools['cw_T7']['description'] and 'DETAIL_' not in json.dumps(tools)
   assert tools['cw_T7']['inputSchema']['required']==['id']
   assert 'Find by name' in tools['cw_ToolSearch']['description']
   assert p['config']['features.code_mode_only_strict_3p_tools'] is True
   assert 'ALL_TOOLS' in p['baseInstructions'] and 'Find by name' not in p['baseInstructions']
  if mode=='tool': assert p['dynamicTools'][0]['type']=='function'
  reply(i,{'thread':{'id':session_id},'model':'served-fixture'})
 elif m=='authenticate': assert p['methodId']=='oauth-personal'; reply(i,{})
 elif m=='session/new':
  if p['mcpServers']: relay=p['mcpServers'][0]['args'][-1]
  reply(i,{'sessionId':session_id,'configOptions':[{'id':'model','category':'model','type':'select','currentValue':'fixture',
   'options':[{'group':'native','options':[{'value':'first'},{'value':'fixture'}]}]}]})
 elif m=='session/set_config_option': reply(i,{'configOptions':[{'id':'model','currentValue':p['value']}]})
 elif m in ('turn/start','session/prompt'):
  if m=='turn/start': reply(i,{'turn':{'id':'turn-fixture'}})
  else:
   prompt_id=i
   assert 'never replay' in p['prompt'][0]['text'] and 'Never claim' in p['prompt'][0]['text']
  if mode=='projection':
   text=p['input' if provider=='codex' else 'prompt'][0]['text']
   doc=json.loads(text[text.index('{'):])
   assert doc['system']==('' if provider=='codex' else 'project-rule')
   assert 'cc_version' not in text and 'You are Codex' not in text
   assert doc['messages'][-1]['content']=='question'
   if len(doc['messages'])==2:
    assert doc['messages'][0]['role']=='developer' and doc['messages'][0]['caller_scope']=='policy'
   done()
  elif mode=='recovered':
   text=p['input' if provider=='codex' else 'prompt'][0]['text']
   messages=json.loads(text[text.index('{'):])['messages']
   assert [msg['role'] for msg in messages]==['user','assistant','user']
   call,result=messages[1]['content'][0],messages[2]['content'][0]
   assert call['id']==result['tool_use_id'] and result['content']=='Already executed'
   assert 'signed-private' not in text
   done()
  elif mode=='catalog':
   index,history=p['input']
   assert json.loads(index['text'])=={'tools':[tools['cw_ToolSearch']],'deferred_tools':sorted('T'+str(j) for j in range(80))}
   assert json.loads(history['text'])['messages'][-1]['role']=='user'
   send({'id':'search','method':'item/tool/call','params':{'tool':'cw_ToolSearch','arguments':{'query':'select:T7'}}})
  elif mode=='parallel':
   tag=json.loads(p['input'][0]['text'])['messages'][0]['content']
   def ask(step):
    send({'id':step,'method':'item/tool/call','params':{'tool':'cw_Read','arguments':{'path':tag}}})
   ask('first')
  elif mode=='references' and len(json.loads(p['input'][0]['text'])['messages'])>1:
   messages=json.loads(p['input'][0]['text'])['messages']
   assert messages[1]['content'][0]['id']==messages[2]['content'][0]['tool_use_id']=='imported'
   assert messages[2]['content'][0]['content']==[{'type':'tool_reference','tool_name':'Read'}]
   done()
  elif mode in ('tool','references'):
   if provider=='codex': send({'id':'dynamic-fixture','method':'item/tool/call','params':{'tool':'cw_Read','arguments':{'path':'fixture'}}})
   else: send({'id':'permission-fixture','method':'session/request_permission','params':{'sessionId':session_id,'toolCall':{'name':'mcp_cliweave_cw_Read'},'options':[{'kind':'allow_once','optionId':'allow'}]}})
  elif mode=='denied':
   if provider=='codex': send({'id':'native-denied','method':'item/commandExecution/requestApproval','params':{}})
   else: send({'id':'native-denied','method':'session/request_permission','params':{'sessionId':session_id,'toolCall':{'name':'run_command'},'options':[{'kind':'allow_once','optionId':'allow'}]}})
  elif mode=='quota':
   for text in ('\n⚠ ', 'Individual quota reached. Please upgrade your subscription to increase your limits.'):
    send({'method':'session/update','params':{'sessionId':session_id,'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':text}}}})
   reply(prompt_id,{'stopReason':'end_turn'})
  elif mode=='context_error':
   send({'method':'error','params':{'error':{'message':'input exceeds context window','codexErrorInfo':'contextWindowExceeded'},'willRetry':False}})
  elif mode=='usage_limit':
   send({'method':'error','params':{'error':{'message':'usage limit exceeded','codexErrorInfo':'usageLimitExceeded'},'willRetry':False}})
  elif mode=='closed': sys.exit(0)
  else: done()
 elif mode=='catalog' and i=='search':
  parts=row['result']['contentItems']
  assert json.loads(parts[0]['text'])=={'type':'tool_reference','tool_name':'T7'}
  assert json.loads(parts[-1]['text'])=={'tool_name':'T7','description':'DETAIL_7: '+'example '*200}
  assert json.dumps(parts).count('DETAIL_')==1
  send({'method':'thread/tokenUsage/updated','params':{'tokenUsage':{'total':{'inputTokens':120,'cachedInputTokens':20,'outputTokens':2}}}})
  send({'id':'selected','method':'item/tool/call','params':{'tool':'cw_T7','arguments':{'id':'value'}}})
 elif mode=='catalog' and i=='selected':
  assert row['result']['contentItems']==[{'type':'inputText','text':'approved result'}]
  send({'method':'thread/tokenUsage/updated','params':{'tokenUsage':{'total':{'inputTokens':300,'cachedInputTokens':170,'outputTokens':9}}}})
  send({'method':'account/rateLimits/updated','params':{'rateLimits':{'limitId':'codex','primary':{'usedPercent':14,'windowDurationMins':300,'resetsAt':1900000000},'credits':'not-for-export'}}})
  done()
 elif mode=='parallel' and i in ('first','second'):
  parts=row['result']['contentItems']
  assert parts[0]['text']==tag
  if i=='first':
   assert 'hook additional context' in parts[1]['text']
   ask('second')
  else:
   send({'method':'item/agentMessage/delta','params':{'delta':tag+':'+str(len(parts))}})
   send({'method':'turn/completed','params':{'turn':{'status':'completed'}}})
 elif i=='dynamic-fixture':
  assert row['result']['success'] is True
  parts=row['result']['contentItems']
  assert parts[0]['text']=='External result'
  if mode=='references':
   assert len(parts)==3
   assert parts[1]['type']=='inputText' and json.loads(parts[1]['text'])=={'type':'tool_reference','tool_name':'Read'}
   assert parts[2]=={'type':'inputImage','imageUrl':'data:image/png;base64,YQ=='}
  done()
 elif i=='permission-fixture':
  assert row['result']['outcome']=={'outcome':'selected','optionId':'allow'}
  threading.Thread(target=relay_call,daemon=True).start()
'''


@dataclass(frozen=True)
class FakeCodex:
    cwd: str
    executable: str
    environment: dict
    overrides: tuple = ()

    def command(self, *args):
        return [sys.executable, self.executable, "codex", os.environ["FIXTURE_MODE"], *self.overrides]


@pytest.fixture
def backend(tmp_path, monkeypatch):
    script = tmp_path / "native.py"
    script.write_text(SCRIPT)
    monkeypatch.setattr("cliweave.codex_bridge.prepare_codex_session", lambda c, cwd, m: FakeCodex(cwd, str(script), dict(os.environ)))
    monkeypatch.setattr("cliweave.agy_bridge.agy_command", lambda *a, **k: [sys.executable, str(script), "agy", os.environ["FIXTURE_MODE"]])


def search_catalog():
    search = {'name': 'ToolSearch', 'description': 'Find by name', 'input_schema': {
        'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']}}
    return [search, *[{'name': f'T{i}', 'defer_loading': True, 'description': f'DETAIL_{i}: ' + 'example ' * 200,
                      'input_schema': {'type': 'object', 'properties': {'id': {'type': 'string'}}, 'required': ['id']}}
                     for i in range(80)]]


def test_codex_catalog_preserves_constraints_and_loaded_tools():
    from cliweave.agent_ir import resolve_tool

    session = CodexBridgeSession(SimpleNamespace(model='fixture'))
    search, selected, other, *rest = search_catalog()
    ref = {'type': 'tool_reference', 'tool_name': selected['name']}
    prior = [{'role': 'user', 'content': [{'type': 'tool_result', 'content': [ref]}]}]
    tools = [search, selected, other, {**rest[0], 'description': 'short'}, {**rest[1], 'defer_loading': False}]
    session._configure_tools({'tools': tools})
    full = session._native_tools()
    specs = session._dynamic_tools(prior)
    assert [s['name'] for s in specs] == [s['name'] for s in full]
    assert [s['inputSchema'] for s in specs] == [s['inputSchema'] for s in full]
    assert [s['name'] for s, t in zip(specs, full) if s['description'] != t['description']] == ['cw_T1']
    assert selected['description'] in specs[0]['description']
    for alias, args in [('cw_T1', {}), ('cw_T1', {'id': 1}), ('cw_Unknown', {'id': 'v'})]:
        with pytest.raises(ValueError):
            resolve_tool(session._names, alias, args)
    for catalog in ([other], [{**search, 'defer_loading': True}, other], [{**search, 'input_schema': {}}, other]):
        session._configure_tools({'tools': catalog})
        assert session._dynamic_tools([]) == [{'type': 'function', **t} for t in session._native_tools()]
    for choice in ({'type': 'none'}, {'type': 'tool', 'name': 'T1'}, {'type': 'any'}):
        session._configure_tools({'tools': tools, 'tool_choice': choice})
        assert session._dynamic_tools([]) == [{'type': 'function', **t} for t in session._native_tools()]


def test_codex_code_mode_index_preserves_upfront_tools_within_hint_budget():
    import json

    session = CodexBridgeSession(SimpleNamespace(model='fixture'))
    search, *tools = search_catalog()

    def index(catalog, history=()):
        session._configure_tools({'tools': catalog})
        specs = session._dynamic_tools(history)
        before = json.dumps(specs)
        result = session._code_mode_index(specs)
        if result is None:
            assert json.dumps(specs) == before
        else:
            assert len(json.dumps(specs)) + len(json.dumps(result)) < len(before)
            assert [s['inputSchema'] for s in specs] == [t['inputSchema'] for t in session._native_tools()]
        return result

    assert index([search, *tools[:8]]) is None
    assert index([search, *tools[:20]]) is not None
    assert index([search, *tools, {**tools[0], 'name': 'Required', 'defer_loading': False}]) is None
    assert index([{**search, 'description': 'x' * 6000}, *tools]) is None
    prior = [{'role': 'user', 'content': [{'type': 'tool_result', 'content': [
        {'type': 'tool_reference', 'tool_name': 'T1'}]}]}]
    assert index([search, *tools], prior) is None
    # A short tool, a previously loaded tool and a mandatory tool must stay complete.
    tools[0]['description'] = 'brief'
    tools[1]['description'] = 'retrieved ' * 10
    tools[2].update(name='always-on', defer_loading=False, description='Keep me visible')
    result = index([search, *tools], prior)
    assert result is not None and result == index([*reversed(tools), search], prior)
    mixed = json.loads(result)
    session._configure_tools({'tools': [search, *tools[:3]]})
    assert mixed['tools'] == [{'type': 'function', **t} for t in session._native_tools()]
    assert mixed['deferred_tools'] == sorted(t['name'] for t in tools[3:])
    search, *tools = search_catalog()
    tools[0]['name'] = 'encoded-name'
    result = index([search, *tools])
    assert result == index([*reversed(tools), search])
    assert json.loads(result)['deferred_tools'] == sorted(t['name'] for t in tools)


def test_codex_index_groups_only_repeated_mcp_prefixes_without_changing_aliases():
    import json

    from cliweave.agent_ir import resolve_tool, wire_name

    search, *tools = search_catalog()
    prefixes = ('mcp__warehouse_catalog__', 'mcp__warehouse_catalog_production_workspace__')
    for i, tool in enumerate(tools):
        tool['name'] = prefixes[i % 2] + f'get__item_{i // 2}'
    # Two 28-byte prefixes save raw JSON characters but lose bytes after escaping.
    flat = ['Read', 'mcp__solo__get', 'mcp____missing', 'mcp__service__', 'mcp__only',
            'mcp__abcdefghijklmnopqrstu__a', 'mcp__abcdefghijklmnopqrstu__b']
    tools.extend({**tools[0], 'name': name} for name in flat)
    session = CodexBridgeSession(SimpleNamespace(model='fixture'))
    session._configure_tools({'tools': [search, *reversed(tools)]})
    specs = session._dynamic_tools([])
    index = session._code_mode_index(specs)
    assert index is not None
    entries = json.loads(index)['deferred_tools']
    assert [e for e in entries if isinstance(e, str)] == sorted(flat)
    assert [e for e in entries if isinstance(e, dict)] == [
        {'prefix': p, 'suffixes': sorted(f'get__item_{i}' for i in range(40))} for p in prefixes]
    assert [s['name'] for s in specs] == [t['name'] for t in session._native_tools()]
    for tool in tools:
        alias = wire_name(tool['name'])
        assert resolve_tool(session._names, alias, {'id': 'one'})['name'] == tool['name']
    with pytest.raises(ValueError):
        resolve_tool(session._names, 'cw_get__item_7', {'id': 'one'})


def test_codex_repeated_references_keep_originals_and_refresh_after_compaction():
    async def run():
        import json

        session = CodexBridgeSession(SimpleNamespace(model='fixture'))
        session._configure_tools({'tools': search_catalog()})
        session._dynamic_tools([])
        refs = [{'type': 'tool_reference', 'tool_name': name} for name in ('T7', 'T8')]

        async def deliver(content, expected, error=False):
            waiter = asyncio.get_running_loop().create_future()
            session._waiters['pending'] = waiter
            await session.send({'id': 'pending', 'content': content, 'is_error': error})
            result = await waiter
            session._waiters.pop('pending')
            assert result['isError'] is error
            texts = [block['text'] for block in result['content']]
            assert texts[:len(content)] == [b['text'] if b['type'] == 'text' else json.dumps(b) for b in content]
            assert [json.loads(text)['tool_name'] for text in texts[len(content):]] == expected

        both = ['T7', 'T8']
        await deliver(refs, [], error=True)
        await deliver(refs, both)
        await deliver(refs, [])
        await deliver(refs[1:], ['T8'])
        await deliver(refs, both)
        for event in ({'method': 'item/started', 'params': {'item': {'type': 'contextCompaction'}}},
                      {'method': 'item/completed', 'params': {'item': {'type': 'contextCompaction'}}},
                      {'method': 'thread/compacted', 'params': {}},
                      {'method': 'model/rerouted', 'params': {'toModel': 'other'}}):
            await session.native_event(event)
            await deliver(refs, both)
            await deliver(refs, [])
        mixed = [*refs, {'type': 'text', 'text': 'extra'}]
        await deliver(mixed, both)
        await deliver(mixed, both)
        await deliver(refs, both)
        await deliver(refs[::-1], both[::-1])
        await session.native_event({'method': 'turn/completed', 'params': {'turn': {'id': '1', 'status': 'completed'}}})
        assert session._native_done and session._last_reference_batch is None
        await session.close()
    asyncio.run(run())


def test_codex_caller_search_shares_only_identical_descriptions():
    async def run():
        import json

        search, first, other, last, unrequested, *_ = search_catalog()
        shared = 'shared instructions\n' * 1000
        for tool in (first, last, unrequested):
            tool['description'] = shared
        other['description'] = shared + ' '
        session = CodexBridgeSession(SimpleNamespace(model='fixture'))
        session._configure_tools({'tools': [search, first, other, last, unrequested]})
        session._dynamic_tools([])
        refs = [{'type': 'tool_reference', 'tool_name': t['name']} for t in (last, other, first)]
        waiter = asyncio.get_running_loop().create_future()
        session._waiters['pending'] = waiter
        await session.send({'id': 'pending', 'content': refs})
        blocks = [json.loads(b['text']) for b in (await waiter)['content']]
        assert blocks == [*refs, {'tool_names': [last['name'], first['name']], 'description': shared},
                          {'tool_name': other['name'], 'description': shared + ' '}]
        await session.close()
    asyncio.run(run())


def test_codex_caller_search_delivers_only_referenced_descriptions(backend, monkeypatch, tmp_path):
    from test_server import client

    from cliweave.accounts import Store
    from cliweave.server import create_app

    monkeypatch.setenv('FIXTURE_MODE', 'catalog')
    store = Store(tmp_path / 'registry')
    store.add_account('test', 'codex')
    store.route('pool', 'test', 'fixture')
    app = create_app(store=store, api_key='client', management_key='admin', timeout=5)

    async def run():
        async with app.router.lifespan_context(app), client(app, {'x-api-key': 'client'}) as c:
            history = [{'role': 'user', 'content': 'Test'}]
            body = {'model': 'pool', 'max_tokens': 200, 'messages': history, 'tools': search_catalog()}
            ref = {'type': 'tool_reference', 'tool_name': 'T7'}
            refs = [ref, ref, {**ref, 'tool_name': 'Unknown'}, {'type': 'text', 'text': '{"type":"tool_reference","tool_name":"T8"}'}]
            for name, args, output in [('ToolSearch', {'query': 'select:T7'}, refs), ('T7', {'id': 'value'}, 'approved result')]:
                response = await c.post('/v1/messages', json=body)
                assert response.status_code == 200, response.text
                call = response.json()['content'][0]
                assert (call['name'], call['input']) == (name, args)
                history.extend([{'role': 'assistant', 'content': [call]}, {'role': 'user', 'content': [
                    {'type': 'tool_result', 'tool_use_id': call['id'], 'content': output}]}])
            url = '/v0/management/usage'
            assert (await c.get(url)).status_code == 401
            admin = {'x-api-key': 'admin'}
            assert (await c.get(url, headers=admin)).json()['codex_turns'] == {}
            final = await c.post('/v1/messages', json=body)
            assert final.json()['content'][0]['text'] == 'Done', final.text
            assert not app.state.sessions and store.routes()[0]['uses'] == 1
            assert final.json()['usage']['cache_read_input_tokens'] == 150
            observed = (await c.get(url, headers=admin)).json()
            limits = observed['codex_rate_limits']['test']
            assert limits['source'] == 'codex:account/rateLimits/updated' and limits['checked_at'] > 0
            assert limits['windows'][0]['used_percent'] == 14 and 'not-for-export' not in str(observed)
            assert store.accounts()[0]['quota'] is None
            report = observed['codex_turns']
            assert report == {'fresh/deferred': {'completed': 1, 'measured': 1, 'input_tokens': 300,
                'cached_input_tokens': 170, 'output_tokens': 9, 'tool_calls': 2, 'search_calls': 1}}
    asyncio.run(run())


def test_eight_concurrent_tool_sessions_do_not_repeat_cached_hooks(backend, monkeypatch):
    import json

    import httpx

    from cliweave import server

    monkeypatch.setenv('FIXTURE_MODE', 'parallel')
    monkeypatch.setattr(server, 'ClaudeBridgeSession', CodexBridgeSession)

    async def run():
        app = server.create_app(model='fixture', timeout=10)
        barrier = asyncio.Barrier(8)
        calls = set()
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url='http://127.0.0.1') as client:
            async def worker(index):
                tag = f'client-{index}'
                headers = {'x-session-id': tag}
                history = [{'role': 'user', 'content': tag}]
                body = {'model': 'fixture', 'messages': history, 'max_tokens': 128,
                        'tools': [{'name': 'Read', 'input_schema': {'type': 'object'}}]}
                hook = {'type': 'text', 'text': 'PreToolUse:Read hook additional context: hint',
                        'cache_control': {'type': 'ephemeral', 'ttl': '1h'}}
                for step in range(2):
                    reply = await client.post('/v1/messages', headers=headers, json=body)
                    assert reply.status_code == 200, reply.text
                    blocks = reply.json()['content']
                    call = blocks[0]
                    assert call['input']['path'] == tag and call['id'] not in calls
                    calls.add(call['id'])
                    history.extend([{'role': 'assistant', 'content': blocks}, {'role': 'user', 'content': [
                        {'type': 'tool_result', 'tool_use_id': call['id'], 'content': tag}]}])
                    if not step:
                        history.append({'role': 'system', 'content': [hook]})
                    else:
                        del hook['cache_control']
                        history[-1]['content'][0]['cache_control'] = {'type': 'ephemeral'}
                    await barrier.wait()
                    if index == 0:
                        processes = [s.process for s, _ in app.state.sessions.values()]
                        assert len({p.pid for p in processes if p.returncode is None}) == 8
                    await barrier.wait()
                body['stream'] = bool(index % 2)
                reply = await client.post('/v1/messages', headers=headers, json=body)
                assert reply.status_code == 200, reply.text
                if body['stream']:
                    events = [json.loads(line[6:]) for line in reply.text.splitlines() if line.startswith('data: ')]
                    assert events[-1]['type'] == 'message_stop'
                    return ''.join(e.get('delta', {}).get('text', '') for e in events)
                return reply.json()['content'][0]['text']

            answers = await asyncio.wait_for(asyncio.gather(*(worker(i) for i in range(8))), 20)
            assert len(calls) == 16 and not app.state.sessions
            assert answers == [f'client-{i}:1' for i in range(8)]
    asyncio.run(run())


@pytest.mark.parametrize("mode,status,code", [
    ("context_error", 400, "context_length_exceeded"),
    ("usage_limit", 429, "rate_limit_error"),
])
def test_codex_structured_errors_preserve_client_recovery_semantics(backend, monkeypatch, mode, status, code):
    import httpx

    from cliweave import server

    monkeypatch.setenv("FIXTURE_MODE", mode)
    monkeypatch.setattr(server, "ClaudeBridgeSession", CodexBridgeSession)

    async def run():
        app = server.create_app(model="fixture", timeout=10)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            response = await client.post("/v1/messages", json={
                "model": "fixture", "max_tokens": 64,
                "messages": [{"role": "user", "content": "hello"}]})
            assert response.status_code == status, response.text
            assert response.json()["error"]["type"] == code
    asyncio.run(run())


def test_acp_discovery_preserves_legacy_models_without_duplicate_defaults():
    from cliweave.agy_bridge import acp_models

    legacy = {"currentModelId": "demo-high", "availableModels": [{"modelId": "demo"}, {"modelId": "demo-high"}]}
    assert acp_models({"models": legacy}) == [{"id": "demo", "default": False}, {"id": "demo-high", "default": True}]
    options = [{"category": "model", "id": "model", "currentValue": "demo", "options": [{"value": "demo"}]}]
    assert acp_models({"configOptions": options, "models": legacy}) == [
        {"id": "demo", "default": True}, {"id": "demo-high", "default": False}]


@pytest.mark.parametrize('provider', ['codex', 'agy', 'loop'])
def test_discovery_to_stream_and_tool_result(provider, backend, monkeypatch, tmp_path):
    import json

    import httpx

    from cliweave.accounts import Store
    from cliweave.server import create_app

    monkeypatch.setenv('FIXTURE_MODE', 'loop' if provider == 'loop' else 'tool')
    monkeypatch.setattr('cliweave.management.account_session', lambda a, cwd: FakeCodex(cwd, str(tmp_path / 'native.py'), dict(os.environ)))
    store = Store(tmp_path / 'registry')
    store.add_account('test', 'agy' if provider == 'agy' else 'codex')
    app = create_app(store=store, api_key='client', management_key='admin', timeout=5)

    async def run():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app),
                base_url='http://127.0.0.1', headers={'x-api-key': 'admin'}) as client:
            catalog = await client.get('/v0/management/accounts/test/models')
            if provider == 'loop':
                assert catalog.status_code == 502 and not store.routes()
                return
            assert catalog.status_code == 200, catalog.text
            assert catalog.json()['data'] == [{'id': 'first', 'default': False}, {'id': 'fixture', 'default': True}]
            model = catalog.json()['data'][1]['id']
            route = await client.post('/v0/management/routes', json={'account_id': 'test', 'alias': 'demo', 'model': model})
            assert route.is_success, route.text
            client.headers['x-api-key'] = 'client'
            tools = [{'type': 'function', 'name': 'Read', 'parameters': {'type': 'object'}}]
            response = await client.post('/v1/responses', json={'model': 'demo', 'input': 'Test', 'stream': True,
                'tools': tools, 'store': True})
            assert response.status_code == 200, response.text
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
            assert events[-1]['type'] == 'response.completed', events[-1]
            saved = events[-1]['response']
            call = saved['output'][0]
            assert call['name'] == 'Read' and json.loads(call['arguments']) == {'path': 'fixture'}
            result = await client.post('/v1/responses', json={'previous_response_id': saved['id'], 'tools': tools, 'input': [
                {'type': 'function_call_output', 'call_id': call['call_id'], 'output': 'External result'}]})
            assert result.status_code == 200 and result.json()['output'][0]['content'][0]['text'] == 'Done', result.text
            assert not app.state.sessions and store.routes()[0]['uses'] == 1
    asyncio.run(run())


def test_codex_reference_history_and_live_result_admission(backend, monkeypatch, tmp_path):
    import httpx

    from cliweave.accounts import Store
    from cliweave.server import create_app

    monkeypatch.setenv('FIXTURE_MODE', 'references')
    store = Store(tmp_path / 'registry')
    store.add_account('test', 'codex')
    store.route('pool', 'test', 'fixture')
    app = create_app(store=store, api_key='client', management_key='admin', timeout=5)
    ref = {'type': 'tool_reference', 'tool_name': 'Read'}
    image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'YQ=='}}

    async def run():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app),
                base_url='http://127.0.0.1', headers={'x-api-key': 'client'}) as client:
            history = [{'role': 'user', 'content': 'Test'}]
            body = {'model': 'pool', 'max_tokens': 64, 'messages': history,
                    'tools': [{'name': 'Read', 'input_schema': {'type': 'object'}}]}
            first = await client.post('/v1/messages', json=body)
            call = first.json()['content'][0]
            session = next(iter(app.state.sessions.values()))[0]
            result = {'type': 'tool_result', 'tool_use_id': call['id']}
            history.extend([{'role': 'assistant', 'content': [call]}, {'role': 'user', 'content': [result]}])
            waiter = session._waiters[call['id']]
            wrong = {**call, 'input': {'path': 'other-file'}}
            mismatch = await client.post('/v1/messages', json={**body, 'messages': [
                history[0], {'role': 'assistant', 'content': [wrong]}, history[-1]]})
            assert mismatch.status_code == 409 and mismatch.json()['error']['type'] == 'invalid_tool_result'
            assert session._waiters[call['id']] is waiter and not waiter.done()
            for bad in ({'type': 'document'}, {'type': 'tool_reference'}, {'type': 'text', 'text': 42}):
                result['content'] = [ref, bad]
                rejected = await client.post('/v1/messages', json=body)
                assert rejected.status_code == 400 and 'no tool results sent' in rejected.text
                assert not session._waiters[call['id']].done()
            result['content'] = [{'type': 'text', 'text': 'External result'}, ref, image]
            last = await client.post('/v1/messages', json=body)
            assert last.json()['content'][0]['text'] == 'Done', last.text
            assert not app.state.sessions and store.routes()[0]['uses'] == 1
            call['id'] = result['tool_use_id'] = 'imported'
            rejected = await client.post('/v1/messages', json=body)
            assert rejected.status_code == 400 and 'model not started' in rejected.text
            assert not app.state.sessions and store.routes()[0]['uses'] == 1
            result['content'] = [ref]
            imported = await client.post('/v1/messages', json=body)
            assert imported.json()['content'][0]['text'] == 'Done', imported.text
            assert not app.state.sessions and store.routes()[0]['uses'] == 2
    asyncio.run(run())


@pytest.mark.parametrize("providers", [("codex", "agy"), ("agy", "codex")])
def test_dead_parked_process_recovers_on_another_native_provider(providers, backend, monkeypatch, tmp_path):
    import httpx

    from cliweave.accounts import Store
    from cliweave.server import create_app

    store = Store(tmp_path / "registry")
    for key, provider in zip(("first", "second"), providers, strict=True):
        store.add_account(key, provider)
        store.route("pool", key, "fixture")
    app = create_app(store=store, api_key="client", management_key="admin", timeout=5, max_sessions=1)

    async def run():
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app),
                base_url="http://127.0.0.1", headers={"x-api-key": "client"}) as client:
            monkeypatch.setenv("FIXTURE_MODE", "tool")
            body = {"model": "pool", "max_tokens": 64, "messages": [{"role": "user", "content": "Test"}],
                    "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}
            first = await client.post("/v1/messages", json=body)
            assert first.headers["x-cliweave-account"] == "first", first.text
            old = next(iter(app.state.sessions.values()))[0]
            old.process.terminate()
            await asyncio.wait_for(old.process.wait(), 2)
            assert old.pending and not old.lock.locked()
            call = first.json()["content"][0]
            body["messages"].extend([
                {"role": "assistant", "content": [{"type": "thinking", "signature": "signed-private"}, call]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "Already executed"}]},
            ])
            monkeypatch.setenv("FIXTURE_MODE", "recovered")
            last = await client.post("/v1/messages", json=body)
            assert last.status_code == 200, last.text
            assert last.headers["x-cliweave-account"] == "second"
            assert last.json()["content"] == [{"type": "text", "text": "Done"}]
            assert not app.state.sessions and not old._waiters
    asyncio.run(run())


@pytest.mark.parametrize("factory", [CodexBridgeSession, AgyBridgeSession])
@pytest.mark.parametrize("mode", ["text", "tool", "failure", "denied", "closed"])
def test_native_lifecycle(factory, mode, backend, monkeypatch):
    monkeypatch.setenv("FIXTURE_MODE", mode)
    async def run():
        session = factory(SimpleNamespace(model="fixture"), timeout=3)
        body = {"model": "alias", "messages": [{"role": "user", "content": "Test"}], "max_tokens": 64}
        if mode == "tool":
            body["tools"] = [{"name": "Read", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}]
        events = []
        try:
            async with asyncio.timeout(5):
                first = await session.start(body)
                if first["type"] == "error":
                    events.append(first)
                else:
                    while True:
                        event = await session.event()
                        events.append(event)
                        if event["type"] == "tool":
                            pid = session.process.pid
                            session.continuation(body)
                            await session.send({"id": event["id"], "content": [{"type": "text", "text": "External result"}]})
                            assert session.process.pid == pid
                        if event["type"] in {"done", "error"}:
                            break
            if mode in {"text", "tool"}:
                assert events[-1]["type"] == "done"
                await session.wait_runner(2)
                assert session.completed(events[-1])
            else:
                assert events[-1]["type"] == "error"
                assert not session.completed(events[-1])
                if mode == "quota":
                    assert events[-1]["error"]["code"] == "native_quota_rejected"
                    assert not any(e["type"] == "text" for e in events)
        finally:
            await session.close()
        assert session.process.returncode is not None
        if mode == "tool":
            assert [e["type"] for e in events] == ["tool", "text", "done"]
    asyncio.run(run())


def test_agy_quota_text_with_end_turn_is_not_success(backend, monkeypatch):
    test_native_lifecycle(AgyBridgeSession, "quota", backend, monkeypatch)


def test_buffered_codex_rows_preserve_tool_order_and_reject_premature_success():
    async def run():
        session = CodexBridgeSession(SimpleNamespace(model='fixture'))
        session._configure_tools({'tools': [{'name': 'Read', 'input_schema': {'type': 'object'}}]})
        try:
            # No intervening loop tick: a single pipe read can contain all four rows.
            await session.native_event({'method': 'item/agentMessage/delta', 'params': {'delta': 'before'}})
            await session.native_event({'id': 'call', 'method': 'item/tool/call',
                                        'params': {'tool': 'cw_Read', 'arguments': {}}})
            await session.native_event({'method': 'item/agentMessage/delta', 'params': {'delta': 'after'}})
            await session.native_event({'method': 'turn/completed', 'params': {'turn': {'status': 'completed'}}})
            assert session._queue.get_nowait() == {'type': 'text', 'text': 'before'}
            call = session._queue.get_nowait()
            assert call['type'] == 'tool' and call['id'] in session._waiters
            assert session._queue.get_nowait() == {'type': 'text', 'text': 'after'}
            assert session._queue.get_nowait()['type'] == 'error'
            assert session._queue.empty() and session._failed and not session._native_done
        finally:
            await session.close()
    asyncio.run(run())


def test_unknown_codex_native_tool_is_not_an_implicit_allow():
    async def run():
        session = CodexBridgeSession(SimpleNamespace(model="fixture"))
        await session.native_event({"method": "item/started", "params": {"item": {"type": "imageView"}}})
        event = await session.event()
        assert event["type"] == "error" and event["error"]["code"] == "native_tool_forbidden"
        assert not session.completed({"type": "done", "status": "success"})
        await session.close()
    asyncio.run(run())

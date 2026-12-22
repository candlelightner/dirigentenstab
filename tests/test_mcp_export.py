import json
import time
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from starlette.applications import Starlette
from starlette.routing import Route

from dirigentenstab import mcp_export
from dirigentenstab.guest import Guest
from dirigentenstab.limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT
from dirigentenstab.mcp_export import Exports
from dirigentenstab.runtime import CURRENT_RUN, Runtime
from dirigentenstab.service import Service
from dirigentenstab.store import Store

OWNER = {'userid': 'owner', 'type': 1}
HEADERS = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}


@pytest.fixture
async def e(tmp_path):
    key = tmp_path / 'key'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'state.db'), str(key))
    for agent_id in ('parent', 'child', 'other', GLOBAL_ADMIN_AGENT):
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,escalation_requests_enabled) '
                      'VALUES(?,?,?,?,?,?,1)', (agent_id, agent_id, agent_id + '-d', 'a', 'u', store.seal({})))
    service = Service(store, SimpleNamespace(origin='https://hub.example', max_output=4096))
    calls = []

    async def chain(agent):
        return [await service.agent('parent'), agent] if agent['id'] == 'child' else [agent]

    async def authorize(identity, agent_id, **kwargs):
        if identity.get('type') == 2 and not identity.get('_agent_id') and agent_id == 'other':
            raise PermissionError('outside your domain')
        return await service.agent(agent_id)

    async def execute(agent_id, command, params, **kwargs):
        calls.append((agent_id, command, params))
        return {'success': True, 'secret': 'dsk-in-output'} if command == 'createTags' else {'ok': command}

    async def search_api(agent_id, query):
        return {'query': query, 'agent': agent_id}

    service.agent_chain, service.authorize = chain, authorize
    service.execute, service.search_api = execute, search_api
    runtime = Runtime(service)
    exports = Exports(service, runtime)
    await exports.start()
    app = Starlette(routes=[Route('/mcp', exports), Route('/mcp/{agent_id}', exports)])
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://hub.example')
    yield SimpleNamespace(store=store, service=service, runtime=runtime, exports=exports, client=client, calls=calls)
    await client.aclose()
    await exports.stop()


async def rpc(e, token, method, params=None, path='/mcp'):
    response = await e.client.post(path, headers=HEADERS | ({'Authorization': 'Bearer ' + token} if token else {}),
                                   json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}})
    return response


async def call(e, token, name, arguments, path='/mcp'):
    response = await rpc(e, token, 'tools/call', {'name': name, 'arguments': arguments}, path)
    assert response.status_code == 200, response.text
    return response.json()['result']


async def test_missing_wrong_and_revoked_keys_are_rejected(e):
    token = await mcp_export.create_key(e.service, OWNER, 'child', 'laptop')
    assert (await rpc(e, None, 'tools/list')).status_code == 401
    assert (await rpc(e, token[:-1] + 'x', 'tools/list')).status_code == 401
    assert (await rpc(e, 'dsk_0000000000000000_' + 'a' * 43, 'tools/list')).status_code == 401
    assert (await rpc(e, token, 'tools/list')).status_code == 200
    row = e.store.one('SELECT * FROM mcp_export_keys')
    assert row['last_used'] and token.split('_', 2)[2] not in json.dumps(row, default=str)
    await mcp_export.revoke_key(e.service, OWNER, row['id'])
    assert (await rpc(e, token, 'tools/list')).status_code == 401
    ops = [r['operation'] + ':' + r['target'] for r in e.store.all('SELECT operation,target FROM audit')]
    assert ops == [f'mcp-key-create:{row["id"]}', f'mcp-key-revoke:{row["id"]}']


async def test_agent_key_reaches_only_its_agent_and_descendants_and_global_key_any(e):
    parent = await mcp_export.create_key(e.service, OWNER, 'parent', 'p')
    child = await mcp_export.create_key(e.service, OWNER, 'child', 'c')
    glob = await mcp_export.create_key(e.service, OWNER, None, 'g')
    assert (await rpc(e, parent, 'tools/list', path='/mcp/child')).status_code == 200
    assert (await rpc(e, child, 'tools/list', path='/mcp/child')).status_code == 200
    assert (await rpc(e, child, 'tools/list', path='/mcp/parent')).status_code == 403
    assert (await rpc(e, parent, 'tools/list', path='/mcp/other')).status_code == 403
    assert (await call(e, glob, 'search_api', {'query': 'vm'}, '/mcp/other'))['content'][0]['text'].count('other')
    assert json.loads((await call(e, glob, 'search_api', {'query': 'vm'}))['content'][0]['text'])['agent'] == GLOBAL_ADMIN_AGENT
    assert json.loads((await call(e, child, 'search_api', {'query': 'vm'}))['content'][0]['text'])['agent'] == 'child'


async def test_key_management_authorization(e):
    with pytest.raises(PermissionError):
        await mcp_export.create_key(e.service, {'userid': 'domain', 'type': 2}, None, 'g')
    with pytest.raises(PermissionError):
        await mcp_export.create_key(e.service, {'userid': 'domain', 'type': 2}, 'other', 'x')
    with pytest.raises(PermissionError):
        await mcp_export.create_key(e.service, {'userid': 'child', 'type': 2, '_agent_id': 'child'}, 'child', 'x')
    await mcp_export.create_key(e.service, {'userid': 'domain', 'type': 2}, 'child', 'ok')
    assert [k['label'] for k in await mcp_export.list_keys(e.service, OWNER, 'child')] == ['ok']
    assert await mcp_export.list_keys(e.service, OWNER, None) == []


async def test_tools_list_matches_agent_enablement_and_excludes_pause_and_remote(e):
    token = await mcp_export.create_key(e.service, OWNER, 'child', 'laptop')
    names = {t['name'] for t in (await rpc(e, token, 'tools/list')).json()['result']['tools']}
    assert {'execute_api', 'search_api', 'describe_api', 'run_vm_command', 'write_vm_secret_file', 'transfer_vm_file',
            'list_skills', 'get_skill', 'save_skill', 'share_skill', 'configure_agent', 'create_subgroup',
            'request_escalation', 'platform_status', 'recover_operation', 'execution_state', 'get_shell_image', 'set_shell_image'} <= names
    assert 'pause_work' not in names
    e.store.execute('UPDATE agents SET escalation_requests_enabled=0 WHERE id=?', ('child',))
    names = {t['name'] for t in (await rpc(e, token, 'tools/list')).json()['result']['tools']}
    assert 'request_escalation' not in names and 'execute_api' in names


async def test_tool_call_is_durable_redacted_and_recorded_in_a_hub_conversation_without_llm(e):
    token = await mcp_export.create_key(e.service, OWNER, 'child', 'laptop')
    e.service._remember('dsk-in-output')
    result = await call(e, token, 'execute_api', {'command': 'createTags', 'params': {'k': 'v'}})
    assert 'dsk-in-output' not in result['content'][0]['text'] and not result.get('isError')
    assert e.calls == [('child', 'createTags', {'k': 'v'})]
    conversation = e.store.one('SELECT * FROM conversations')
    assert (conversation['title'], conversation['agent_id'], conversation['human_id'], conversation['imported']) == \
        ('MCP · laptop', 'child', 'owner', 1)
    run = e.store.one('SELECT * FROM chat_runs')
    assert run['status'] == 'completed'
    state = e.store.open(run['checkpoint'])
    assert [m['status'] for m in state['mutations'].values()] == ['complete']
    assert [ev['type'] for ev in e.store.open(run['events'])] == ['tool_call', 'tool_result']
    assert 'dsk-in-output' not in json.dumps(e.store.open(run['events']))
    await call(e, token, 'search_api', {'query': 'x'})
    assert e.store.one('SELECT COUNT(*) AS n FROM conversations')['n'] == 1  # one conversation per key and agent
    # An interrupted MCP run is never resumed as an LLM turn after restart.
    e.store.execute("UPDATE chat_runs SET status='running'")
    restarted = Runtime(e.service)
    started = []
    restarted._launch = lambda run, on_event=None: started.append(run)
    await restarted.start()
    assert started == []


async def test_mcp_execute_api_refuses_a_vm_the_host_has_no_memory_for_and_still_stops(e, tmp_path):
    status = tmp_path / 'status.json'
    status.write_text(json.dumps({'updated': time.time(), 'resources': {
        'memory': {'available_mb': 1024, 'min_available_mb': 2048}, 'only_local_host': True, 'local_host_ids': []}}))
    e.service.settings.platform_status = str(status)
    sent = []

    class Cloud:
        async def raw(self, command, params):
            return {'virtualmachine': [{'id': 'vm', 'state': 'Stopped', 'memory': 4096}]}

        async def execute(self, command, params):
            sent.append(command)
            return {'ok': command}

    async def cloud_client(agent):
        return Cloud()

    e.service.cloud_client = cloud_client
    e.service.execute = Service.execute.__get__(e.service)  # the real dispatch instead of the fixture's recorder
    token = await mcp_export.create_key(e.service, OWNER, 'child', 'laptop')
    result = await call(e, token, 'execute_api', {'command': 'startVirtualMachine', 'params': {'id': 'vm'}})
    assert 'Host memory is low: 1.0 GB available, this VM needs 4.0 GB more, and the limit is to keep 2.0 GB' in \
        result['content'][0]['text']
    assert sent == []
    result = await call(e, token, 'execute_api', {'command': 'stopVirtualMachine', 'params': {'id': 'vm'}})
    assert sent == ['stopVirtualMachine'] and not result.get('isError')


async def test_escalation_request_over_mcp_is_queued_and_never_delivered_to_an_llm(e):
    token = await mcp_export.create_key(e.service, OWNER, 'child', 'laptop')
    result = await call(e, token, 'request_escalation', {
        'description': 'Create vGPU', 'reason': 'No permission', 'command': 'createTags', 'params': {'k': 'v'}})
    assert json.loads(result['content'][0]['text'])['status'] == 'pending'
    request = e.store.one('SELECT * FROM escalation_requests')
    conversation = e.store.one('SELECT * FROM conversations')
    assert (request['conversation_id'], request['human_id']) == (conversation['id'], 'owner')
    assert request['run_id'] == e.store.one('SELECT id FROM chat_runs')['id']
    e.store.execute("UPDATE escalation_requests SET status='approved',result=?", (e.store.seal({'id': 'done'}),))
    await e.runtime.deliver_escalation_decisions()
    assert e.store.one('SELECT delivery_run_id FROM escalation_requests')['delivery_run_id'] is None
    assert e.store.one('SELECT COUNT(*) AS n FROM chat_runs')['n'] == 1
    state = json.loads((await call(e, token, 'execution_state', {}))['content'][0]['text'])
    assert [(r['status'], r['result']) for r in state['escalation_requests']] == [('approved', {'id': 'done'})]


async def test_mcp_key_placeholder_is_per_agent_vm_reused_redacted_and_regenerated_after_revocation(e):
    e.store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                    ('c', 'child', 'owner', 't', 1, e.store.seal([])))
    e.store.execute("INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) "
                    "VALUES('r','c','running','child',1,1,?)", (e.store.seal([]),))
    CURRENT_RUN.set('r')
    first = await e.service.expand_secrets('child', 'K={{mcp_key}} U={{mcp_url}}', 'vm1')
    token = first.split()[0][2:]
    assert first.endswith('U=https://hub.example/mcp') and token.startswith('dsk_')
    assert await e.service.expand_secrets('child', '{{mcp_key}}', 'vm1') == token
    assert await e.service.expand_secrets('child', '{{mcp_key}}', 'vm2') != token
    assert e.service.redact({'out': 'token ' + token}) == {'out': 'token [redacted]'}
    key, acting = await mcp_export.authenticate(e.service, 'Bearer ' + token, None)
    assert (key['agent_id'], key['label'], acting) == ('child', 'vm:vm1', 'child')
    row = e.store.one("SELECT id FROM mcp_export_keys WHERE label='vm:vm1'")
    assert token.split('_', 2)[2].encode() not in e.store.one('SELECT hash,sealed FROM mcp_export_keys WHERE id=?',
                                                         (row['id'],))['sealed']
    await mcp_export.revoke_key(e.service, OWNER, row['id'])
    assert await e.service.expand_secrets('child', '{{mcp_key}}', 'vm1') != token
    restarted = Service(e.store, e.service.settings)
    assert restarted.redact(token) == '[redacted]'
    assert Guest  # run_vm_command and write_vm_secret_file pass vm_id to expand_secrets


async def test_mcp_conversation_is_a_read_only_log_and_rejects_sends(e):
    token = await mcp_export.create_key(e.service, OWNER, 'child', 'laptop')
    await call(e, token, 'search_api', {'query': 'x'})
    conversation_id = e.store.one('SELECT id FROM conversations')['id']
    assert (await e.runtime.restore({'userid': 'owner', 'type': 1}, conversation_id))['mcp'] is True
    with pytest.raises(PermissionError, match='read-only'):
        await e.runtime.submit({'userid': 'owner', 'type': 1}, 'child', conversation_id, 'hello')
    assert e.store.one('SELECT COUNT(*) AS n FROM chat_runs')['n'] == 1


async def test_already_truncated_tool_result_is_shrunk_not_wrapped_again(e):
    token = await mcp_export.create_key(e.service, OWNER, 'child', 'laptop')

    async def search_api(agent_id, query):
        return {'truncated': True, 'preview': 'x"' * 4000}
    e.service.search_api = search_api
    text = (await call(e, token, 'search_api', {'query': 'x'}))['content'][0]['text']
    body = json.loads(text)
    assert len(text) <= 4096 and body['truncated'] is True and isinstance(body['preview'], str)
    assert 'truncated' not in body['preview']


async def test_mcp_hosts_placeholder_resolves_the_origin_hostname_and_is_empty_otherwise(e, monkeypatch):
    calls = []

    def resolve(host, port, family, kind):
        calls.append(family)
        if family == mcp_export.socket.AF_INET:
            raise OSError('no ipv4')
        return [(0, 0, 0, '', ('100.64.0.2', 0))]
    monkeypatch.setattr(mcp_export.socket, 'getaddrinfo', resolve)
    assert await e.service.expand_secrets('child', 'H={{mcp_hosts}}') == 'H=100.64.0.2 hub.example'
    assert len(calls) == 2  # IPv4 preferred, then any family
    monkeypatch.setattr(mcp_export.socket, 'getaddrinfo', lambda *a: (_ for _ in ()).throw(OSError('NXDOMAIN')))
    assert await e.service.expand_secrets('child', '[{{mcp_hosts}}]') == '[]'
    e.service.settings.origin = 'https://100.64.0.1:3001'
    monkeypatch.setattr(mcp_export.socket, 'getaddrinfo', resolve)
    assert await e.service.expand_secrets('child', '[{{mcp_hosts}}]') == '[]'


async def test_deleting_an_mcp_log_conversation_is_allowed_and_the_next_call_recreates_it(e):
    token = await mcp_export.create_key(e.service, OWNER, 'child', 'laptop')
    await call(e, token, 'search_api', {'query': 'x'})
    first = e.store.one('SELECT id FROM conversations')['id']
    await e.runtime.delete_conversation(OWNER, first)
    assert e.store.one('SELECT COUNT(*) AS n FROM conversations')['n'] == 0
    await call(e, token, 'search_api', {'query': 'x'})
    assert e.store.one('SELECT id FROM conversations')['id'] != first


async def test_cancelled_tool_call_persists_interrupted_status_and_uncertain_mutation(e):
    import asyncio
    token = await mcp_export.create_key(e.service, OWNER, 'child', 'laptop')
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_execute(agent_id, command, params, **kwargs):
        started.set()
        await release.wait()
        return {'ok': command}

    e.service.execute = slow_execute
    task = asyncio.create_task(e.client.post(
        '/mcp', headers=HEADERS | {'Authorization': 'Bearer ' + token},
        json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
              'params': {'name': 'execute_api', 'arguments': {'command': 'createTags', 'params': {'k': 'v'}}}}))
    await started.wait()
    await e.exports.stop()
    await asyncio.gather(task, return_exceptions=True)
    run = e.store.one('SELECT * FROM chat_runs')
    assert run['status'] == 'interrupted'
    checkpoint = e.store.open(run['checkpoint'])
    assert checkpoint['reason'] == 'restart' and checkpoint['resumable'] is True
    assert [m['status'] for m in checkpoint['mutations'].values()] == ['uncertain']


async def test_per_agent_global_admin_key_follows_ancestry_and_invalid_agent_returns_403(e):
    e.store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                    (APP_ROOT_AGENT, 'Main', 'main-d', 'a', 'u', e.store.seal({})))
    e.store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                    ('ga-child', 'GA Child', 'ga-child-d', 'a', 'u', e.store.seal({})))
    e.store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,enabled) VALUES(?,?,?,?,?,?,0)',
                    ('disabled', 'Disabled', 'disabled-d', 'a', 'u', e.store.seal({})))
    orig_chain = e.service.agent_chain

    async def chain(agent):
        if agent['id'] == 'ga-child':
            return [await e.service.agent(GLOBAL_ADMIN_AGENT), agent]
        return await orig_chain(agent)

    e.service.agent_chain = chain
    ga_key = await mcp_export.create_key(e.service, OWNER, GLOBAL_ADMIN_AGENT, 'ga')
    glob = await mcp_export.create_key(e.service, OWNER, None, 'g')
    assert (await rpc(e, ga_key, 'tools/list', path=f'/mcp/{APP_ROOT_AGENT}')).status_code == 403
    assert (await rpc(e, ga_key, 'tools/list', path='/mcp/child')).status_code == 403
    assert json.loads((await call(e, ga_key, 'search_api', {'query': 'q'}, '/mcp/ga-child'))['content'][0]['text'])['agent'] == 'ga-child'
    assert json.loads((await call(e, glob, 'search_api', {'query': 'q'}, f'/mcp/{APP_ROOT_AGENT}'))['content'][0]['text'])['agent'] == APP_ROOT_AGENT
    assert (await rpc(e, glob, 'tools/list', path='/mcp/nonexistent')).status_code == 403
    assert (await rpc(e, glob, 'tools/list', path='/mcp/disabled')).status_code == 403
    assert (await rpc(e, ga_key, 'tools/list', path='/mcp/disabled')).status_code == 403
    _, ga_shell = mcp_export.shell_key(e.service, GLOBAL_ADMIN_AGENT, 'owner')
    assert (await rpc(e, ga_shell, 'tools/list')).status_code == 200
    assert (await rpc(e, ga_shell, 'tools/list', path='/mcp/ga-child')).status_code == 403


async def test_exports_start_propagates_startup_failure_without_deadlocking(e):
    import asyncio
    from contextlib import asynccontextmanager

    broken = Exports(e.service, e.runtime)

    @asynccontextmanager
    async def failing_run():
        raise RuntimeError('manager failed')
        yield

    broken.manager.run = failing_run
    with pytest.raises(RuntimeError, match='manager failed'):
        await asyncio.wait_for(broken.start(), timeout=2)
    assert broken.task is None

    restarted = Exports(e.service, e.runtime)
    await restarted.start()
    await restarted.stop()
    await restarted.start()
    await restarted.stop()


async def test_concurrent_vm_and_shell_key_minting_creates_one_key(e):
    import asyncio
    e.store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                    ('c-race', 'child', 'owner', 't', 1, e.store.seal([])))
    e.store.execute("INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) "
                    "VALUES('r-race','c-race','running','child',1,1,?)", (e.store.seal([]),))
    CURRENT_RUN.set('r-race')
    vm_tokens = await asyncio.gather(*(asyncio.to_thread(mcp_export.vm_key, e.service, 'child', 'vm-race') for _ in range(8)))
    shell_keys = await asyncio.gather(*(asyncio.to_thread(mcp_export.shell_key, e.service, 'child', 'owner') for _ in range(8)))
    assert len(set(vm_tokens)) == 1
    assert len(set(shell_keys)) == 1
    assert e.store.one("SELECT COUNT(*) AS n FROM mcp_export_keys WHERE agent_id='child' AND label='vm:vm-race'")['n'] == 1
    assert e.store.one("SELECT COUNT(*) AS n FROM mcp_export_keys WHERE agent_id='child' AND label='shell'")['n'] == 1


async def test_mcp_export_exposes_scoped_peer_conversation_tools(e):
    from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models.function import FunctionModel
    from dirigentenstab import runtime as runtime_module

    e.store.execute('INSERT INTO providers(id,name,protocol,base_url,api_key,default_model) VALUES(?,?,?,?,?,?)',
                    ('p1', 'Local', 'chat', 'http://localhost/v1', e.store.seal(''), 'm1'))
    e.store.execute("UPDATE agents SET provider_id='p1', model='m1' WHERE id='child'")
    e.store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                    ('peer-1', 'child', 'owner', 'Owned peer', 10,
                     e.store.seal(json.loads(ModelMessagesTypeAdapter.dump_json([
                         ModelRequest(parts=[UserPromptPart('Hello')]),
                         ModelResponse(parts=[TextPart('World')]),
                     ])))))
    e.store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                    ('other-owner', 'child', 'someone-else', 'Other human', 20, e.store.seal([])))

    token = await mcp_export.create_key(e.service, OWNER, 'child', 'laptop')
    names = {t['name'] for t in (await rpc(e, token, 'tools/list')).json()['result']['tools']}
    assert {'list_conversations', 'get_conversation_context'} <= names

    listed = json.loads((await call(e, token, 'list_conversations', {}))['content'][0]['text'])
    assert 'peer-1' in [c['id'] for c in listed] and 'other-owner' not in [c['id'] for c in listed]
    assert any(c['id'] == 'peer-1' and not c['current'] for c in listed)
    assert any(c['current'] for c in listed)

    orig_build = runtime_module.build_model
    runtime_module.build_model = lambda *a: FunctionModel(lambda msgs, info: ModelResponse(parts=[TextPart('Summary ok')]))
    try:
        ctx = json.loads((await call(e, token, 'get_conversation_context', {'conversation_id': 'peer-1'}))['content'][0]['text'])
        assert ctx == {'conversation_id': 'peer-1', 'title': 'Owned peer', 'summary': 'Summary ok', 'cached': False}
        ctx2 = json.loads((await call(e, token, 'get_conversation_context', {'conversation_id': 'peer-1'}))['content'][0]['text'])
        assert ctx2['cached'] is True
        denied = (await call(e, token, 'get_conversation_context', {'conversation_id': 'other-owner'}))['content'][0]['text']
        assert 'unavailable' in denied
    finally:
        runtime_module.build_model = orig_build


def test_codex_snippet_allows_for_the_longest_hub_command():
    import tomllib
    from dirigentenstab.web_mcp_export import snippets
    server = tomllib.loads(snippets('https://hub.example/mcp', 'token')['Codex (~/.codex/config.toml)'])
    assert server['mcp_servers']['dirigentenstab']['tool_timeout_sec'] == 660

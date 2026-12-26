"""How often a run asks CloudStack for the domain tree, and that sharing an answer never widens access."""
import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from dirigentenstab import runtime
from dirigentenstab import service as service_module
from dirigentenstab.cloud import CloudError
from dirigentenstab.limits import APP_ROOT_AGENT
from dirigentenstab.service import SHARE_DOMAIN_READS, Service
from dirigentenstab.store import Store

HUMAN = {'userid': 'human', 'type': 1, '_session': 'session'}
AGENTS = {APP_ROOT_AGENT: 'main', 'middle': 'middle', 'leaf': 'leaf'}


@pytest.fixture
def env(tmp_path, monkeypatch):
    key = tmp_path / 'key'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'state.db'), str(key))
    store.execute('INSERT INTO providers(id,name,protocol,base_url,api_key) VALUES(?,?,?,?,?)',
                  ('provider', 'Local', 'chat', 'http://inference/v1', store.seal('provider-secret')))
    for agent_id, domain in AGENTS.items():
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,provider_id,model) '
                      'VALUES(?,?,?,?,?,?,?,?)', (agent_id, agent_id, domain, 'account', 'user',
                                                 store.seal({'apikey': agent_id, 'secretkey': 's'}), 'provider', 'm'))
    domains = {'main': {'id': 'main', 'name': 'main', 'level': 1, 'parentdomainid': 'root'},
               'middle': {'id': 'middle', 'name': 'middle', 'level': 2, 'parentdomainid': 'main'},
               'leaf': {'id': 'leaf', 'name': 'leaf', 'level': 3, 'parentdomainid': 'middle'}}
    e = SimpleNamespace(store=store, domains=domains, calls=[], failures=[], gate=None)

    def scope(domain_id):
        found = {domain_id} & set(domains)
        while more := {d['id'] for d in domains.values() if d['parentdomainid'] in found} - found:
            found |= more
        return found

    class Cloud:
        def __init__(self, settings, credentials):
            self.agent_id = credentials['apikey']

        async def raw(self, command, params=None):
            e.calls.append((self.agent_id, command, params or {}))
            if command != 'listDomains':
                return {}
            visible = [dict(domains[d]) for d in sorted(scope(AGENTS[self.agent_id]))]
            if e.gate:
                await e.gate.wait()
            await asyncio.sleep(0)
            if e.failures:
                raise e.failures.pop()
            return {'domain': [d for d in visible if params.get('id') in (None, d['id'])]}

        async def catalogue(self, **kwargs):
            await self.raw('listApis')
            return {}

        async def execute(self, command, params):
            return await self.raw(command, params)

    monkeypatch.setattr(service_module, 'Cloud', Cloud)
    # A shared answer must not expire just because the machine is slow; the expiry test moves the clock past this.
    monkeypatch.setattr(service_module, 'DOMAIN_READ_SECONDS', 3600)
    monkeypatch.setattr(runtime, 'RETRY_WINDOW', 0)
    e.service = Service(store, SimpleNamespace(max_output=65536, workspace=str(tmp_path / 'w'), ssh_networks='10.0.0.0/8',
                                               guest_assets=str(tmp_path / 'none')))

    async def human_call(identity, command, params=None):
        return {'domain': list(domains.values())}
    e.service.human_call = human_call
    e.manager = runtime.Runtime(e.service)

    async def run(*steps, before_step=None):
        """One run of the leaf agent; each step is a tool call as (name, arguments), the last answer is text."""
        counts, mark = [], [len(e.calls)]

        async def model(messages, info):
            counts.append(len(e.calls) - mark[0])
            if before_step:
                before_step(len(counts))
            mark[0] = len(e.calls)
            if len(counts) <= len(steps):
                name, arguments = steps[len(counts) - 1]
                yield {0: DeltaToolCall(name=name, json_args=json.dumps(arguments), tool_call_id=f'c{len(counts)}')}
            else:
                yield 'Done'
        monkeypatch.setattr(runtime, 'build_model', lambda *args: FunctionModel(stream_function=model))
        e.result = await e.manager.chat(HUMAN, 'leaf', None, 'Go')
        return counts
    e.run = run
    return e


def listings(env, start=0):
    return [(agent, params.get('id')) for agent, command, params in env.calls[start:] if command == 'listDomains']


@pytest.mark.parametrize('skills', [0, 10])
async def test_a_run_asks_for_each_identity_once_however_many_skills_and_steps(env, skills):
    for number in range(skills):
        env.store.execute('INSERT INTO skills(id,creator_agent_id,name,description,text,created,updated) VALUES(?,?,?,?,?,1,1)',
                          (f's{number}', 'leaf', f's{number}', 'd', env.store.seal('t')))
    counts = await env.run(('list_skills', {}), ('list_skills', {}))
    # Before sharing: 31 calls up to the first model call (61 with ten skills), then 5 per model step.
    # Now: the agent's own tree, the Main Agent's tree for ancestry, listApis and listZones, then nothing.
    assert counts == [4, 0, 0]
    assert listings(env) == [('leaf', None), (APP_ROOT_AGENT, None)]


async def test_answers_are_shared_only_for_the_credentials_that_asked(env):
    SHARE_DOMAIN_READS.set(True)
    leaf = {'_agent_id': 'leaf', 'userid': 'human', 'type': 2}
    main = await env.service.cloud_client(await env.service.agent(APP_ROOT_AGENT))
    assert set(await env.service.domain_tree(main)) == {'main', 'middle', 'leaf'}
    with pytest.raises(PermissionError, match='outside'):
        await env.service.authorize(leaf, 'middle')
    # Replaced credentials are another identity too.
    asked = len(env.calls)
    await env.service.authorize(leaf, 'leaf')
    assert len(env.calls) == asked
    env.store.execute('UPDATE agents SET credentials=? WHERE id=?',
                      (env.store.seal({'apikey': 'leaf', 'secretkey': 'rotated'}), 'leaf'))
    await env.service.authorize(leaf, 'leaf')
    assert len(env.calls) == asked + 1


async def test_simultaneous_reads_share_one_request_and_survive_a_stopped_reader(env):
    SHARE_DOMAIN_READS.set(True)
    env.gate = asyncio.Event()
    cloud = await env.service.cloud_client(await env.service.agent('leaf'))
    readers = [asyncio.create_task(env.service.domain_tree(cloud)) for _ in range(5)]
    await asyncio.sleep(0.01)
    readers[0].cancel()
    await asyncio.sleep(0)
    env.gate.set()
    results = await asyncio.gather(*readers, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError) and all(set(r) == {'leaf'} for r in results[1:])
    assert len(listings(env)) == 1


async def test_errors_are_never_remembered_and_answers_expire(env, monkeypatch):
    SHARE_DOMAIN_READS.set(True)
    cloud = await env.service.cloud_client(await env.service.agent('leaf'))
    env.failures = [CloudError('down')]
    with pytest.raises(CloudError):
        await env.service.domain_tree(cloud)
    assert set(await env.service.domain_tree(cloud)) == {'leaf'}
    env.domains.pop('leaf')
    assert set(await env.service.domain_tree(cloud)) == {'leaf'}
    real = time.monotonic
    monkeypatch.setattr(service_module.time, 'monotonic', lambda: real() + service_module.DOMAIN_READ_SECONDS)
    assert await env.service.domain_tree(cloud) == {}


async def test_an_answer_from_before_a_change_is_not_reused_after_it(env):
    SHARE_DOMAIN_READS.set(True)
    env.gate = asyncio.Event()
    cloud = await env.service.cloud_client(await env.service.agent('leaf'))
    early = asyncio.create_task(env.service.domain_tree(cloud))
    await asyncio.sleep(0.01)  # CloudStack has answered, the answer is still on its way
    env.domains.pop('leaf')
    env.service.forget_domains()
    late = asyncio.create_task(env.service.domain_tree(cloud))
    await asyncio.sleep(0.01)
    env.gate.set()
    assert set(await early) == {'leaf'} and await late == {}
    assert await env.service.domain_tree(cloud) == {}


async def test_people_and_other_callers_outside_a_run_always_ask_cloudstack(env):
    leaf = {'_agent_id': 'leaf', 'userid': 'human', 'type': 2}
    await env.service.authorize(leaf, 'leaf')
    env.domains.pop('leaf')
    with pytest.raises(PermissionError, match='outside'):
        await env.service.authorize(leaf, 'leaf')


@pytest.mark.parametrize('lost', ['own domain', 'ancestor'])
async def test_a_change_is_refused_right_after_access_is_lost_in_cloudstack(env, lost):
    """The remembered tree still allows the model step; the action itself is checked against the current one."""
    executed = []

    async def run_vm_command(agent_id, vm_id, command, *args):
        await env.service.agent_chain(await env.service.agent(agent_id))
        executed.append(command)
        return {'executed': True, 'exit_code': 0}
    env.manager.guest.run_vm_command = run_vm_command

    def revoke(step):
        if step == 1 and lost == 'own domain':
            env.domains.pop('leaf')
        elif step == 1:
            env.domains['leaf']['parentdomainid'] = 'elsewhere'
    with pytest.raises(ValueError, match='outside your CloudStack domain|Cannot verify every ancestor'):
        await env.run(('run_vm_command', {'vm_id': 'vm', 'command': 'rm data'}), before_step=revoke)
    assert not executed


@pytest.mark.parametrize('change', ['execute', 'human', 'configuration'])
async def test_changes_made_by_the_hub_are_seen_at_once(env, change):
    SHARE_DOMAIN_READS.set(True)
    cloud = await env.service.cloud_client(await env.service.agent(APP_ROOT_AGENT))
    await env.service.domain_tree(cloud)
    env.domains.pop('leaf')
    if change == 'execute':
        await env.service.execute(APP_ROOT_AGENT, 'deleteDomain', {'id': 'leaf'})
    elif change == 'configuration':
        async with env.service.configuration_change([]):
            pass
    else:
        with pytest.raises(PermissionError, match='expired'):
            await Service.human_call(env.service, HUMAN, 'listDomains')
        assert 'leaf' in await env.service.domain_tree(cloud)
        env.store.execute('INSERT INTO sessions(token_hash,csrf,identity,expires) VALUES(?,?,?,?)',
                          ('session', 'c', env.store.seal({'sessionkey': 'k', 'cookies': {}}), time.time() + 60))
        env.service.settings.cloudstack_url = 'http://127.0.0.1:9/client/api'
        with pytest.raises(httpx.ConnectError):
            await Service.human_call(env.service, HUMAN, 'deleteDomain')
    assert 'leaf' not in await env.service.domain_tree(cloud)


async def test_a_domain_missing_from_the_tree_is_asked_for_directly(env):
    """CloudStack returns at most 500 domains per page; a remembered tree must not refuse the others."""
    SHARE_DOMAIN_READS.set(True)
    cloud = await env.service.cloud_client(await env.service.agent(APP_ROOT_AGENT))
    leaf = env.domains.pop('leaf')
    await env.service.domain_tree(cloud)
    env.domains['leaf'] = leaf
    assert (await env.service.visible_domain(cloud, 'leaf'))['level'] == 3
    assert await env.service.visible_domain(cloud, 'unknown') is None


def add_skills(env, *creators, **columns):
    for creator in creators:
        number = env.store.one('SELECT COUNT(*) AS n FROM skills WHERE builtin=0')['n']
        env.store.execute('INSERT INTO skills(id,creator_agent_id,name,description,text,created,updated) VALUES(?,?,?,?,?,1,1)',
                          (f's{number:02}', creator, f's{number:02}', 'd', env.store.seal('t')))
        for column, value in columns.items():
            env.store.execute(f'UPDATE skills SET {column}=? WHERE id=?', (value, f's{number:02}'))


async def test_a_skill_list_checks_each_creator_once(env):
    asked = []

    async def human_call(identity, command, params=None):
        asked.append((command, params.get('id')))
        return {'domain': [d for d in env.domains.values() if d['id'] == params['id']]}
    env.service.human_call = human_call
    add_skills(env, *['leaf', 'middle'] * 5)
    assert sum(not s['builtin'] for s in await env.service.list_skills(HUMAN)) == 10
    assert sorted(asked) == [('listDomains', 'leaf'), ('listDomains', 'main'), ('listDomains', 'middle')]  # main: built-in ones

    # Outside a run, as in the MCP export, an agent asks for its chains once per creator too.
    before = len(env.calls)
    await env.service.list_skills({'_agent_id': 'leaf'})
    single = len(env.calls) - before
    add_skills(env, *['leaf', 'middle'] * 5)
    await env.service.list_skills({'_agent_id': 'leaf'})
    assert len(env.calls) - before == 2 * single


async def test_a_skill_list_never_reuses_a_check_of_an_earlier_call_or_person(env):
    visible = {'human': {'leaf', 'middle'}, 'other': {'middle'}}

    async def human_call(identity, command, params=None):
        if identity['userid'] == 'broken':
            raise CloudError('down')
        return {'domain': [{'id': params['id']}] if params['id'] in visible[identity['userid']] else []}
    env.service.human_call = human_call
    add_skills(env, 'leaf', 'middle', 'leaf')
    add_skills(env, 'leaf', global_revision=1)

    async def names(userid):
        return [(s['name'], s['can_edit']) for s in await env.service.list_skills(HUMAN | {'userid': userid}) if not s['builtin']]
    everything = [('s00', True), ('s01', True), ('s02', True), ('s03', True)]
    assert await names('human') == everything
    assert await names('other') == [('s01', True), ('s03', False)]
    with pytest.raises(CloudError):
        await names('broken')
    assert await names('human') == everything
    visible['human'].discard('leaf')  # taken away in CloudStack: gone from the next list
    assert await names('human') == [('s01', True), ('s03', False)]
    env.store.execute("UPDATE agents SET enabled=0 WHERE id='middle'")
    assert await names('human') == [('s03', False)]


async def test_signed_in_people_share_connections_but_never_cookies(env, monkeypatch):
    seen, clients, create = [], [], httpx.AsyncClient

    def handle(request):
        seen.append((request.url.path, request.headers.get('cookie')))
        name = request.headers['cookie'].split('=')[1]
        return httpx.Response(302 if b'listHosts' in request.content else 200, json={'response': {'for': name}}, headers=[
            ('location', '/elsewhere'), ('set-cookie', f'JSESSIONID={name}-renewed; Path=/'), ('set-cookie', f'extra={name}; Path=/')])

    def client(**options):
        clients.append(create(transport=httpx.MockTransport(handle), **options))
        return clients[-1]
    monkeypatch.setattr(service_module.httpx, 'AsyncClient', client)
    env.service.settings.cloudstack_url = 'http://cloud/client/api'
    for name in ('anna', 'bert'):
        env.store.execute('INSERT INTO sessions(token_hash,csrf,identity,expires) VALUES(?,?,?,?)',
                          (name, 'c', env.store.seal({'sessionkey': 'k-' + name, 'cookies': {'JSESSIONID': name}}), time.time() + 60))

    async def call(name, command='listDomains'):
        return (await Service.human_call(env.service, HUMAN | {'_session': name}, command))['for']
    assert [await call(name) for name in ('anna', 'bert', 'anna')] == ['anna', 'bert', 'anna']
    assert await asyncio.gather(*(call(name) for name in ('anna', 'bert') * 5)) == ['anna', 'bert'] * 5
    await call('anna', 'listHosts')  # a redirect is an answer, not a second request
    assert seen == [('/client/api', 'JSESSIONID=' + name) for name in ('anna', 'bert', 'anna', *('anna', 'bert') * 5, 'anna')]
    assert len(clients) == 1 and not clients[0].cookies
    await env.service.close()
    assert clients[0].is_closed
    assert await call('bert') == 'bert' and len(clients) == 2  # a late call at shutdown gets a new one
    await env.service.close()
    await env.service.close()
    assert clients[1].is_closed

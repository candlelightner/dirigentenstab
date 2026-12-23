import json
from types import SimpleNamespace

import asyncssh
import pytest

from dirigentenstab import agent_setup
from dirigentenstab.service import Service
from test_cloud_service import ProvisioningCloud, add_parent, provisioning_service, store  # noqa: F401

HUMAN = {'userid': 'owner', 'type': 2, '_session': 's'}
MINIMAL = {'format': 'dirigentenstab-agent-setup', 'version': 1, 'name': 'Shared'}


class SetupCloud(ProvisioningCloud):
    machines, offerings = [], []

    async def raw(self, command, params=None):
        if command == 'listVirtualMachines':
            return {'virtualmachine': self.machines}
        if command == 'listVolumes':
            return {'volume': [{'virtualmachineid': vm['id'], 'size': 20 * 2**30} for vm in self.machines]}
        if command == 'listServiceOfferings':
            return {'serviceoffering': self.offerings}
        return await super().raw(command, params)


class Models:
    async def models(self, identity, provider_id):
        assert provider_id == 'provider'
        return ['parent-model', 'shared-model']

    async def thinking_capabilities(self, identity, provider_id, model):
        return {'options': {'default': 'Model default', 'high': 'High'}, 'source': ''}


@pytest.fixture
def env(store, monkeypatch):  # noqa: F811
    add_parent(store)
    cloud = SetupCloud()
    service = provisioning_service(store, cloud)

    async def chain(agent):
        parent = await service.agent('parent')
        return [parent] if agent['id'] == 'parent' else [parent, agent]

    async def human_call(identity, command, params=None):
        return await cloud.raw(command, params)
    service.agent_chain, service.human_call = chain, human_call
    monkeypatch.setattr(agent_setup.MCP, '_chain', lambda self, agent: chain(agent))
    return SimpleNamespace(store=store, cloud=cloud, service=service)


def add_server(env, identifier, name, tools=None):
    env.store.execute('INSERT INTO mcp_servers(id,name,url,token) VALUES(?,?,?,?)',
                      (identifier, name, f'https://{identifier}.internal.example/mcp', env.store.seal('mcp-token-value')))
    if tools is not None:
        env.store.execute('INSERT INTO mcp_assignments VALUES(?,?,?)', ('parent', identifier, json.dumps(tools)))


async def imported(env, setup, name='Imported', **changes):
    found = await agent_setup.review(env.service, Models(), HUMAN, 'parent', agent_setup.validate(setup))
    values = {'thinking': found['thinking'], 'servers': found['servers'], 'skills': found['skills'],
              'switches': {key: item['value'] for key, item in found['switches'].items() if item['allowed']}} | changes
    child, problems = await agent_setup.create(env.service, HUMAN, 'parent', name, found['model'] or None,
                                               found['prompt'] or None, **values)
    return found, await env.service.agent(child['id']), problems


async def test_export_never_contains_secrets_or_identities_of_this_installation(store):  # noqa: F811
    ids = {key: f'{n}' * 8 + '-aaaa-bbbb-cccc-' + f'{n}' * 12 for n, key in enumerate(('id', 'domain', 'account', 'user', 'mcp'), 1)}
    owner_key = asyncssh.generate_private_key('ssh-ed25519').export_public_key('openssh').decode().strip()
    private_key = asyncssh.generate_private_key('ssh-ed25519').export_private_key('openssh').decode()
    secrets = {'provider key': 'provider-key-value', 'header': 'header-value-private', 'mcp token': 'mcp-token-value',
               'api key': 'cloud-api-key-value', 'secret key': 'cloud-secret-key-value', 'named secret': 'named-secret-value',
               'provider host': 'llm.internal.example', 'mcp host': 'tools.internal.example', 'hub': 'hub.internal.example',
               'cloudstack': '10.99.0.1:8080', 'export key': 'dsk_0123456789abcdef_' + 'x' * 43,
               'owner key': owner_key.split()[1], 'private key': private_key.splitlines()[1], **ids}
    everything = ' | '.join([*secrets.values(), owner_key, 'https://llm.internal.example/v1']) + '\n' + private_key
    store.execute('INSERT INTO providers(id,name,protocol,base_url,api_key,default_model,extra_headers) VALUES(?,?,?,?,?,?,?)',
                  ('provider', 'Private provider name', 'chat', 'https://llm.internal.example/v1', store.seal(secrets['provider key']),
                   'default-model', store.seal({'X-Team': secrets['header']})))
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,provider_id,model,instructions,'
                  'enabled_secrets,shell_image) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                  (ids['id'], 'Exported', ids['domain'], ids['account'], ids['user'],
                   store.seal({'apikey': secrets['api key'], 'secretkey': secrets['secret key']}), 'provider', '',
                   'Kept prompt. ' + everything, '["DEPLOY_TOKEN"]', '{"apt": ["private-package"]}'))
    store.execute('INSERT INTO mcp_servers(id,name,url,token) VALUES(?,?,?,?)',
                  (ids['mcp'], 'Search', 'https://tools.internal.example/mcp', store.seal(secrets['mcp token'])))
    store.execute('INSERT INTO mcp_assignments VALUES(?,?,?)', (ids['id'], ids['mcp'], '["search"]'))
    store.execute('INSERT INTO secrets(name,value,updated) VALUES(?,?,0)', ('DEPLOY_TOKEN', store.seal(secrets['named secret'])))
    store.execute("INSERT INTO platform_settings VALUES('owner_ssh_public_key',?)", (owner_key,))
    store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                  ('conversation', ids['id'], 'owner', 'Private title', 1, store.seal(['private message'])))
    service = Service(store, SimpleNamespace(max_output=65536, cloudstack_url='http://10.99.0.1:8080/client/api',
                                             origin='https://hub.internal.example', cloudstack_ui_url=''))
    vm = {'domainid': ids['domain'], 'cpunumber': 2, 'memory': 4096, 'name': 'private-vm-name'}
    cloud = SetupCloud()
    cloud.machines = [{**vm, 'id': 'a'}, {**vm, 'id': 'b'}, {**vm, 'id': 'c', 'cpunumber': 8},
                      *({**vm, 'id': str(n), 'domainid': 'other', 'cpunumber': 16} for n in range(4))]

    async def chain(agent):
        return [agent]

    async def human_call(identity, command, params=None):
        return {'domain': [{'id': ids['domain']}]}

    async def cloud_client(agent):
        return cloud
    service.agent_chain, service.human_call, service.cloud_client = chain, human_call, cloud_client
    await service.save_skill(HUMAN, ids['id'], 'Deploy', 'About ' + secrets['named secret'], 'Kept skill. ' + everything)
    await service.save_skill(HUMAN, ids['id'], 'Deploy', 'Same name', 'Second')

    setup, notes = await agent_setup.export_setup(service, HUMAN, ids['id'])
    text = agent_setup.dump(setup).decode()
    for label, value in secrets.items():
        assert value not in text, label
    for value in ('Private provider name', 'DEPLOY_TOKEN', 'private-package', 'private message', 'Private title',
                  'private-vm-name', 'BEGIN OPENSSH'):
        assert value not in text
    assert set(setup) == {'format', 'version', 'name', 'prompt', 'skills', 'builtin_skills', 'tools', 'model', 'vm_size'}
    assert setup['prompt'].startswith('Kept prompt. ') and setup['skills'][0]['text'].startswith('Kept skill. ')
    # Skills of one name keep the order of their creation, so two exports name them alike.
    assert [skill['name'] for skill in setup['skills']] == ['Deploy', 'Deploy (2)']
    assert setup['skills'][1]['text'] == 'Second'
    assert setup['tools'] == {'request_escalation': True, 'owner_ssh_public_key': True,
                              'mcp_servers': [{'name': 'Search', 'tools': ['search']}]}
    assert setup['model'] == {'name': 'default-model', 'thinking': 'default'}
    assert setup['vm_size'] == {'cpu': 2, 'memory_mib': 4096, 'disk_gib': 20}
    assert any('[redacted]' in note for note in notes)
    assert agent_setup.parse(text.encode()) == setup


async def test_export_and_import_are_refused_to_agents_and_outside_the_persons_domain(env):
    agent = {'_agent_id': 'parent', 'userid': 'owner', 'type': 2}
    for call in (agent_setup.export_setup(env.service, agent, 'parent'),
                 agent_setup.review(env.service, Models(), agent, 'parent', MINIMAL),
                 agent_setup.create(env.service, agent, 'parent', 'Child')):
        with pytest.raises(PermissionError):
            await call

    async def no_domains(identity, command, params=None):
        return {'domain': []}
    env.service.human_call = no_domains
    for call in (agent_setup.export_setup(env.service, HUMAN, 'parent'),
                 agent_setup.review(env.service, Models(), HUMAN, 'parent', MINIMAL),
                 agent_setup.create(env.service, HUMAN, 'parent', 'Child')):
        with pytest.raises(PermissionError, match='outside your CloudStack domain'):
            await call
    assert not env.store.all('SELECT * FROM provisioning')


async def test_export_takes_shared_skills_but_not_those_of_descendants(env):
    env.store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                      ('child', 'Child', 'child-domain', 'a', 'u', env.store.seal({})))
    env.cloud.domains.append({'id': 'child-domain'})
    await env.service.save_skill(HUMAN, 'parent', 'Own', 'Own', 'Own')
    await env.service.save_skill(HUMAN, 'child', 'Of the child', 'Child', 'Child')
    shared = await env.service.save_skill(HUMAN, 'child', 'Global', 'Global', 'Global')
    env.store.execute('UPDATE skills SET global_revision=revision WHERE id=?', (shared['id'],))
    setup, _ = await agent_setup.export_setup(env.service, HUMAN, 'parent')
    assert [skill['name'] for skill in setup['skills']] == ['Global', 'Own']
    assert 'vm_size' not in setup


@pytest.mark.parametrize('change,message', [
    ({'format': 'other'}, 'not a Dirigentenstab agent setup'),
    ({'version': 2, 'future': 1}, 'format version 2.*Update Dirigentenstab'),
    ({'version': True}, 'no valid format version'),
    ({'api_key': 'x'}, 'unknown field'),
    ({'name': 'a\u202eb'}, 'invisible'),
    ({'name': ' '}, 'empty'),
    ({'prompt': 'x' * 32001}, 'at most 32000'),
    ({'prompt': 'visible\U000e0041'}, 'invisible'),
    ({'prompt': '\ud800'}, 'invisible'),
    ({'prompt': 5}, 'must be text'),
    ({'skills': [{'name': 'A', 'description': 'd', 'text': 't', 'id': '1'}]}, 'unknown field'),
    ({'skills': [{'name': 'A', 'description': 'd'}]}, 'lacks the field text'),
    ({'skills': [{'name': n, 'description': 'd', 'text': 't'} for n in ('A', 'a')]}, 'name twice'),
    ({'skills': [{'name': 'A', 'description': 'd', 'text': 't'}] * 51}, 'at most 50'),
    ({'tools': {'request_escalation': 1}}, 'true or false'),
    ({'tools': {'mcp_servers': [{'name': 'S', 'tools': 'all', 'url': 'https://x'}]}}, 'unknown field'),
    ({'tools': {'mcp_servers': [{'name': 'S', 'tools': ['*']}]}}, 'invalid tool name'),
    ({'model': {'provider': 'x'}}, 'unknown field'),
    ({'model': {'thinking': '../x'}}, 'thinking level'),
    ({'vm_size': {'cpu': 1.5, 'memory_mib': 1}}, 'whole number'),
    ({'vm_size': {'cpu': 1, 'memory_mib': 1, 'offering': 'id'}}, 'unknown field'),
])
def test_invalid_files_are_refused_with_a_clear_sentence(change, message):
    with pytest.raises(ValueError, match=message):
        agent_setup.parse(json.dumps({**MINIMAL, **change}).encode())


@pytest.mark.parametrize('data,message', [
    pytest.param(b'\xff\xfe', 'readable JSON', id='not-utf8'),
    pytest.param(b'[' * 100000, 'readable JSON', id='nested-too-deep'), (b'{"format": NaN}', 'readable JSON'),
    (b'{"format": "x", "format": "dirigentenstab-agent-setup"}', 'readable JSON'), (b'[]', 'not a Dirigentenstab'),
    pytest.param(b' ' * (1024 * 1024 + 1), 'larger than 1024 KiB', id='too-large')])
def test_unreadable_files_are_refused(data, message):
    with pytest.raises(ValueError, match=message):
        agent_setup.parse(data)


async def test_import_applies_the_file_and_lists_what_is_missing(env):
    add_server(env, 's1', 'Search', ['search', 'extract'])
    add_server(env, 's2', 'Files', ['read'])
    env.cloud.offerings = [{'id': 'local-id', 'name': 'Medium', 'cpunumber': 2, 'memory': 4096}]
    found, child, problems = await imported(env, {
        **MINIMAL, 'prompt': 'Shared prompt', 'builtin_skills': ['from-the-future'],
        'skills': [{'name': 'Report', 'description': 'Write it', 'text': '<b>Steps</b>'}],
        'tools': {'request_escalation': False, 'mcp_servers': [
            {'name': 'Search', 'tools': ['search', 'crawl']}, {'name': 'Elsewhere', 'tools': 'all'}]},
        'model': {'name': 'shared-model', 'thinking': 'high'}, 'vm_size': {'cpu': 2, 'memory_mib': 4096}})
    assert problems == [] and found['offering'] == 'Medium'
    notes = ' '.join(found['notes'])
    for part in ('"Elsewhere" is not set up here', 'not allowed for the parent: crawl', 'from-the-future', 'MCP server Files'):
        assert part in notes
    assert (child['model'], child['instructions'], child['thinking'], child['provider_id']) == (
        'shared-model', 'Shared prompt', 'high', 'provider')
    assert (child['escalation_requests_enabled'], child['owner_ssh_key_enabled']) == (0, 1)
    tools = {row['server_id']: row['tools'] for row in env.store.all('SELECT * FROM mcp_assignments WHERE agent_id=?', (child['id'],))}
    assert tools == {'s1': '["search"]', 's2': '["read"]'}
    assert len(env.store.all('SELECT * FROM mcp_servers')) == 2
    skill = env.store.one('SELECT * FROM skills')
    assert (skill['creator_agent_id'], skill['name'], env.store.open(skill['text'])) == (child['id'], 'Report', '<b>Steps</b>')
    assert skill['global_revision'] is None


async def test_import_cannot_widen_what_the_parent_allows(env):
    add_server(env, 's1', 'Search', ['search'])
    add_server(env, 's2', 'Disabled', ['*'])
    env.store.execute('UPDATE agents SET escalation_requests_enabled=0,owner_ssh_key_enabled=0,enabled_mcp_servers=?', ('["s1"]',))
    setup = {**MINIMAL, 'tools': {'request_escalation': True, 'owner_ssh_public_key': True, 'mcp_servers': [
        {'name': 'Search', 'tools': ['search', 'delete']}, {'name': 'Disabled', 'tools': 'all'}]},
        'model': {'name': 'elsewhere', 'thinking': 'high'}}
    found, child, problems = await imported(env, setup)
    assert found['switches'] == {key: {'value': False, 'allowed': False} for key in agent_setup.SWITCHES}
    assert [server['tools'] for server in found['servers']] == [['search']]
    assert child['model'] == 'parent-model' and child['thinking'] == 'default' and problems == []
    policy = agent_setup.MCP(env.service)
    chain = await env.service.agent_chain(child)
    assert policy._effective(chain, 's1') == {'search'} and policy._effective(chain, 's2') == set()
    # Choices that did not come from the review meet the checks of the ordinary functions.
    for server in ({'id': 's1', 'tools': ['delete'], 'enabled': True}, {'id': 's2', 'tools': ['read'], 'enabled': True}):
        with pytest.raises(PermissionError, match='cannot widen'):
            await agent_setup.create(env.service, HUMAN, 'parent', 'Wider', servers=[server])
    assert not env.store.one("SELECT 1 FROM provisioning WHERE name='Wider'")


async def test_import_reports_a_switch_the_parent_forbids_and_keeps_the_agent(env):
    env.store.execute('UPDATE agents SET escalation_requests_enabled=0')
    child, problems = await agent_setup.create(env.service, HUMAN, 'parent', 'Child', switches={'request_escalation': True})
    assert len(problems) == 1 and 'cannot widen' in problems[0]
    access = await env.service.escalation_access(await env.service.agent(child['id']))
    assert access['enabled'] is False


async def test_import_can_switch_a_server_off(env):
    add_server(env, 's1', 'Search', ['search'])
    add_server(env, 's2', 'Files', ['read'])
    found = await agent_setup.review(env.service, Models(), HUMAN, 'parent', {
        **MINIMAL, 'tools': {'mcp_servers': [{'name': 'Search', 'tools': 'all'}]}})
    child, _ = await agent_setup.create(env.service, HUMAN, 'parent', 'Child', servers=[{**found['servers'][0], 'enabled': False}])
    assert (await env.service.agent(child['id']))['enabled_mcp_servers'] == '["s2"]'


async def test_import_keeps_existing_skills_and_agents(env):
    shared = await env.service.save_skill(HUMAN, 'parent', 'Global', 'Same', 'Same')
    env.store.execute('UPDATE skills SET global_revision=revision WHERE id=?', (shared['id'],))
    await env.service.save_skill(HUMAN, 'parent', 'Report', 'Mine', 'My text')
    skills = [{'name': 'Global', 'description': 'Same', 'text': 'Same'},
              {'name': 'report', 'description': 'Theirs', 'text': 'Their text'},
              {'name': 'report (2)', 'description': 'Theirs', 'text': 'Another'}]
    found, child, problems = await imported(env, {**MINIMAL, 'skills': skills})
    assert [skill['name'] for skill in found['skills']] == ['report (3)', 'report (2)'] and problems == []
    assert {(row['name'], env.store.open(row['text'])) for row in env.store.all('SELECT name,text FROM skills')} == {
        ('Global', 'Same'), ('Report', 'My text'), ('report (3)', 'Their text'), ('report (2)', 'Another')}
    before = env.store.all('SELECT * FROM agents ORDER BY id')
    with pytest.raises(ValueError, match='already exists here'):
        await agent_setup.create(env.service, HUMAN, 'parent', 'Other', skills=[skills[1]])
    with pytest.raises(ValueError, match='already exists under Parent'):
        await agent_setup.create(env.service, HUMAN, 'parent', 'Imported', None, 'Replaced')
    with pytest.raises(ValueError, match='short subgroup name'):
        await agent_setup.create(env.service, HUMAN, 'parent', '../x')
    assert env.store.all('SELECT * FROM agents ORDER BY id') == before


async def test_resumed_import_uses_the_texts_confirmed_last(env):
    env.cloud.fail_after = 'createDomain'
    with pytest.raises(Exception, match='Response lost'):
        await agent_setup.create(env.service, HUMAN, 'parent', 'Child', None, 'First')
    child, problems = await agent_setup.create(env.service, HUMAN, 'parent', 'Child', None, 'Second')
    assert (await env.service.agent(child['id']))['instructions'] == 'Second' and problems == []


def test_no_agent_tool_offers_setups():
    from pathlib import Path
    for name in ('runtime.py', 'mcp_export.py', 'service.py'):
        assert 'agent_setup' not in (Path(agent_setup.__file__).parent / name).read_text()

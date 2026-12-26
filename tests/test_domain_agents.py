"""Agents outside the Main Agent's domain and below domains without an agent, against a CloudStack with native scopes."""
import asyncio
import importlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from dirigentenstab import service as service_module
from dirigentenstab.cloud import CloudError
from dirigentenstab.limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT, check_vm_policy
from dirigentenstab.mcp import MCP
from dirigentenstab.service import SHARE_DOMAIN_READS, Service
from dirigentenstab.store import Store

OWNER = {'userid': 'owner', 'type': 1, '_session': 's', 'domain': 'root'}


class Zone:
    """One CloudStack: every caller sees only its own domain and the domains below it."""

    def __init__(self):
        self.domains, self.accounts, self.keys, self.calls = {}, {}, {}, []
        self.lose_answer_of = None  # the change is made, its answer never arrives
        for name, parent in (('root', None), ('agents', 'root'), ('team', 'agents'), ('plain', 'agents'), ('sub', 'plain'),
                             ('plain2', 'agents'), ('eng', 'root'), ('lab', 'eng'), ('bench', 'lab'), ('sales', 'root')):
            self.domains[name] = {'id': name, 'name': name, 'level': self.domains[parent]['level'] + 1 if parent else 0,
                                  'path': self.domains[parent]['path'] + '/' + name if parent else 'ROOT',
                                  **({'parentdomainid': parent} if parent else {'name': 'ROOT'}),
                                  'gpulimit': 'Unlimited', 'gputotal': 0}

    def account(self, name, domain, kind=2):
        user = {'id': 'user-' + name, 'username': name, 'account': name, 'accountid': 'account-' + name, 'domainid': domain,
                'state': 'enabled'}
        self.accounts[name] = {'id': 'account-' + name, 'name': name, 'domainid': domain, 'accounttype': kind,
                               'state': 'enabled', 'user': [user]}
        return self.accounts[name]

    def key(self, account, name):
        user, number = account['user'][0], str(len(self.keys))
        self.keys['key-' + number] = {'id': 'key-' + number, 'name': name, 'apikey': 'api-key-' + number,
                                      'secretkey': 'secret-key-' + number, 'userid': user['id'], 'accountid': account['id'],
                                      'domainid': account['domainid'], 'state': 'Enabled'}
        return self.keys['key-' + number]

    def scope(self, domain_id):
        found = {domain_id} & set(self.domains)
        while more := {d['id'] for d in self.domains.values() if d.get('parentdomainid') in found} - found:
            found |= more
        return found

    async def call(self, caller, command, params):
        params = params or {}
        self.calls.append((caller, command, dict(params)))
        await asyncio.sleep(0)
        visible = self.scope(caller)
        if command == 'listDomains':
            wanted = params.get('id')
            if wanted and wanted not in self.domains:
                raise CloudError('CloudStack error 431: unknown id', rejected=True)
            if wanted and wanted not in visible:
                raise CloudError('CloudStack error 531: no permission for this domain', rejected=True)
            return {'domain': [dict(d) for d in self.domains.values() if d['id'] in visible and wanted in (None, d['id'])
                               and params.get('name') in (None, d['name'])]}
        accounts = [a for a in self.accounts.values() if a['domainid'] in visible]
        if command == 'listAccounts':
            return {'account': [a for a in accounts if params.get('id') in (None, a['id'])
                                and params.get('name') in (None, a['name']) and params.get('domainid') in (None, a['domainid'])]}
        if command == 'listUsers':
            return {'user': [u for a in accounts for u in a['user'] if params.get('id') in (None, u['id'])
                             and params.get('account') in (None, u['account'])]}
        if command == 'listUserKeys':
            return {'userapikey': [k for k in self.keys.values() if k['userid'] == params['userid']]}
        if command == 'listServiceOfferings':
            return {'serviceoffering': [{'id': 'gpu', 'gpucount': 1, 'vgpuprofileid': 'p'}]}
        if command == 'createDomain':
            assert params['parentdomainid'] in visible
            parent, new = self.domains[params['parentdomainid']], 'new-' + str(len(self.domains))
            self.domains[new] = {'id': new, 'name': params['name'], 'level': parent['level'] + 1, 'parentdomainid': parent['id'],
                                 'path': parent['path'] + '/' + params['name']}
            answer = {'domain': self.domains[new]}
        elif command == 'createAccount':
            assert params['domainid'] in visible and params['account'] not in self.accounts
            answer = {'account': self.account(params['account'], params['domainid'], params['accounttype'])}
        elif command == 'registerUserKeys':
            account = next(a for a in accounts if a['user'][0]['id'] == params['id'])
            answer = {'userkeys': self.key(account, params['name'])}
        elif command == 'deleteUserKeys':
            del self.keys[params['keypairid']]
            answer = {'success': True}
        else:
            raise AssertionError(command)
        if self.lose_answer_of == command:
            self.lose_answer_of = None
            raise CloudError('The answer was lost')
        return answer

    def changes(self):
        return [command for _, command, _ in self.calls if not command.startswith('list')]


@pytest.fixture(params=[False, True], ids=['fresh-reads', 'shared-reads'])
def env(request, tmp_path, monkeypatch):
    key = tmp_path / 'key'
    key.write_bytes(Fernet.generate_key())
    store, zone = Store(str(tmp_path / 'state.db'), str(key)), Zone()
    for provider in ('a-first', 'b-second'):
        store.execute('INSERT INTO providers(id,name,protocol,base_url,api_key,default_model) VALUES(?,?,?,?,?,?)',
                      (provider, provider, 'chat', 'http://inference/v1', store.seal('provider-secret'), provider + '-model'))

    class Cloud:
        def __init__(self, settings, credentials):
            self.credentials = credentials

        async def raw(self, command, params=None):
            key = zone.keys.get(self.credentials['id'])
            if not key or key['secretkey'] != self.credentials['secretkey']:
                raise CloudError('CloudStack error 401: unknown key', rejected=True)
            return await zone.call(key['domainid'], command, params)
    monkeypatch.setattr(service_module, 'Cloud', Cloud)
    service = Service(store, SimpleNamespace(max_output=65536))

    async def human_call(identity, command, params=None):
        return await zone.call(identity['domain'], command, params)
    service.human_call = human_call

    def add(agent_id, domain, parent=None, **columns):
        """An agent as provisioning leaves it, with its row in the journal."""
        account = zone.account('ds-' + agent_id, domain, 1 if agent_id == GLOBAL_ADMIN_AGENT else 2)
        pair = {k: v for k, v in zone.key(account, 'k').items() if k in ('id', 'apikey', 'secretkey')}
        columns = {'id': agent_id, 'name': agent_id, 'domain_id': domain, 'account_id': account['id'],
                   'user_id': account['user'][0]['id'], 'credentials': store.seal(pair), 'provider_id': 'b-second',
                   'model': agent_id + '-model', 'instructions': agent_id + ' prompt', **columns}
        store.execute(f'INSERT INTO agents({",".join(columns)}) VALUES({",".join("?" * len(columns))})', tuple(columns.values()))
        store.execute("INSERT INTO provisioning(id,parent_id,name,domain_id,model,instructions,phase,updated) "
                      "VALUES(?,?,?,?,'','','complete',1)", (agent_id, parent, agent_id, domain))

    async def chain(agent_id):
        return [member['id'] for member in await service.agent_chain(await service.agent(agent_id))]
    token = SHARE_DOMAIN_READS.set(request.param)
    add(APP_ROOT_AGENT, 'agents')
    yield SimpleNamespace(store=store, zone=zone, service=service, add=add, chain=chain, shared=request.param, key=key)
    SHARE_DOMAIN_READS.reset(token)


# 1. Which agents are the ancestors

async def test_domains_without_an_agent_are_skipped_inside_the_main_agents_domain(env):
    env.add('sub-agent', 'sub', APP_ROOT_AGENT)
    assert await env.chain('sub-agent') == [APP_ROOT_AGENT, 'sub-agent']


async def test_outside_the_main_agents_domain_global_admin_is_the_last_ancestor(env):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('eng-agent', 'eng')  # as releases up to 0.1.46 recorded it: no parent
    env.add('bench-agent', 'bench', 'eng-agent')
    assert await env.chain('eng-agent') == [GLOBAL_ADMIN_AGENT, 'eng-agent']
    assert await env.chain('bench-agent') == [GLOBAL_ADMIN_AGENT, 'eng-agent', 'bench-agent']


@pytest.mark.parametrize('global_admin', ['missing', 'revoked'])
async def test_without_global_admin_an_agent_outside_fails_closed(env, global_admin):
    if global_admin == 'revoked':
        env.add(GLOBAL_ADMIN_AGENT, 'root', enabled=0)
    env.add('eng-agent', 'eng')
    env.add('sub-agent', 'sub', APP_ROOT_AGENT)
    with pytest.raises(PermissionError, match='every ancestor.*Global Admin'):
        await env.chain('eng-agent')
    with pytest.raises(PermissionError, match='every ancestor.*Global Admin'):
        await check_vm_policy(env.service, await env.service.agent('eng-agent'), {'serviceofferingid': 'gpu'})
    assert await env.chain('sub-agent') == [APP_ROOT_AGENT, 'sub-agent']  # inside, Global Admin is not needed


@pytest.mark.parametrize('place', ['inside', 'outside'])
async def test_a_revoked_agent_in_the_middle_is_never_skipped(env, place):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    middle, leaf = ('plain', 'sub') if place == 'inside' else ('lab', 'bench')
    env.add('middle-agent', middle)
    env.add('leaf-agent', leaf, 'middle-agent')
    assert (await env.chain('leaf-agent'))[1:] == ['middle-agent', 'leaf-agent']
    env.store.execute("UPDATE agents SET enabled=0 WHERE id='middle-agent'")  # what revoke_agent stores
    with pytest.raises(PermissionError, match='every ancestor'):
        await env.chain('leaf-agent')


async def test_a_revoked_main_agent_is_never_replaced_by_global_admin(env):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('sub-agent', 'sub', APP_ROOT_AGENT)
    env.store.execute('UPDATE agents SET enabled=0 WHERE id=?', (APP_ROOT_AGENT,))
    with pytest.raises(PermissionError, match='every ancestor'):
        await env.chain('sub-agent')
    with pytest.raises(PermissionError, match='every ancestor'):
        await check_vm_policy(env.service, await env.service.agent('sub-agent'), {'serviceofferingid': 'gpu'})


async def test_lost_main_agent_keys_block_its_descendants_but_nobody_else(env):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('sub-agent', 'sub', APP_ROOT_AGENT)
    env.add('eng-agent', 'eng')
    env.zone.keys = {k: v for k, v in env.zone.keys.items() if v['domainid'] != 'agents'}
    with pytest.raises(PermissionError, match='every ancestor'):
        await env.chain('sub-agent')
    with pytest.raises(PermissionError, match='every ancestor'):
        await check_vm_policy(env.service, await env.service.agent('sub-agent'), {'serviceofferingid': 'gpu'})
    assert await env.chain('eng-agent') == [GLOBAL_ADMIN_AGENT, 'eng-agent']


async def test_an_outage_is_reported_as_one_and_not_as_missing_access(env, monkeypatch):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('sub-agent', 'sub', APP_ROOT_AGENT)

    async def down(*args):
        raise CloudError('CloudStack could not be reached')
    monkeypatch.setattr(env.zone, 'call', down)
    with pytest.raises(CloudError, match='could not be reached'):
        await env.chain('sub-agent')


@pytest.mark.parametrize('damage', ['level', 'level-type', 'cycle', 'missing'])
@pytest.mark.parametrize('leaf,skipped', [('sub', 'plain'), ('bench', 'lab')])
async def test_a_skipped_domain_is_verified_like_every_other(env, leaf, skipped, damage):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('leaf-agent', leaf)
    top = env.zone.domains[skipped]['parentdomainid']
    if damage == 'level':
        env.zone.domains[skipped]['level'] += 1
    elif damage == 'level-type':
        env.zone.domains[skipped]['level'] = None
    elif damage == 'cycle':
        env.zone.domains[skipped]['parentdomainid'] = leaf
        env.zone.scope = lambda domain: set(env.zone.domains)
    else:
        env.zone.domains.pop(skipped)
        env.zone.scope = lambda domain: set(env.zone.domains)
    if damage == 'missing':
        with pytest.raises((PermissionError, CloudError)):
            await env.chain('leaf-agent')
    else:
        with pytest.raises(PermissionError, match='ancestor|depth'):
            await env.chain('leaf-agent')
    assert top in env.zone.domains


async def test_a_domain_moved_in_cloudstack_changes_the_ancestors_whatever_was_recorded(env):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('sub-agent', 'sub', APP_ROOT_AGENT)
    env.zone.domains['plain'].update(parentdomainid='eng')
    assert await env.chain('sub-agent') == [GLOBAL_ADMIN_AGENT, 'sub-agent']


# 2. What inheritance and management make of it

async def test_every_allowance_outside_is_bounded_by_global_admin(env):
    env.add(GLOBAL_ADMIN_AGENT, 'root', enabled_providers=json.dumps(['b-second']), enabled_secrets=json.dumps(['ONE']))
    env.add('eng-agent', 'eng', enabled_secrets=json.dumps(['ONE', 'TWO']))
    for name in ('ONE', 'TWO'):
        env.service.save_secret(OWNER, name, 'secret-value')
    eng = await env.service.agent('eng-agent')
    assert await env.service.effective_providers(eng) == {'b-second'}
    assert await env.service.effective_secrets(eng) == {'ONE'}
    assert (await env.service.escalation_access(eng))['enabled']
    mcp = MCP(env.service)
    server = await mcp.save_server(OWNER, 'Search', 'https://search.example/mcp')
    await mcp.assign(OWNER, GLOBAL_ADMIN_AGENT, server, ['search'])
    with pytest.raises(PermissionError, match='cannot widen'):
        await mcp.assign(OWNER, 'eng-agent', server, ['fetch'])
    await mcp.assign(OWNER, 'eng-agent', server, ['search'])
    assert (await mcp.bindings(OWNER, 'eng-agent'))[0]['tools'] == ['search']
    env.store.execute('UPDATE agents SET escalation_requests_enabled=0,owner_ssh_key_enabled=0 WHERE id=?', (GLOBAL_ADMIN_AGENT,))
    assert not (await env.service.escalation_access(eng))['enabled']
    assert not (await env.service.owner_ssh_key_access(eng))['enabled']


async def test_only_true_ancestors_manage_an_agent(env):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('team-agent', 'team', APP_ROOT_AGENT)
    env.add('sub-agent', 'sub', APP_ROOT_AGENT)
    env.add('eng-agent', 'eng')
    env.add('bench-agent', 'bench', 'eng-agent')
    env.add('sales-agent', 'sales')
    allowed = {(APP_ROOT_AGENT, 'team-agent'), (APP_ROOT_AGENT, 'sub-agent'), ('eng-agent', 'bench-agent')}
    agents = [APP_ROOT_AGENT, 'team-agent', 'sub-agent', 'eng-agent', 'bench-agent', 'sales-agent']
    for actor in agents:
        for target in agents:
            if actor == target:
                continue
            change = env.service.configure_agent(actor, target, {'model': 'changed'})
            if (actor, target) in allowed:
                await change
            else:
                with pytest.raises((PermissionError, CloudError)):
                    await change
    await env.service.configure_agent(GLOBAL_ADMIN_AGENT, 'eng-agent', {'model': 'global'})


async def test_skills_reach_agents_below_a_domain_without_one_but_never_past_a_revoked_agent(env):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('sub-agent', 'sub', APP_ROOT_AGENT)
    env.add('eng-agent', 'eng')
    env.add('bench-agent', 'bench', 'eng-agent')

    async def shareable(creator):
        env.store.execute('INSERT OR IGNORE INTO skills(id,creator_agent_id,name,description,text,created,updated) '
                          'VALUES(?,?,?,?,?,1,1)', (creator, creator, creator, 'd', env.store.seal('text')))
        skill = await env.service.get_skill(OWNER, creator)
        return {agent['id'] for agent in skill['shareable_agents']}
    assert await shareable(APP_ROOT_AGENT) == {'sub-agent'}
    assert await shareable('eng-agent') == {'bench-agent'}
    assert await shareable(GLOBAL_ADMIN_AGENT) == {'eng-agent', 'bench-agent'}
    env.add('lab-agent', 'lab', enabled=0)
    assert await shareable('eng-agent') == set()
    assert await shareable(GLOBAL_ADMIN_AGENT) == {'eng-agent'}


async def test_a_deleted_domain_hides_only_its_own_agents_skills(env, monkeypatch):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('plain-agent', 'plain', APP_ROOT_AGENT)
    env.add('sub-agent', 'sub', 'plain-agent')
    for skill, creator, shared in (('kept', 'plain-agent', None), ('hidden', 'sub-agent', None), ('global', 'sub-agent', 1)):
        env.store.execute('INSERT INTO skills(id,creator_agent_id,name,description,text,created,updated,global_revision) '
                          "VALUES(?,?,?,'d',?,1,1,?)", (skill, creator, skill, env.store.seal('text'), shared))
    readers = (OWNER, {'_agent_id': APP_ROOT_AGENT, 'userid': 'owner', 'type': 2},
               {'_agent_id': 'plain-agent', 'userid': 'owner', 'type': 2})

    async def names(reader):
        env.service.forget_domains()
        return {skill['name'] for skill in await env.service.list_skills(reader) if not skill['builtin']}
    for reader in readers:
        assert await names(reader) == {'kept', 'hidden', 'global'}
    del env.zone.domains['sub']
    for reader in readers:
        assert await names(reader) == {'kept', 'global'}

    async def down(*args):
        raise CloudError('CloudStack could not be reached')
    monkeypatch.setattr(env.zone, 'call', down)
    for reader in readers:
        with pytest.raises(CloudError, match='could not be reached'):
            await names(reader)


async def test_gpu_quotas_outside_are_read_by_global_admin(env):
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('bench-agent', 'bench')
    bench = await env.service.agent('bench-agent')
    await check_vm_policy(env.service, bench, {'serviceofferingid': 'gpu'})
    env.zone.domains['eng']['gpulimit'] = 0
    with pytest.raises(PermissionError, match='exceeded in ancestor domain eng'):
        await check_vm_policy(env.service, bench, {'serviceofferingid': 'gpu'})


# 3. Add agent here

async def test_add_agent_outside_uses_defaults_and_not_global_admins_settings(env):
    env.add(GLOBAL_ADMIN_AGENT, 'root', thinking='high')
    child = await env.service.add_domain_agent(OWNER, 'eng', 'Engineering')
    row = await env.service.agent(child['id'])
    assert (row['provider_id'], row['model'], row['thinking']) == ('a-first', 'a-first-model', 'default')
    assert row['instructions'] == service_module.DEFAULT_INSTRUCTIONS
    assert await env.chain(child['id']) == [GLOBAL_ADMIN_AGENT, child['id']]
    below = await env.service.add_domain_agent(OWNER, 'bench', 'Bench')
    assert await env.chain(below['id']) == [GLOBAL_ADMIN_AGENT, child['id'], below['id']]
    assert (await env.service.agent(below['id']))['provider_id'] == 'a-first'
    created = await env.service.create_subgroup(child['id'], 'Child')
    assert await env.chain(created['id']) == [GLOBAL_ADMIN_AGENT, child['id'], created['id']]


@pytest.mark.parametrize('allowed', ['b-second', None])
async def test_add_agent_without_a_parent_starts_with_a_provider_its_ancestors_allow(env, allowed):
    enabled = json.dumps([allowed] if allowed else [])
    env.add(GLOBAL_ADMIN_AGENT, 'root', enabled_providers=enabled)
    env.store.execute('UPDATE agents SET enabled_providers=? WHERE id=?', (enabled, APP_ROOT_AGENT))
    outside = await env.service.add_domain_agent(OWNER, 'eng', 'Engineering')
    human = {'userid': 'admin', 'type': 2, '_session': 's', 'domain': 'plain'}  # does not see the Main Agent
    inside = await env.service.add_domain_agent(human, 'sub', 'Sub')
    for child in (outside, inside):
        row = await env.service.agent(child['id'])
        assert (row['provider_id'], row['model']) == (allowed, 'b-second-model' if allowed else '')


@pytest.mark.parametrize('global_admin', ['missing', 'revoked'])
async def test_add_agent_outside_is_refused_before_any_change_without_global_admin(env, global_admin):
    if global_admin == 'revoked':
        env.add(GLOBAL_ADMIN_AGENT, 'root', enabled=0)
    with pytest.raises(PermissionError) as refusal:
        await env.service.add_domain_agent(OWNER, 'eng', 'Engineering')
    # The command cannot bring back a revoked Global Admin, so it is named only where it helps.
    assert ('provision-global-admin' in str(refusal.value)) == (global_admin == 'missing')
    assert ('revoked, which is final' in str(refusal.value)) == (global_admin == 'revoked')
    assert env.zone.changes() == []
    assert not env.store.one("SELECT 1 FROM provisioning WHERE name='Engineering'")
    await env.service.add_domain_agent(OWNER, 'sub', 'Inside')  # does not need it


@pytest.mark.parametrize('phase', ['complete', 'cleaning-credentials'])
async def test_a_revoked_global_admin_is_not_set_up_again_and_the_refusal_says_so(env, phase):
    env.add(GLOBAL_ADMIN_AGENT, 'root', enabled=0)
    env.store.execute('UPDATE provisioning SET phase=? WHERE id=?', (phase, GLOBAL_ADMIN_AGENT))
    with pytest.raises(PermissionError, match='Global Admin was revoked, which is final'):
        await env.service.provision_global_admin(OWNER)
    assert env.zone.calls == []
    assert not env.store.one('SELECT enabled FROM agents WHERE id=?', (GLOBAL_ADMIN_AGENT,))['enabled']


async def test_add_agent_below_a_revoked_agent_is_refused_before_any_change(env):
    env.add('plain-agent', 'plain', APP_ROOT_AGENT, enabled=0)
    with pytest.raises(PermissionError, match='every ancestor'):
        await env.service.add_domain_agent(OWNER, 'sub', 'Sub')
    assert env.zone.changes() == []


async def test_a_domain_administrator_is_not_shown_settings_of_an_ancestor_outside_their_view(env):
    human = {'userid': 'admin', 'type': 2, '_session': 's', 'domain': 'plain'}
    child = await env.service.add_domain_agent(human, 'sub', 'Sub')
    assert (await env.service.agent(child['id']))['instructions'] == service_module.DEFAULT_INSTRUCTIONS
    assert await env.chain(child['id']) == [APP_ROOT_AGENT, child['id']]


async def test_the_same_name_in_two_domains_below_the_same_ancestor(env):
    first = await env.service.add_domain_agent(OWNER, 'plain', 'Helper')
    second = await env.service.add_domain_agent(OWNER, 'plain2', 'Helper')
    subgroup = await env.service.create_subgroup(APP_ROOT_AGENT, 'Helper')
    assert len({first['id'], second['id'], subgroup['id']}) == 3
    assert [first['domain_id'], second['domain_id']] == ['plain', 'plain2']
    assert env.zone.domains[subgroup['domain_id']]['parentdomainid'] == 'agents'
    # The name still identifies the subgroup, and only it, for a repeated request.
    assert (await env.service.create_subgroup(APP_ROOT_AGENT, 'Helper'))['id'] == subgroup['id']
    assert env.zone.changes().count('createDomain') == 1 and env.zone.changes().count('createAccount') == 3


@pytest.mark.parametrize('command', ['createDomain', 'createAccount', 'registerUserKeys'])
async def test_an_interrupted_subgroup_continues_beside_a_domain_agent_of_the_same_name(env, command):
    await env.service.add_domain_agent(OWNER, 'plain', 'Helper')
    before = len(env.zone.domains), len(env.zone.accounts)
    env.zone.lose_answer_of = command
    with pytest.raises(CloudError, match='lost'):
        await env.service.create_subgroup(APP_ROOT_AGENT, 'Helper')
    assert 'same parent and name' in env.store.one('SELECT error FROM provisioning WHERE error IS NOT NULL')['error']
    created = await env.service.create_subgroup(APP_ROOT_AGENT, 'Helper')
    assert created['domain_id'] != 'plain'
    assert (len(env.zone.domains), len(env.zone.accounts)) == (before[0] + 1, before[1] + 1)


@pytest.mark.parametrize('command', ['createAccount', 'registerUserKeys'])
async def test_an_interrupted_domain_agent_continues_in_its_own_domain(env, command):
    env.zone.lose_answer_of = command
    with pytest.raises(CloudError, match='lost'):
        await env.service.add_domain_agent(OWNER, 'plain', 'Helper')
    assert 'on the same domain' in env.store.one("SELECT error FROM provisioning WHERE name='Helper'")['error']
    other = await env.service.add_domain_agent(OWNER, 'plain2', 'Helper')
    again = await env.service.add_domain_agent(OWNER, 'plain', 'Helper')
    assert (again['domain_id'], other['domain_id']) == ('plain', 'plain2')
    assert env.zone.changes().count('createAccount') == 2


async def test_a_domain_agent_interrupted_during_key_cleanup_can_be_finished(env, monkeypatch):
    async def fail(*args):
        raise CloudError('The answer was lost')
    with monkeypatch.context() as patch:
        patch.setattr(env.service, '_cleanup_credentials', fail)
        with pytest.raises(CloudError):
            await env.service.add_domain_agent(OWNER, 'plain', 'Helper')
    child = await env.service.add_domain_agent(OWNER, 'plain', 'Helper')
    assert env.store.one('SELECT phase FROM provisioning WHERE id=?', (child['id'],))['phase'] == 'complete'
    with pytest.raises(ValueError, match='already has an agent'):
        await env.service.add_domain_agent(OWNER, 'plain', 'Helper')
    assert env.zone.changes().count('createAccount') == 1


@pytest.mark.parametrize('names', [('Helper', 'Helper'), ('Helper', 'Other')])
async def test_two_simultaneous_requests_create_one_agent(env, names):
    results = await asyncio.gather(*(env.service.add_domain_agent(OWNER, 'plain', name) for name in names),
                                   return_exceptions=True)
    assert sum(isinstance(result, dict) for result in results) == 1
    assert 'already has an agent' in str(next(r for r in results if not isinstance(r, dict)))
    one, two = await asyncio.gather(*(env.service.create_subgroup(APP_ROOT_AGENT, 'Group') for _ in range(2)))
    assert one['id'] == two['id']
    assert env.zone.changes().count('createDomain') == 1 and env.zone.changes().count('createAccount') == 2


# 4. The journal's migration

def test_migration_keeps_the_journal_and_everything_else(tmp_path):
    key, path = tmp_path / 'key', tmp_path / 'old.db'
    key.write_bytes(Fernet.generate_key())
    conn = sqlite3.connect(path)
    for file in sorted((Path(service_module.__file__).parent / 'migrations').glob('*.sql')):
        if int(file.stem) <= 35:
            conn.executescript(file.read_text())
    conn.execute('PRAGMA user_version=35')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute("INSERT INTO providers(id,name,protocol,base_url,api_key) VALUES('p','P','chat','http://x/v1',x'01')")
    conn.executemany('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,provider_id,enabled) VALUES(?,?,?,?,?,?,?,?)', [
        (APP_ROOT_AGENT, 'Agents', 'd1', 'a1', 'u1', b'c1', 'p', 1), (GLOBAL_ADMIN_AGENT, 'Global Admin', 'd0', 'a0', 'u0', b'c0', None, 1),
        ('team', 'Team', 'd2', 'a2', 'u2', b'c2', 'p', 1), ('gone', 'Gone', 'd3', 'a3', 'u3', b'c3', None, 0),
        ('outside', 'Outside', 'd5', 'a5', 'u5', b'c5', 'p', 1)])
    columns = 'id,parent_id,name,model,instructions,phase,domain_id,account_id,user_id,credentials,error,updated,provider_id'
    conn.executemany(f'INSERT INTO provisioning({columns}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', [
        ('team', APP_ROOT_AGENT, 'Team', 'm', 'Prompt\nü', 'complete', 'd2', 'a2', 'u2', None, None, 3.5, 'p'),
        (APP_ROOT_AGENT, None, 'Agents', '', '', 'complete', 'd1', 'a1', 'u1', None, None, 1.25, 'p'),
        (GLOBAL_ADMIN_AGENT, None, 'Global Admin', '', '', 'complete', 'd0', 'a0', 'u0', None, None, 2, None),
        ('gone', 'team', 'Gone', '', '', 'complete', 'd3', 'a3', 'u3', None, None, 4, None),
        ('outside', None, 'Outside', 'm', '', 'complete', 'd5', 'a5', 'u5', None, None, 5, 'p'),
        ('started', 'team', 'Started', 'm', '', 'issuing-credentials', 'd4', 'a4', 'u4', b'sealed', 'interrupted', 6, 'p'),
        ('fresh', 'team', 'Fresh', 'm', '', 'pending', None, None, None, None, None, 7, None)])
    conn.commit()

    def dump(connection):
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        rows = {name: connection.execute(f'SELECT * FROM {name}').fetchall() for name in tables if name != 'provisioning'}
        rows['provisioning'] = connection.execute(f'SELECT {columns} FROM provisioning').fetchall()
        return rows, connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE tbl_name<>'provisioning' "
                                        'ORDER BY name').fetchall()
    before = dump(conn)
    assert conn.execute("SELECT count(*) FROM sqlite_master WHERE tbl_name='provisioning' AND sql IS NOT NULL").fetchone() == (1,)
    conn.close()
    store = Store(str(path), str(key))
    conn = sqlite3.connect(path)
    assert dump(conn) == before  # rows and their order, and the schema of every other table
    assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
    assert {row[2:5] for row in conn.execute('PRAGMA foreign_key_list(provisioning)')} == {
        ('agents', 'parent_id', 'id'), ('providers', 'provider_id', 'id')}
    conn.close()
    # Only an agent without a parent that is not one of the two fixed ones is known to live in an existing domain.
    assert {row['id'] for row in store.all('SELECT id FROM provisioning WHERE existing_domain=1')} == {'outside'}
    insert = "INSERT INTO provisioning(id,parent_id,name,model,instructions,updated,existing_domain) VALUES(?,?,?,'','',0,?)"
    with pytest.raises(sqlite3.IntegrityError):
        store.execute(insert, ('x', 'team', 'Started', 0))
    with pytest.raises(sqlite3.IntegrityError):
        store.execute(insert, ('x', 'nobody', 'Other', 0))
    store.execute(insert, ('x', 'team', 'Started', 1))
    store.execute(insert, ('y', 'team', 'Started', 1))


# 5. The live acceptance scripts

@pytest.mark.parametrize('script', ['live_web_acceptance', 'live_lifecycle_acceptance'])
async def test_acceptance_scripts_use_the_main_agent_and_no_other_without_a_parent(env, script, tmp_path, monkeypatch):
    module = importlib.import_module(script)
    monkeypatch.setattr(module.os, 'umask', lambda mask: None)
    env.add(GLOBAL_ADMIN_AGENT, 'root')
    env.add('eng-agent', 'eng')
    for table in ('agents', 'provisioning'):  # listed last
        env.store.execute(f'UPDATE {table} SET rowid=100 WHERE id=?', (APP_ROOT_AGENT,))
    used = []

    async def cloud_client(agent):
        used.append(agent['id'])
        raise RuntimeError('far enough')
    env.service.cloud_client = cloud_client
    monkeypatch.setattr(module, 'service', lambda: env.service)
    login = tmp_path / 'login.json'
    login.write_text('{}')
    with pytest.raises(RuntimeError, match='far enough'):
        await module.perform(SimpleNamespace(output=tmp_path / 'out', login_file=login, resume=False))
    assert used == [APP_ROOT_AGENT]

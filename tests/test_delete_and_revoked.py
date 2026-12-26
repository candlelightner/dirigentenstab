"""Deleting model providers and MCP servers; reading the conversations of revoked agents."""

import json
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from dirigentenstab.limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT
from dirigentenstab.mcp import MCP
from dirigentenstab.runtime import Runtime
from dirigentenstab.service import Service
from dirigentenstab.store import Store
from dirigentenstab.web_agent_dialogs import settings_tab

OWNER = {'userid': 'human', 'type': 1}


class Gates:
    def __init__(self):
        self.paused = []

    async def pause_agents(self, ids):
        self.paused.append(set(ids))

    async def resume_agents(self, ids):
        pass


@pytest.fixture
def service(tmp_path):
    (tmp_path / 'master').write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'state.db'), str(tmp_path / 'master'))
    for provider in ('p1', 'p2'):
        store.execute('INSERT INTO providers(id,name,protocol,base_url,api_key) VALUES(?,?,?,?,?)',
                      (provider, provider.upper(), 'chat', 'http://inference/v1', store.seal('key-' + provider)))
    for agent_id, name, domain in ((APP_ROOT_AGENT, 'Agents', 'd1'), (GLOBAL_ADMIN_AGENT, 'Global', 'd0'),
                                   ('child', 'Research', 'd2')):
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,provider_id) '
                      'VALUES(?,?,?,?,?,?,?)', (agent_id, name, domain, 'a', 'u', store.seal({}), 'p2'))
    service = Service(store, SimpleNamespace(max_output=65536))
    service.domains = ['d0', 'd1', 'd2']

    async def human_call(identity, command, params=None):
        return {'domain': [{'id': d} for d in service.domains if not (params or {}).get('id') or d == params['id']]}

    service.human_call = human_call
    return service


async def test_provider_deletion_is_refused_while_used_and_then_removes_key_and_allowances(service, tmp_path):
    store = service.store
    store.execute("UPDATE agents SET provider_id='p1' WHERE id='child'")
    store.execute("UPDATE agents SET compaction_provider_id='p1' WHERE id=?", (APP_ROOT_AGENT,))
    store.execute("UPDATE agents SET enabled_providers=? WHERE id=?", (json.dumps(['p1', 'p2']), GLOBAL_ADMIN_AGENT))
    service.save_summary_settings(OWNER | {'userid': 'human'}, 'p1', 'm', '')
    sealed = store.one("SELECT api_key FROM providers WHERE id='p1'")['api_key']
    for identity in ({'userid': 'x', 'type': 2}, OWNER | {'_agent_id': 'child'}):
        with pytest.raises(PermissionError):
            await service.delete_provider(identity, 'p1')
    with pytest.raises(ValueError, match='Main Agent, Research'):
        await service.delete_provider(OWNER, 'p1')
    assert await service.provider_references(OWNER, 'p1') == {
        'using': ['Main Agent', 'Research'], 'allowed': ['Global Admin'], 'summary': True}

    # A revoked agent no longer blocks deletion.
    store.execute("UPDATE agents SET enabled=0 WHERE id='child'")
    store.execute('UPDATE agents SET compaction_provider_id=NULL WHERE id=?', (APP_ROOT_AGENT,))
    await service.delete_provider(OWNER, 'p1')

    assert [row['id'] for row in store.all('SELECT id FROM providers')] == ['p2']
    assert store.one("SELECT provider_id FROM agents WHERE id='child'")['provider_id'] is None
    allowed = store.one('SELECT enabled_providers FROM agents WHERE id=?', (GLOBAL_ADMIN_AGENT,))
    assert json.loads(allowed['enabled_providers']) == ['p2']
    assert service.summary_settings()['provider_id'] is None
    assert store.one("SELECT target FROM audit WHERE operation='delete-provider'")['target'] == 'p1'
    assert not any(sealed in path.read_bytes() for path in tmp_path.glob('state.db*'))


async def test_mcp_deletion_is_refused_while_assigned_and_interrupts_implicit_users(service, tmp_path):
    store, integration = service.store, MCP(service)
    service.runtime = Gates()

    async def manage(identity):
        return identity.get('type') == 1 and not identity.get('_agent_id')

    integration._can_manage_servers = manage
    sealed = store.seal('mcp-token-value')
    store.execute('INSERT INTO mcp_servers(id,name,url,token) VALUES(?,?,?,?)',
                  ('s1', 'Search', 'https://mcp.invalid/', sealed))
    store.execute('INSERT INTO mcp_assignments VALUES(?,?,?)', ('child', 's1', '["search"]'))
    store.execute('UPDATE agents SET enabled_mcp_servers=? WHERE id=?', (json.dumps(['s1']), APP_ROOT_AGENT))
    with pytest.raises(PermissionError):
        await integration.delete_server({'userid': 'x', 'type': 2}, 's1')
    with pytest.raises(ValueError, match='Research'):
        await integration.delete_server(OWNER, 's1')

    # Disabled for the agent: the leftover selection no longer blocks and is removed with the server.
    store.execute("UPDATE agents SET enabled_mcp_servers='[]' WHERE id='child'")
    assert await integration.server_references(OWNER, 's1') == {'using': [], 'allowed': ['Research']}
    await integration.delete_server(OWNER, 's1')

    assert store.all('SELECT * FROM mcp_servers') == [] == store.all('SELECT * FROM mcp_assignments')
    assert store.one('SELECT enabled_mcp_servers FROM agents WHERE id=?', (APP_ROOT_AGENT,))[
        'enabled_mcp_servers'] == '[]'
    assert service.runtime.paused == [{GLOBAL_ADMIN_AGENT}]  # its default access included the server
    assert store.one("SELECT target FROM audit WHERE operation='delete-mcp-server'")['target'] == 's1'
    assert not any(sealed in path.read_bytes() for path in tmp_path.glob('state.db*'))


async def test_revoked_agent_conversations_are_readable_by_their_owner_only(service):
    store, manager = service.store, Runtime(service)
    for conversation, human in (('mine', 'human'), ('theirs', 'other')):
        store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                      (conversation, 'child', human, 'Needle ' + conversation, 1, store.seal([])))
    assert await service.revoked_agents(OWNER) == []
    store.execute("UPDATE agents SET enabled=0 WHERE id='child'")

    assert await service.revoked_agents(OWNER) == [{'id': 'child', 'name': 'Research', 'domain_id': 'd2'}]
    assert [row['id'] for row in await manager.conversations(OWNER, 'child', revoked=True)] == ['mine']
    assert (await manager.restore(OWNER, 'mine', revoked=True))['id'] == 'mine'
    for agent_id, everywhere in (('child', False), (None, True)):
        found = await manager.search_messages(OWNER, agent_id, 'needle', all_agents=everywhere)
        assert [row['id'] for row in found] == ['mine']

    refused = [
        manager.restore(OWNER, 'theirs', revoked=True),
        manager.restore(OWNER, 'mine'),
        manager.restore(OWNER | {'_agent_id': APP_ROOT_AGENT}, 'mine', revoked=True),
        manager.delete_conversation(OWNER, 'mine'),
        manager.rename_conversation(OWNER, 'mine', 'x'),
        manager.pin_conversation(OWNER, 'mine', True),
        manager.compact_now(OWNER, 'mine'),
        manager.submit(OWNER, 'child', 'mine', 'hello'),
    ]
    for call in refused:
        with pytest.raises(PermissionError):
            await call

    # The domain check is the same as before the revocation.
    service.domains = ['d0', 'd1']
    assert await service.revoked_agents(OWNER) == []
    with pytest.raises(PermissionError):
        await manager.restore(OWNER, 'mine', revoked=True)


@pytest.mark.parametrize('message,tab', [
    ('CloudStack rejected this agent’s API credentials.', 'Access'),
    pytest.param('The conversation is too long for this model: enable automatic compaction or start a new conversation.', 'Advanced',
                 id='too-long-Advanced'),
    ('Select a model provider in this agent’s settings first', 'Model')])
def test_open_settings_lands_on_the_tab_that_fixes_the_failure(message, tab):
    assert settings_tab(message) == tab


async def test_ownership_checks_never_decrypt_a_history(service, monkeypatch):
    store, manager = service.store, Runtime(service)
    store.execute("INSERT INTO mcp_export_keys(id,agent_id,label,hash,created_by,created) VALUES('key','child','k','h','human',1)")
    for name, human, imported, key in (('mine', 'human', 0, None), ('theirs', 'other', 0, None), ('old', 'human', 1, None),
                                       ('log', 'human', 1, 'key')):
        store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages,imported,mcp_key_id) '
                      'VALUES(?,?,?,?,?,?,?,?)', (name, 'child', human, name, 1, b'unreadable history', imported, key))
        store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                      ('run-' + name, name, 'interrupted', 'child', 1, 1, b'unreadable events'))
    launched = []
    monkeypatch.setattr(manager, '_launch', lambda run, on_event=None: launched.append(run['id']))

    async def accept(name, agent_id='child'):
        return (await manager._accept(OWNER, agent_id, name, 'hello', ()))[1]
    assert not (await accept('mine'))['imported'] and (await accept('old'))['imported']
    await manager.resume(OWNER, 'run-mine', wait=False)
    assert launched == ['run-mine']
    for refused, error, message in (
            (lambda: accept('theirs'), PermissionError, 'not accessible'),
            (lambda: accept('missing'), PermissionError, 'not accessible'),
            (lambda: accept('log'), PermissionError, 'read-only logs'),
            (lambda: accept('mine', APP_ROOT_AGENT), PermissionError, 'different agent'),
            (lambda: manager.resume(OWNER, 'run-theirs'), PermissionError, 'not accessible'),
            (lambda: manager.resume(OWNER, 'run-old'), ValueError, 'cannot be continued'),
            (lambda: manager.resume(OWNER, 'run-log'), ValueError, 'cannot be continued'),
            (lambda: manager.delete_conversation(OWNER, 'theirs'), PermissionError, 'not accessible')):
        with pytest.raises(error, match=message):
            await refused()
    await manager.delete_conversation(OWNER, 'log')

    everyone = service.domains
    for service.domains in (['d0', 'd1'], everyone):  # the domain is out of reach, then the agent is revoked
        for call in (lambda: accept('mine'), lambda: manager.resume(OWNER, 'run-mine'),
                     lambda: manager.delete_conversation(OWNER, 'mine')):
            with pytest.raises(PermissionError):
                await call()
        store.execute("UPDATE agents SET enabled=0 WHERE id='child'")
    assert {row['id'] for row in store.all('SELECT id FROM conversations')} == {'mine', 'theirs', 'old'}
    assert launched == ['run-mine']

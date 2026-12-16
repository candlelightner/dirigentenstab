from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from dirigentenstab.service import Service
from dirigentenstab.store import Store


@pytest.fixture
def env(tmp_path):
    key = tmp_path / 'key'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'state.db'), str(key))
    paths = {'root': ['root'], 'creator': ['root', 'creator'],
             'child': ['root', 'creator', 'child'], 'grandchild': ['root', 'creator', 'child', 'grandchild'],
             'sibling': ['root', 'sibling']}
    for aid in paths:
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                      (aid, aid, aid + '-domain', 'account', 'user', store.seal({})))
    service = Service(store, SimpleNamespace())
    domains = [{'id': aid + '-domain', 'level': len(path)-1,
                'parentdomainid': path[-2] + '-domain' if len(path)>1 else None}
               for aid,path in paths.items()]
    calls = []

    async def chain(agent):
        return [await service.agent(aid) for aid in paths[agent['id']]]

    async def human_call(identity, command, params):
        assert identity['userid'] == 'owner'
        if command == 'listUsers':
            return {'user': [{'id': 'owner', 'state': 'enabled'}]}
        if command == 'listAccounts':
            return {'account': [{'name': 'admin', 'domainid': 'root-domain', 'accounttype': 1, 'state': 'enabled'}]}
        if command == 'listDomains':
            calls.append(('human', command, params))
            return {'domain': domains}
        raise AssertionError('Skill approval must never execute a native command')

    async def cloud_client(agent):
        async def raw(command, params):
            assert command == 'listDomains'
            calls.append((agent['id'], command, params))
            return {'domain': domains}
        return SimpleNamespace(raw=raw)

    service.agent_chain, service.human_call, service.cloud_client = chain, human_call, cloud_client
    owner = {'userid': 'owner', 'account': 'admin', 'domainid': 'root-domain', 'type': 1}
    store.execute('INSERT INTO sessions VALUES(?,?,?,?)', ('session', 'csrf', store.seal(owner), 99999999999))
    store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                  ('conversation', 'creator', 'owner', 'Skill', 1, store.seal([])))
    store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                  ('run', 'conversation', 'running', 'creator', 1, 1, store.seal([])))
    return SimpleNamespace(store=store, service=service, domains=domains, calls=calls, owner={**owner, '_session': 'session'},
                           creator={'_agent_id': 'creator'}, child={'_agent_id': 'child'}, sibling={'_agent_id': 'sibling'})


async def create(e, **changes):
    values = {'name': 'Guest setup', 'description': 'Configure guest access', 'text': '@literal full text secret'} | changes
    return await e.service.save_skill(e.creator, 'creator', **values)


async def request(e, skill_id, **changes):
    return await e.service.request_skill_global('creator', skill_id, 'Useful to all agents',
        **({'conversation_id': 'conversation', 'run_id': 'run', 'call_id': 'call'} | changes))


async def test_metadata_is_lazy_encrypted_and_visible_to_creator_and_ancestors_only(env):
    e = env
    skill = await create(e)
    assert 'text' not in str(skill) and 'literal' not in str(skill)
    assert b'literal' not in e.store.one('SELECT text FROM skills')['text']
    assert [s['id'] for s in await e.service.list_skills({'_agent_id': 'root'})] == [skill['id']]
    assert (await e.service.get_skill(e.creator, skill['id']))['text'] == '@literal full text secret'
    for who in (e.child, e.sibling):
        assert await e.service.list_skills(who) == []
        with pytest.raises(PermissionError):
            await e.service.get_skill(who, skill['id'])
    with pytest.raises(PermissionError):
        await e.service.list_skills({'type': 0, 'userid': 'owner'})


async def test_selected_descendants_can_read_but_never_edit_share_or_publish(env):
    e = env
    skill = await create(e)
    await e.service.share_skill(e.creator, skill['id'], ['child'])
    assert (await e.service.get_skill(e.child, skill['id']))['can_edit'] is False
    assert await e.service.list_skills({'_agent_id': 'grandchild'}) == []
    for operation in (
        e.service.save_skill(e.child, 'creator', 'Changed', 'Changed', 'Changed', skill['id']),
        e.service.share_skill(e.child, skill['id'], ['grandchild']),
        e.service.request_skill_global('child', skill['id'], 'Publish'),
        e.service.share_skill(e.creator, skill['id'], ['sibling']),
        e.service.approve_skill_global(e.child, skill['id'], 1),
        e.service.save_skill(e.creator, 'sibling', 'Spoof', 'Spoof', 'Spoof'),
    ):
        with pytest.raises(PermissionError):
            await operation
    await e.service.share_skill({'_agent_id': 'root'}, skill['id'], [])
    assert await e.service.list_skills(e.child) == []


async def test_owner_approval_and_edit_reapproval_bind_exact_revision(env):
    e = env
    skill = await create(e)
    assert await e.service.list_skills(e.sibling) == []
    await e.service.approve_skill_global(e.owner, skill['id'], 1)
    assert (await e.service.get_skill(e.sibling, skill['id']))['global_shared']
    edited = await e.service.save_skill({'_agent_id': 'root'}, 'creator', 'Updated', 'Updated', 'New full text', skill['id'])
    assert edited['creator_agent_id'] == 'creator' and edited['revision'] == 2 and not edited['global_shared']
    assert await e.service.list_skills(e.sibling) == []
    with pytest.raises(ValueError, match='changed'):
        await e.service.approve_skill_global(e.owner, skill['id'], 1)
    await e.service.approve_skill_global(e.owner, skill['id'], 2)
    e.store.execute("UPDATE sessions SET expires=0 WHERE token_hash='session'")
    with pytest.raises(PermissionError, match='expired'):
        await e.service.approve_skill_global(e.owner, skill['id'], 2)


async def test_global_queue_reuses_owner_approval_exact_snapshot_and_dismissal(env):
    e = env
    skill = await create(e)
    row = await request(e, skill['id'])
    assert row['params'] == {'id': skill['id'], 'revision': 1, 'name': 'Guest setup',
                            'description': 'Configure guest access', 'text': '@literal full text secret'}
    assert row['status'] == 'pending' and await e.service.list_skills(e.sibling) == []
    assert (await request(e, skill['id']))['id'] == row['id']
    await e.service.decide_escalation(e.owner, row['id'], False)
    assert await e.service.list_skills(e.sibling) == []
    second = await request(e, skill['id'], call_id='second')
    await e.service.decide_escalation(e.owner, second['id'], True)
    assert (await e.service.get_skill(e.sibling, skill['id']))['global_shared']
    assert (await e.service.decide_escalation(e.owner, second['id'], True))['status'] == 'approved'


async def test_stale_forged_and_unauthorized_global_queue_requests_are_rejected(env):
    e = env
    skill = await create(e)
    row = await request(e, skill['id'])
    forged = row['params'] | {'text': 'Unreviewed text'}
    with pytest.raises(ValueError, match='exact current'):
        await e.service.request_escalation('creator', 'Publish', 'Useful', 'shareSkillGlobally', forged,
                                          conversation_id='conversation', run_id='run', call_id='forged')
    await e.service.save_skill(e.creator, 'creator', 'Changed', 'Changed', 'Changed', skill['id'])
    with pytest.raises(ValueError, match='changed'):
        await e.service.decide_escalation(e.owner, row['id'], True)
    assert await e.service.list_skills(e.sibling) == []
    assert e.store.one('SELECT status FROM escalation_requests')['status'] == 'pending'
    e.store.execute("UPDATE agents SET escalation_requests_enabled=0 WHERE id='root'")
    with pytest.raises(PermissionError, match='disabled'):
        await request(e, skill['id'], call_id='disabled')


@pytest.mark.parametrize('changes', [{'name': ''}, {'description': ''}, {'text': ''}, {'name': 'x'*101},
                                     {'description': 'x'*501}, {'text': 'x'*60001}, {'text': 'bad\x00text'}])
async def test_required_bounded_skill_fields(env, changes):
    with pytest.raises(ValueError):
        await create(env, **changes)
    assert not env.store.all('SELECT * FROM skills')


async def test_noop_save_and_recipient_changes_preserve_approved_revision(env):
    e = env
    skill = await create(e)
    await e.service.approve_skill_global(e.owner, skill['id'], 1)
    saved = await e.service.save_skill(e.creator, 'creator', ' Guest setup ', ' Configure guest access ',
                                      '@literal full text secret', skill['id'])
    assert saved['revision'] == 1 and saved['global_shared']
    await e.service.share_skill(e.creator, skill['id'], ['child'])
    assert (await e.service.get_skill(e.sibling, skill['id']))['global_shared']


async def test_body_is_never_loaded_under_an_older_global_revision(env, monkeypatch):
    e = env
    skill = await create(e)
    await e.service.approve_skill_global(e.owner, skill['id'], 1)
    original = e.service.list_skills

    async def list_then_edit(identity):
        result = await original(identity)
        e.store.execute('UPDATE skills SET text=?,revision=revision+1,global_revision=NULL WHERE id=?',
                        (e.store.seal('Unapproved revision secret'), skill['id']))
        return result

    monkeypatch.setattr(e.service, 'list_skills', list_then_edit)
    with pytest.raises(PermissionError, match='changed'):
        await e.service.get_skill(e.sibling, skill['id'])


async def test_selected_recipient_loses_access_when_moved_out_of_creator_subtree(env, monkeypatch):
    e = env
    skill = await create(e)
    await e.service.share_skill(e.creator, skill['id'], ['child'])
    original = e.service.agent_chain

    async def moved(agent):
        return [await e.service.agent('root'), agent] if agent['id'] == 'child' else await original(agent)

    monkeypatch.setattr(e.service, 'agent_chain', moved)
    assert await e.service.list_skills(e.child) == []


@pytest.mark.parametrize('human', [False, True])
async def test_editor_descendants_use_one_native_snapshot_for_many_agents(env, monkeypatch, human):
    e = env
    skill = await create(e)
    for index in range(40):
        aid = f'extra-{index}'
        e.store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                        (aid, aid, aid+'-domain', 'account', 'user', e.store.seal({})))
        e.domains.append({'id': aid+'-domain', 'parentdomainid': 'creator-domain', 'level': 2})
    original = e.service.agent_chain
    checked = []

    async def chain(agent):
        checked.append(agent['id'])
        return await original(agent)

    monkeypatch.setattr(e.service, 'agent_chain', chain)
    e.calls.clear()
    result = await e.service.get_skill(e.owner if human else e.creator, skill['id'])
    assert len(result['shareable_agents']) == 42
    snapshots = [call for call in e.calls if 'id' not in call[2]]
    assert len(snapshots) == 1
    assert snapshots[0][0] == ('human' if human else 'creator')
    assert set(checked) <= {'creator'}


@pytest.mark.parametrize('fault', ['disabled', 'missing', 'level', 'cycle'])
async def test_batched_descendants_require_complete_enabled_managed_ancestry(env, fault):
    e = env
    skill = await create(e)
    child = next(d for d in e.domains if d['id'] == 'child-domain')
    if fault == 'disabled':
        e.store.execute("UPDATE agents SET enabled=0 WHERE id='child'")
    elif fault == 'missing':
        e.domains.remove(child)
    elif fault == 'level':
        child['level'] = 9
    else:
        child['parentdomainid'] = 'grandchild-domain'
    available = await e.service.get_skill(e.creator, skill['id'])
    assert not {'child', 'grandchild'} & {a['id'] for a in available['shareable_agents']}
    with pytest.raises(PermissionError, match='descendants'):
        await e.service.share_skill(e.creator, skill['id'], ['grandchild'])


async def test_share_rechecks_native_snapshot_after_domain_move(env):
    e = env
    skill = await create(e)
    assert 'child' in {a['id'] for a in (await e.service.get_skill(e.creator, skill['id']))['shareable_agents']}
    child = next(d for d in e.domains if d['id'] == 'child-domain')
    child['parentdomainid'] = 'sibling-domain'
    with pytest.raises(PermissionError, match='descendants'):
        await e.service.share_skill(e.creator, skill['id'], ['child'])


async def test_global_skill_sharing_keeps_main_agent_as_a_separate_root(env):
    from dirigentenstab.limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT
    e = env
    e.store.execute("DELETE FROM agents WHERE id='root'")
    for aid,domain in [(GLOBAL_ADMIN_AGENT, 'root-domain'), (APP_ROOT_AGENT, 'main-domain'),
                       ('main-child', 'main-child-domain')]:
        e.store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                        (aid, aid, domain, 'account', 'user', e.store.seal({})))
    e.domains.extend([{'id': 'main-domain', 'parentdomainid': 'root-domain', 'level': 1},
                      {'id': 'main-child-domain', 'parentdomainid': 'main-domain', 'level': 2}])
    skill = await e.service.save_skill(e.owner, GLOBAL_ADMIN_AGENT, 'Global setup', 'Setup notes', 'Full text')
    loaded = await e.service.get_skill(e.owner, skill['id'])
    assert not {APP_ROOT_AGENT, 'main-child'} & {a['id'] for a in loaded['shareable_agents']}


async def removal(e, skill_id, agent_id='creator', **changes):
    return await e.service.remove_skill(agent_id, skill_id, 'Obsolete instructions',
        **({'conversation_id': 'conversation', 'run_id': 'run', 'call_id': 'remove'} | changes))


async def test_removal_requires_explicit_human_approval_and_preserves_dismissed_skill(env):
    e = env
    skill = await create(e)
    row = await removal(e, skill['id'])
    assert row['command'] == 'removeSkill' and row['status'] == 'pending'
    assert row['params']['text'] == '@literal full text secret'
    assert (await removal(e, skill['id']))['id'] == row['id']
    assert await e.service.get_skill(e.creator, skill['id'])
    with pytest.raises(PermissionError, match='human'):
        await e.service.decide_escalation(e.creator, row['id'], True)
    await e.service.decide_escalation(e.owner, row['id'], False)
    assert await e.service.get_skill(e.creator, skill['id'])
    row = await removal(e, skill['id'], call_id='approved')
    assert (await e.service.decide_escalation(e.owner, row['id'], True))['status'] == 'approved'
    assert not e.store.all('SELECT * FROM skills')
    assert (await e.service.decide_escalation(e.owner, row['id'], True))['status'] == 'approved'


async def test_only_the_human_owner_can_delete_a_skill_directly(env):
    e = env
    skill = await create(e)
    for actor in (e.creator, e.child, {**e.owner, '_agent_id': 'creator'}, {**e.owner, 'type': 2}):
        with pytest.raises(PermissionError):
            await e.service.delete_skill(actor, skill['id'])
    assert await e.service.get_skill(e.creator, skill['id'])
    await e.service.delete_skill(e.owner, skill['id'])
    assert not e.store.all('SELECT * FROM skills')
    assert e.store.one("SELECT 1 FROM audit WHERE operation='delete-skill' AND target=?", (skill['id'],))


@pytest.mark.parametrize('sharing', ['selected', 'global'])
async def test_visible_reader_can_request_removal_but_revocation_blocks_approval(env, sharing):
    e = env
    skill = await create(e)
    with pytest.raises(PermissionError, match='unavailable'):
        await removal(e, skill['id'], agent_id='child')
    if sharing == 'selected':
        await e.service.share_skill(e.creator, skill['id'], ['child'])
    else:
        await e.service.approve_skill_global(e.owner, skill['id'], 1)
    e.store.execute("UPDATE conversations SET agent_id='child' WHERE id='conversation'")
    e.store.execute("UPDATE chat_runs SET agent_id='child' WHERE id='run'")
    row = await removal(e, skill['id'], agent_id='child')
    assert row['status'] == 'pending'
    e.store.execute('UPDATE skills SET shared_agent_ids=\'[]\',global_revision=NULL WHERE id=?', (skill['id'],))
    with pytest.raises(PermissionError, match='unavailable'):
        await e.service.decide_escalation(e.owner, row['id'], True)
    assert e.store.one('SELECT id FROM skills')['id'] == skill['id']


async def test_removal_rejects_forged_stale_disabled_and_expired_approval(env):
    e = env
    skill = await create(e)
    row = await removal(e, skill['id'])
    with pytest.raises(ValueError, match='exact current'):
        await e.service.request_escalation('creator', 'Remove', 'Obsolete', 'removeSkill',
                                          row['params'] | {'text': 'Forged'},
                                          conversation_id='conversation', run_id='run', call_id='forged')
    e.store.execute("UPDATE agents SET escalation_requests_enabled=0 WHERE id='root'")
    with pytest.raises(PermissionError, match='disabled'):
        await removal(e, skill['id'], call_id='disabled')
    with pytest.raises(PermissionError, match='disabled'):
        await e.service.decide_escalation(e.owner, row['id'], True)
    e.store.execute("UPDATE agents SET escalation_requests_enabled=1 WHERE id='root'")
    await e.service.save_skill(e.creator, 'creator', 'Changed', 'Changed', 'Changed', skill['id'])
    with pytest.raises(ValueError, match='changed'):
        await e.service.decide_escalation(e.owner, row['id'], True)
    fresh = await removal(e, skill['id'], call_id='fresh')
    e.store.execute("UPDATE sessions SET expires=0 WHERE token_hash='session'")
    with pytest.raises(PermissionError, match='expired'):
        await e.service.decide_escalation(e.owner, fresh['id'], True)
    assert e.store.one('SELECT revision FROM skills')['revision'] == 2


async def test_generic_removal_request_cannot_bypass_skill_visibility(env):
    e = env
    skill = await create(e)
    loaded = await e.service.get_skill(e.creator, skill['id'])
    snapshot = {key: loaded[key] for key in ('id', 'revision', 'name', 'description', 'text')}
    e.store.execute("UPDATE conversations SET agent_id='child' WHERE id='conversation'")
    e.store.execute("UPDATE chat_runs SET agent_id='child' WHERE id='run'")
    with pytest.raises(PermissionError, match='unavailable'):
        await e.service.request_escalation('child', 'Remove hidden skill', 'Obsolete', 'removeSkill', snapshot,
                                          conversation_id='conversation', run_id='run', call_id='bypass')
    assert not e.store.all('SELECT * FROM escalation_requests')


async def test_globally_approved_skills_stay_visible_to_domain_admins_and_survive_creator_revocation(env):
    e = env
    skill = await create(e)
    await e.service.approve_skill_global(e.owner, skill['id'], 1)
    e.store.execute("UPDATE agents SET enabled=0 WHERE id='creator'")
    domain_admin = {'userid': 'sub-admin', 'account': 'sub', 'domainid': 'sibling-domain', 'type': 2, '_session': 'sub'}
    original_authorize = e.service.authorize

    async def scoped_authorize(identity, agent_id, **kwargs):
        if identity.get('type') == 2 and agent_id != 'sibling':
            raise PermissionError('Agent outside your CloudStack domain')
        return await original_authorize(identity, agent_id, **kwargs)

    e.service.authorize = scoped_authorize
    visible_to_admin = await e.service.list_skills(domain_admin)
    assert [s['id'] for s in visible_to_admin] == [skill['id']]
    assert visible_to_admin[0]['can_edit'] is False and visible_to_admin[0]['global_shared'] is True
    assert (await e.service.get_skill(domain_admin, skill['id']))['text'] == '@literal full text secret'
    visible_to_sibling = await e.service.list_skills(e.sibling)
    assert [s['id'] for s in visible_to_sibling] == [skill['id']]
    assert visible_to_sibling[0]['can_edit'] is False


async def test_builtin_skills_sync_preserves_ids_and_enforces_readonly(tmp_path):
    from pathlib import Path
    from dirigentenstab.limits import APP_ROOT_AGENT
    from dirigentenstab.runtime import TOOL_RULES
    from dirigentenstab.service import DEFAULT_INSTRUCTIONS

    assert 'Dirigentenstab-small' not in DEFAULT_INSTRUCTIONS
    assert 'Dirigentenstab-small' not in TOOL_RULES

    key = tmp_path / 'key'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'state.db'), str(key))
    for aid, domain in ((APP_ROOT_AGENT, 'main-domain'), ('child', 'child-domain')):
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                      (aid, aid, domain, 'account', 'user', store.seal({})))
    # Pre-seed a legacy agent-shell-host skill row with a custom UUID and a custom Main Agent skill named 'workspace'.
    store.execute("INSERT INTO skills(id,creator_agent_id,name,description,text,revision,created,updated) "
                  "VALUES('legacy-shell-id',?,'agent-shell-host','old desc',?,1,1,1)",
                  (APP_ROOT_AGENT, store.seal('old text')))
    store.execute("INSERT INTO skills(id,creator_agent_id,name,description,text,revision,shared_agent_ids,created,updated) "
                  "VALUES('custom-ws-id',?,'workspace','Custom ws',?,3,'[\"child\"]',1,1)",
                  (APP_ROOT_AGENT, store.seal('Owner custom workspace procedure')))
    service = Service(store, SimpleNamespace())
    domains = [{'id': 'main-domain', 'level': 0}, {'id': 'child-domain', 'level': 1, 'parentdomainid': 'main-domain'}]
    service.agent_chain = lambda a: __import__('asyncio').sleep(
        0, result=[store.one('SELECT * FROM agents WHERE id=?', (APP_ROOT_AGENT,)), a] if a['id'] == 'child' else [a])
    service.cloud_client = lambda a: __import__('asyncio').sleep(
        0, result=SimpleNamespace(raw=lambda cmd, params=None: __import__('asyncio').sleep(0, result={'domain': domains})))
    async def human_call(ident, cmd, params=None):
        if cmd == 'listUsers':
            return {'user': [{'id': 'owner', 'state': 'enabled'}]}
        if cmd == 'listAccounts':
            return {'account': [{'name': 'admin', 'domainid': 'main-domain', 'accounttype': 1, 'state': 'enabled'}]}
        return {'domain': domains}

    service.human_call = human_call
    owner = {'userid': 'owner', 'account': 'admin', 'domainid': 'main-domain', 'type': 1, '_session': 'sess'}
    store.execute('INSERT INTO sessions VALUES(?,?,?,?)', ('sess', 'csrf', store.seal(owner), 99999999999))
    store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                  ('conv', APP_ROOT_AGENT, 'owner', 'S', 1, store.seal([])))
    store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                  ('run', 'conv', 'running', APP_ROOT_AGENT, 1, 1, store.seal([])))

    skills = await service.list_skills({'_agent_id': 'child'})
    builtin_skills = [s for s in skills if s['builtin']]
    assert {s['name'] for s in builtin_skills} == {
        'agent-shell-host', 'workspace', 'cloudstack-vm-lifecycle',
        'cloudstack-triage-and-recovery', 'guest-and-escalations',
    }
    assert all(s['global_shared'] is True and s['can_edit'] is False for s in builtin_skills)
    custom_ws = next(s for s in skills if s['id'] == 'custom-ws-id')
    assert custom_ws['builtin'] is False and custom_ws['revision'] == 3
    assert (await service.get_skill({'_agent_id': 'child'}, 'custom-ws-id'))['text'] == 'Owner custom workspace procedure'
    shell = next(s for s in builtin_skills if s['name'] == 'agent-shell-host')
    assert shell['id'] == 'legacy-shell-id' and shell['revision'] == 2

    # Idempotent re-sync does not bump revisions when description and text match, and retires removed built-ins.
    store.execute("INSERT INTO skills(id,creator_agent_id,name,description,text,revision,global_revision,builtin,created,updated) "
                  "VALUES('builtin-retired',?,'retired','old',?,1,1,1,1,1)", (APP_ROOT_AGENT, store.seal('old')))
    service.sync_builtin_skills()
    assert store.one("SELECT 1 FROM skills WHERE id='builtin-retired'") is None
    assert store.one('SELECT revision FROM skills WHERE id=?', (shell['id'],))['revision'] == 2
    assert (await service.get_skill({'_agent_id': 'child'}, shell['id']))['builtin'] is True

    # Built-in skills are read-only for agents and the human owner across every mutation path.
    for make_call in (
        lambda: service.save_skill({'_agent_id': APP_ROOT_AGENT}, APP_ROOT_AGENT, 'x', 'd', 't', shell['id']),
        lambda: service.save_skill(owner, APP_ROOT_AGENT, 'x', 'd', 't', shell['id']),
        lambda: service.share_skill(owner, shell['id'], ['child']),
        lambda: service.approve_skill_global(owner, shell['id'], shell['revision']),
        lambda: service.delete_skill(owner, shell['id']),
        lambda: service.request_skill_global(APP_ROOT_AGENT, shell['id'], 'Reason', conversation_id='conv', run_id='run', call_id='c1'),
        lambda: service.remove_skill(APP_ROOT_AGENT, shell['id'], 'Reason', conversation_id='conv', run_id='run', call_id='c2'),
    ):
        with pytest.raises(PermissionError, match='Built-in skills'):
            await make_call()
    assert not (Path(__file__).parent.parent / 'docs' / 'skills').exists()


async def test_skill_usage_counts_get_skill_across_visible_agents_and_handles_json_string(env):
    import json

    custom = await env.service.save_skill(env.owner, 'creator', 'My Skill', 'Desc', 'Full instructions')
    await env.service.share_skill(env.owner, custom['id'], ['child'])
    env.store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                      ('c-creator', 'creator', 'owner', 'P', 1, env.store.seal([])))
    env.store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                      ('c-child', 'child', 'owner', 'C', 1, env.store.seal([])))
    env.store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                      ('c-sib', 'sibling', 'owner', 'S', 1, env.store.seal([])))
    env.store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                      ('r-creator', 'c-creator', 'completed', 'creator', 100, 150, env.store.seal([
                          {'type': 'tool_call', 'name': 'get_skill', 'call_id': '1', 'content': {'skill_id': custom['id']}, 'started': 140.0},
                          {'type': 'tool_call', 'name': 'get_skill', 'call_id': '2', 'content': json.dumps({'skill_id': custom['id']}), 'started': 160.0},
                          {'type': 'tool_call', 'name': 'get_skill', 'call_id': '3', 'content': {'skill_id': 'other-skill'}, 'started': 170.0},
                      ])))
    env.store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                      ('r-child', 'c-child', 'completed', 'child', 200, 210, env.store.seal([
                          {'type': 'tool_call', 'name': 'get_skill', 'call_id': '4', 'content': {'skill_id': custom['id']}, 'started': 205.0},
                      ])))
    env.store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                      ('r-sib', 'c-sib', 'completed', 'sibling', 300, 310, env.store.seal([
                          {'type': 'tool_call', 'name': 'get_skill', 'call_id': '5', 'content': {'skill_id': custom['id']}, 'started': 305.0},
                      ])))

    owner_stats = await env.service.skill_usage(env.owner, custom['id'])
    assert owner_stats['total'] == 4
    assert owner_stats['scanned_limit'] == 2000 and owner_stats['truncated'] is False
    assert [a['agent_id'] for a in owner_stats['by_agent']] == ['creator', 'sibling', 'child']
    assert owner_stats['by_agent'][0]['count'] == 2 and owner_stats['by_agent'][0]['last_used'] == 160.0
    assert owner_stats['by_agent'][1]['count'] == 1 and owner_stats['by_agent'][1]['last_used'] == 305.0
    assert owner_stats['by_agent'][2]['count'] == 1 and owner_stats['by_agent'][2]['last_used'] == 205.0

    with pytest.raises(PermissionError):
        await env.service.skill_usage(env.sibling, custom['id'])

    # Domain admin scoped to child domain can read globally-shared skills, but only sees child's usage.
    await env.service.approve_skill_global(env.owner, custom['id'], custom['revision'])
    original_human_call = env.service.human_call

    async def child_human_call(identity, command, params=None):
        if identity.get('userid') == 'child-admin' and command == 'listDomains':
            return {'domain': [{'id': 'child-domain', 'level': 2}]}
        return await original_human_call(identity, command, params)

    env.service.human_call = child_human_call
    child_admin = {'userid': 'child-admin', 'account': 'child', 'domainid': 'child-domain', 'type': 2, '_session': 'ca'}
    child_stats = await env.service.skill_usage(child_admin, custom['id'])
    assert child_stats['total'] == 1 and [a['agent_id'] for a in child_stats['by_agent']] == ['child']

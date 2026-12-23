import asyncio
import json
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from dirigentenstab.gpu import describe_plan, is_passthrough, overview, validate_policy
from dirigentenstab.service import Service
from dirigentenstab.store import Store

PROFILES = [{'id': 'nvidia-51', 'name': 'GRID P40-8Q'}, {'id': 'nvidia-53', 'name': 'GRID P40-24Q'}]
DOMAINS = [{'id': 'root', 'name': 'ROOT', 'path': 'ROOT', 'level': 0},
           {'id': 'unmanaged', 'name': 'Unmanaged', 'path': 'ROOT/Unmanaged', 'level': 1, 'parentdomainid': 'root'},
           {'id': 'main', 'name': 'Main', 'path': 'ROOT/Unmanaged/Main', 'level': 2, 'parentdomainid': 'unmanaged'},
           {'id': 'child', 'name': 'Child', 'path': 'ROOT/Unmanaged/Main/Child', 'level': 3, 'parentdomainid': 'main'},
           {'id': 'sibling', 'name': 'Sibling', 'path': 'ROOT/Unmanaged/Main/Sibling', 'level': 3, 'parentdomainid': 'main'}]


UUIDS = ['abcdef00-0000-0000-0000-00000000000%d' % i for i in (1, 2, 3)]


def policy(profiles=(), maximum=0, **flags):
    return {'profiles': list(profiles), 'max_allocations': maximum,
            **{flag: flags.get(flag, False) for flag in ('release_on_stop', 'reconfigure_unused', 'subgroup_requests')}}


@pytest.fixture
def environment(tmp_path, monkeypatch):
    key = tmp_path / 'key'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'state.db'), str(key))
    for aid, domain in (('main', 'main'), ('child', 'child'), ('sibling', 'sibling')):
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                      (aid, aid.title() + ' Agent', domain, 'account', 'user', store.seal({})))
    store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                  ('conversation', 'child', 'owner', 'GPU', 1, store.seal([])))
    store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                  ('run', 'conversation', 'running', 'child', 1, 1, store.seal([])))
    private = {'userid': 'owner', 'account': 'admin', 'domainid': 'root', 'type': 1}
    store.execute('INSERT INTO sessions VALUES(?,?,?,?)', ('session', 'csrf', store.seal(private), 99999999999))
    service = Service(store, SimpleNamespace(gpu_helper_socket='/gpu'))
    policies, calls = {}, []

    async def helper_call(settings, action, **payload):
        calls.append((action, payload))
        if action == 'status':
            return {'domains': DOMAINS, 'profiles': PROFILES, 'policies': {k: dict(v) for k, v in policies.items()},
                    'pools': [{'uuid': 'gpu-1', 'domain_id': 'child', 'profile': 'nvidia-51'},
                              {'uuid': UUIDS[0], 'domain_id': 'main', 'profile': 'nvidia-51'},
                              {'uuid': UUIDS[2], 'domain_id': 'child', 'profile': 'nvidia-51'}],
                    'devices': [{'busaddress': 'gpu-2', 'state': 'Free', 'vgpuprofilename': 'P40'}], 'operations': []}
        if action == 'profiles':
            return PROFILES
        if action in {'release', 'claim'}:
            return {action: payload['uuid']}
        policies[payload['domain_id']] = validate_policy(payload['policy'], ['nvidia-51', 'nvidia-53'])
        return {'saved': True}

    async def human_call(identity, command, params):
        return {'listUsers': {'user': [{'id': 'owner', 'state': 'enabled'}]},
                'listAccounts': {'account': [{'name': 'admin', 'domainid': 'root', 'accounttype': 1, 'state': 'enabled'}]},
                'listDomains': {'domain': DOMAINS}}[command]

    async def chain(agent):
        return [await service.agent('main'), agent] if agent['id'] == 'child' else [agent]

    monkeypatch.setattr('dirigentenstab.service.helper_call', helper_call)
    service.human_call, service.agent_chain = human_call, chain
    return SimpleNamespace(store=store, service=service, policies=policies, calls=calls,
                           owner={**private, '_session': 'session'})


def saved_order(e):
    return [payload['domain_id'] for action, payload in e.calls if action == 'set_policy']


async def test_plan_without_widening_saves_only_the_agent(environment):
    e = environment
    e.policies.update(root=policy(['nvidia-51'], -1, subgroup_requests=True), unmanaged=policy(['nvidia-51'], 4, subgroup_requests=True),
                      main=policy(['nvidia-51'], 2, subgroup_requests=True))
    wanted = policy(['nvidia-51'], 1, subgroup_requests=True)
    plan = await e.service.gpu_policy_plan(e.owner, 'child', wanted)
    assert plan['changes'] == [] and plan['activated'] == [] and describe_plan(plan) == []
    await e.service.gpu_apply_policy(e.owner, plan)
    assert saved_order(e) == ['child'] and e.policies['child'] == wanted


async def test_plan_widens_profiles_max_and_flags_in_two_ancestors_top_down(environment):
    e = environment
    e.policies.update(root=policy(['nvidia-51'], -1), unmanaged=policy(['nvidia-51'], 1), main=policy(['nvidia-51'], 2))
    wanted = policy(['nvidia-51', 'nvidia-53'], 3, release_on_stop=True)
    plan = await e.service.gpu_policy_plan(e.owner, 'child', wanted)
    by_domain = {c['domain_id']: c for c in plan['changes']}
    assert list(by_domain) == ['root', 'unmanaged', 'main']  # missing managed ancestors included, ROOT first
    assert by_domain['root']['profiles'] == ['GRID P40-24Q'] and by_domain['root']['max'] is None
    assert by_domain['unmanaged']['max'] == [1, 3] and by_domain['main']['max'] == [2, 3]
    assert by_domain['main']['flags'] == ['release_on_stop'] and by_domain['main']['name'] == 'Main Agent'
    assert by_domain['unmanaged']['name'] == 'ROOT/Unmanaged'  # no hub agent: domain path
    assert 'Main Agent: allow GRID P40-24Q; max 2 to 3; enable "Release GPU when its VM stops"' in describe_plan(plan)
    await e.service.gpu_apply_policy(e.owner, plan)
    assert saved_order(e) == ['root', 'unmanaged', 'main', 'child']
    assert e.policies['main']['max_allocations'] == 3 and e.policies['child'] == wanted


async def test_plan_lists_explicit_sibling_policies_that_become_effective(environment):
    e = environment
    e.policies.update(root=policy(['nvidia-51'], -1), unmanaged=policy(['nvidia-51'], 5), main=policy(['nvidia-51'], 5),
                      sibling=policy(['nvidia-51', 'nvidia-53'], 5))
    plan = await e.service.gpu_policy_plan(e.owner, 'child', policy(['nvidia-53'], 1))
    assert plan['activated'] == [{'domain_id': 'sibling', 'name': 'Sibling Agent', 'profiles': ['GRID P40-24Q'],
                                  'max': None, 'flags': []}]
    assert 'Also becomes more effective for Sibling Agent: allow GRID P40-24Q' in describe_plan(plan)


async def test_plan_rejects_invalid_quota_before_any_save(environment):
    e = environment
    with pytest.raises(ValueError, match='explicit quota'):
        await e.service.gpu_policy_plan(e.owner, 'child', policy(['nvidia-51'], -1))
    assert saved_order(e) == []


async def request(e, profiles=('GRID P40-24Q',), maximum=None, call_id='call'):
    return await e.service.request_gpu_profiles('child', list(profiles), 'Need a bigger vGPU', maximum,
                                                conversation_id='conversation', run_id='run', call_id=call_id)


async def test_gpu_request_is_validated_idempotent_and_limited(environment):
    e = environment
    row = await request(e, ['GRID P40-24Q', 'nvidia-51'], 3)
    assert row['status'] == 'pending' and row['command'] == 'grantGpuPolicy'
    assert row['params'] == {'profiles': [{'id': 'nvidia-51', 'name': 'GRID P40-8Q'}, {'id': 'nvidia-53', 'name': 'GRID P40-24Q'}],
                             'max_allocations': 3}
    assert (await request(e, ['GRID P40-24Q', 'nvidia-51'], 3))['id'] == row['id']
    with pytest.raises(ValueError, match='Unknown host vGPU profile'):
        await request(e, ['GRID nothing'], call_id='other')
    forged = {'profiles': [{'id': 'nvidia-53', 'name': 'Anything'}], 'max_allocations': None}
    with pytest.raises(ValueError, match='exact host vGPU profiles'):
        await e.service.request_escalation('child', 'Forged', 'Forged', 'grantGpuPolicy', forged,
                                           conversation_id='conversation', run_id='run', call_id='forged')
    for index in range(2):
        await request(e, call_id=f'fill-{index}')
    with pytest.raises(Exception, match='open escalation requests'):
        await request(e, call_id='over')
    assert e.policies == {}  # requesting never changes policy


async def test_approval_applies_the_plan_top_down_and_stores_it(environment):
    e = environment
    e.policies.update(root=policy(['nvidia-51'], -1), unmanaged=policy(['nvidia-51'], 5), main=policy(['nvidia-51'], 1),
                      child=policy(['nvidia-51'], 1))
    row = await request(e, maximum=2)
    decided = await e.service.decide_escalation(e.owner, row['id'], True)
    assert decided['status'] == 'approved'
    assert saved_order(e) == ['root', 'unmanaged', 'main', 'child']
    assert e.policies['unmanaged']['max_allocations'] == 5  # only raised as far as needed
    assert e.policies['child']['profiles'] == ['nvidia-51', 'nvidia-53'] and e.policies['child']['max_allocations'] == 2
    assert e.policies['main']['max_allocations'] == 2
    assert [c['domain_id'] for c in decided['result']['applied']] == ['root', 'unmanaged', 'main', 'child']


async def test_denial_changes_nothing_and_approval_revalidates(environment):
    e = environment
    denied = await e.service.decide_escalation(e.owner, (await request(e))['id'], False)
    assert denied['status'] == 'deferred' and saved_order(e) == []
    row = await request(e, call_id='second')
    # The host no longer offers the profile when the human decides: the request fails without any change.
    import dirigentenstab.service as module
    original = module.helper_call

    async def gone(settings, action, **payload):
        result = await original(settings, action, **payload)
        if action == 'status':
            result['profiles'] = PROFILES[:1]
        return result
    module.helper_call = gone
    try:
        failed = await e.service.decide_escalation(e.owner, row['id'], True)
    finally:
        module.helper_call = original
    assert failed['status'] == 'failed' and saved_order(e) == []


async def test_grant_for_a_subagent_is_usable_max_one_and_capacity_requests_on_its_chain(environment):
    e = environment
    row = await request(e)
    plan = await e.service.gpu_grant_plan(e.owner, row['id'])
    assert [c['domain_id'] for c in plan['changes']] == ['root', 'unmanaged', 'main']
    assert plan['target']['policy'] == policy(['nvidia-53'], 1, subgroup_requests=True)
    assert all(c['policy']['subgroup_requests'] and c['policy']['max_allocations'] in {1, -1} for c in plan['changes'])
    assert 'enable "GPU capacity requests"' in describe_plan(plan)[0]


async def test_grant_for_main_agent_does_not_add_capacity_requests(environment):
    from dirigentenstab.limits import APP_ROOT_AGENT
    e = environment
    e.store.execute('UPDATE agents SET id=? WHERE id=?', (APP_ROOT_AGENT, 'main'))
    e.store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                    ('main-conversation', APP_ROOT_AGENT, 'owner', 'GPU', 1, e.store.seal([])))
    e.store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                    ('main-run', 'main-conversation', 'running', APP_ROOT_AGENT, 1, 1, e.store.seal([])))
    row = await e.service.request_gpu_profiles(APP_ROOT_AGENT, ['GRID P40-8Q'], 'Need it', None, conversation_id='main-conversation',
                                               run_id='main-run', call_id='main-call')
    plan = await e.service.gpu_grant_plan(e.owner, row['id'])
    assert plan['target']['policy'] == policy(['nvidia-51'], 1)


async def devices(e, uuids, call_id='devices'):
    return await e.service.request_gpu_devices('child', uuids, 'Need the whole GPU', conversation_id='conversation',
                                               run_id='run', call_id=call_id)


async def test_device_request_is_validated_and_canonical(environment):
    e = environment
    row = await devices(e, [UUIDS[1].upper(), UUIDS[0], UUIDS[0]])
    assert row['status'] == 'pending' and row['command'] == 'assignGpuDevices' and row['params'] == {'uuids': UUIDS[:2]}
    assert row['description'] == 'Assign GPU devices to this agent: ' + ', '.join(UUIDS[:2])
    for bad in ([], ['not-a-uuid'], [123], UUIDS[0], [str(n) * 36 for n in range(17)]):
        with pytest.raises((ValueError, AttributeError)):
            await devices(e, bad, call_id='bad')
    for forged in ({'uuids': [UUIDS[1], UUIDS[0]]}, {'uuids': [UUIDS[0].upper()]}, {'uuids': UUIDS[:1], 'x': 1}, {'uuids': [UUIDS[0]] * 2}):
        with pytest.raises(ValueError, match='canonical'):
            await e.service.request_escalation('child', 'Forged', 'Forged', 'assignGpuDevices', forged,
                                               conversation_id='conversation', run_id='run', call_id='forged')
    assert not [c for c in e.calls if c[0] in {'release', 'claim'}]


async def test_device_approval_releases_foreign_owner_then_claims_for_the_agent_domain(environment):
    e = environment
    row = await devices(e, UUIDS)
    decided = await e.service.decide_escalation(e.owner, row['id'], True)
    assert decided['status'] == 'approved' and decided['result'] == {'assigned': UUIDS}
    assert [(a, p['uuid']) for a, p in e.calls if a in {'release', 'claim'}] == [
        ('release', UUIDS[0]), ('claim', UUIDS[0]), ('claim', UUIDS[1])]
    assert all(p['domain_id'] == 'child' for a, p in e.calls if a == 'claim')


async def test_device_dismissal_changes_nothing(environment):
    e = environment
    decided = await e.service.decide_escalation(e.owner, (await devices(e, UUIDS))['id'], False)
    assert decided['status'] == 'deferred' and not [c for c in e.calls if c[0] in {'release', 'claim'}]


def gpu(address, name, managed, memory, *slices):
    return {'address': address, 'name': name, 'managed': managed, 'memory': memory,
            'slices': [{'uuid': i, 'profile': profile, 'memory': size} for i, profile, size in slices]}


def device(identifier, profile, state='Free', vm=None, **extra):
    return {'busaddress': identifier, 'vgpuprofilename': profile, 'state': state, 'managedstate': 'Managed',
            **({'virtualmachineid': vm, 'virtualmachinename': 'leak-' + vm} if vm else {}), **extra}


def gpu_status(gpus, devices, pools=(), operations=(), **extra):
    return {'gpus': gpus, 'devices': devices, 'pools': list(pools), 'operations': list(operations),
            'profiles': [{'id': 'nvidia-51', 'name': 'GRID P40-8Q', 'memory': 8192}], **extra}


THREE = gpu_status(
    [gpu('0000:07:00.0', 'Tesla P40', True, 24576, ('b', 'GRID P40-8Q', 8192), ('a', 'GRID P40-8Q', 8192), ('c', 'GRID P40-8Q', 8192)),
     gpu('0000:41:00.0', 'Tesla P40', False, 24576, ('d', 'GRID P40-12Q', 12288), ('e', 'GRID P40-2Q', 2048)),
     gpu('0000:81:00.0', None, False, 49152)],
    [device('a', 'GRID P40-8Q', 'Allocated', 'vm-1'), device('b', 'GRID P40-8Q'),
     device('c', 'GRID P40-8Q', managedstate='Unmanaged'), device('d', 'GRID P40-12Q', 'Allocated', 'vm-2')],
    [{'uuid': 'b', 'domain_id': 'child', 'profile': 'nvidia-51'}],
    [{'id': 'op-1', 'phase': 'preparing', 'updated': 1, 'command': 'startVirtualMachine', 'agent_id': 'child',
      'vm_id': 'vm-1', 'vm_name': None},
     {'id': 'op-2', 'phase': 'dispatching', 'updated': 1, 'command': 'deployVirtualMachine', 'agent_id': 'sibling',
      'vm_id': None, 'vm_name': 'secret-name'},
     {'id': 'op-3', 'phase': 'completed', 'updated': 1}])
AGENTS = {'child': {'name': 'Child Agent', 'domain_id': 'child'}}


def rows(block):
    return [(s['profile'], s['state'], s['vm'], s['agent']) for s in block['slices']]


def test_overview_without_and_with_several_gpus():
    empty = overview(gpu_status([], []), {}, {}, {})
    assert empty == {'gpus': [], 'operations': [], 'outdated': False}
    result = overview(THREE, {'vm-1': 'web-1'}, AGENTS, {'vm-1': 'child', 'vm-2': 'sibling'})
    first, second, third = result['gpus']
    assert [(g['name'], g['address'], g['managed'], g['used'], g['memory']) for g in result['gpus']] == [
        ('Tesla P40', '07:00.0', True, 8192, 24576), ('Tesla P40', '41:00.0', False, 12288, 24576),
        ('GPU', '81:00.0', False, 0, 49152)]
    assert rows(first) == [('GRID P40-8Q', 'in use', 'web-1', 'Child Agent'), ('GRID P40-8Q', 'free', None, 'Child Agent'),
                           ('GRID P40-8Q', 'reserved', None, None)]
    # Not in CloudStack's list: reserved. Mixed profiles stay apart.
    assert rows(second) == [('GRID P40-12Q', 'in use', None, None), ('GRID P40-2Q', 'reserved', None, None)]
    assert third['slices'] == []
    stale = overview(gpu_status([gpu('0000:07:00.0', 'P40', True, 24576)], [device('x', 'GRID P40-8Q')]), {}, {}, {})
    assert [rows(block) for block in stale['gpus']] == [[], [('GRID P40-8Q', 'missing on the host', None, None)]]


def test_overview_never_carries_hidden_names():
    result = overview(THREE, {}, {}, {'vm-1': 'child', 'vm-2': 'sibling'})
    text = json.dumps(result)
    assert not any(hidden in text for hidden in ('leak', 'secret-name', 'Child', 'sibling', 'vm-1', 'vm-2'))
    assert [o['id'] for o in result['operations']] == ['op-1', 'op-2']
    visible = overview(THREE, {'vm-1': 'web-1'}, AGENTS, {})['operations']
    assert [(o['vm'], o['agent']) for o in visible] == [('web-1', 'Child Agent'), (None, None)]


def test_overview_from_an_older_helper():
    old = gpu_status([], [device('a', 'GRID P40-8Q', 'Allocated', 'vm-1', gpucardname='Tesla P40', parentgpudeviceid='1'),
                          device('b', 'GRID V100-16Q', gpucardname='Tesla V100', parentgpudeviceid='2')],
                     operations=[{'id': 'op-1', 'phase': 'preparing', 'updated': 1}])
    del old['gpus']
    result = overview(old, {'vm-1': 'web-1'}, {}, {})
    assert result['outdated'] and [(g['name'], g['address'], g['memory'], g['used']) for g in result['gpus']] == [
        ('Tesla P40', None, None, 8192), ('Tesla V100', None, None, 0)]
    assert result['operations'][0]['command'] is None and result['operations'][0]['id'] == 'op-1'


async def test_overview_service_uses_the_viewers_own_vm_list(environment, monkeypatch):
    e, asked = environment, []

    async def helper_call(settings, action, **payload):
        asked.append((action, payload))
        return THREE

    async def human_call(identity, command, params=None):
        return {'listDomains': {'domain': [d for d in DOMAINS if identity['type'] == 1 or d['id'] == 'sibling']},
                'listVirtualMachines': {'virtualmachine': [{'id': 'vm-1', 'name': 'web-1'}] if identity['type'] == 1 else []}}[command]
    monkeypatch.setattr('dirigentenstab.service.helper_call', helper_call)
    e.service.human_call = human_call
    e.store.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key) VALUES(?,?,?,?)', ('vm-1', 'child', 'u', b''))
    owner = await e.service.gpu_overview(e.owner)
    assert rows(owner['gpus'][0])[0] == ('GRID P40-8Q', 'in use', 'web-1', 'Child Agent')
    limited = await e.service.gpu_overview({**e.owner, 'type': 2})
    assert rows(limited['gpus'][0])[0] == ('GRID P40-8Q', 'in use', None, None)
    assert 'web-1' not in json.dumps(limited) and 'Child' not in json.dumps(limited)
    assert asked == [('status', {'session': 'session'})] * 2
    with pytest.raises(PermissionError):
        await e.service.gpu_overview({**e.owner, '_agent_id': 'child'})

    async def slow(settings, action, **payload):
        await asyncio.sleep(5)
    monkeypatch.setattr('dirigentenstab.service.helper_call', slow)
    monkeypatch.setattr('dirigentenstab.service.GPU_STATUS_SECONDS', .01)
    with pytest.raises(TimeoutError):
        await e.service.gpu_overview(e.owner)


async def test_only_slices_of_the_managed_gpu_can_be_assigned(environment, monkeypatch):
    status = gpu_status([gpu('0000:07:00.0', 'P40', True, 24576, ('a', 'GRID P40-8Q', 8192)),
                         gpu('0000:41:00.0', 'P40', False, 24576, ('b', 'GRID P40-8Q', 8192))],
                        [device('a', 'GRID P40-8Q'), device('b', 'GRID P40-8Q')], domains=DOMAINS, policies={})

    async def helper_call(settings, action, **payload):
        return status
    monkeypatch.setattr('dirigentenstab.service.helper_call', helper_call)
    assert set((await environment.service.gpu_agent_settings(environment.owner, 'main'))['free']) == {'a'}


WHOLE = {'id': 'whole', 'gpucount': 1, 'gpucardid': 'card', 'vgpuprofileid': 'profile', 'vgpuprofilename': 'passthrough'}


def test_only_certain_whole_gpu_offerings_are_passthrough():
    assert is_passthrough(WHOLE) and is_passthrough({**WHOLE, 'gpucount': '2'})
    for uncertain in ({'vgpuprofilename': 'GRID P40-24Q'}, {'vgpuprofilename': 'Passthrough'}, {'vgpuprofilename': None},
                      {'vgpuprofileid': None}, {'gpucardid': None}):
        assert not is_passthrough({**WHOLE, **uncertain})
    assert not is_passthrough({'id': 'cpu'})
    for broken in ({**WHOLE, 'gpucount': 0}, {'details': {'pciDevice': 'Group', 'vgpuType': 'passthrough'}}):
        with pytest.raises(PermissionError, match='positive native GPU count'):
            is_passthrough(broken)


def card(address, vm=None, **values):
    return {'busaddress': address, 'gpudevicetype': 'PCI', 'vgpuprofilename': 'passthrough', 'managedstate': 'Managed',
            'gpucardname': 'NVIDIA Corporation GA102GL [RTX A6000]', 'state': 'Allocated' if vm else 'Free',
            **({'virtualmachineid': vm, 'virtualmachinename': 'leak-' + vm} if vm else {}), **values}


def test_overview_shows_whole_cards_beside_sliced_ones():
    status = gpu_status(
        [gpu('0000:07:00.0', 'Tesla P40', True, 24576, ('a', 'GRID P40-8Q', 8192)), gpu('0000:0a:00.0', 'Tesla P40', True, 24576),
         gpu('0000:0b:00.0', 'Tesla P40', True, 24576)],
        [device('a', 'GRID P40-8Q', 'Allocated', 'vm-1')],
        cards=[card('07:00.0', gpudevicetype='VGPUOnly', state='PartiallyAllocated'), card('0a:00.0'), card('0b:00.0', 'vm-2'),
               card('0001:03:00.0', 'vm-3'), card('08:00.0', 'vm-1'), card('09:00.0'), card('0c:00.0', state='Error'),
               card('0d:00.0', vgpuprofilename='NVIDIA A6000-8Q')])  # an SR-IOV function is not a whole card
    result = overview(status, {'vm-1': 'web-1'}, AGENTS, {'vm-1': 'child', 'vm-2': 'sibling'})
    assert [(g['address'], g['whole'], rows(g)) for g in result['gpus']] == [
        ('07:00.0', False, [('GRID P40-8Q', 'in use', 'web-1', 'Child Agent')]),
        ('08:00.0', True, [('Whole GPU', 'in use', 'web-1', 'Child Agent')]),
        ('09:00.0', True, [('Whole GPU', 'free', None, None)]),
        ('0a:00.0', False, []),
        ('0b:00.0', True, [('Whole GPU', 'in use', None, None)]),  # kept for its stopped VM
        ('0c:00.0', True, [('Whole GPU', 'missing on the host', None, None)]),
        ('0001:03:00.0', True, [('Whole GPU', 'in use', None, None)])]
    assert result['gpus'][1]['name'] == 'RTX A6000' and 'leak' not in json.dumps(result)


async def test_overview_without_the_helper_lists_whole_cards_for_platform_administrators(environment, monkeypatch):
    e = environment
    e.service.settings.gpu_helper_socket = ''

    async def human_call(identity, command, params=None):
        return {'listDomains': {'domain': DOMAINS}, 'listVirtualMachines': {'virtualmachine': [{'id': 'vm-1', 'name': 'web-1'}]},
                'listGpuDevices': {'gpudevice': [card('07:00.0', 'vm-1', hostname='kvm1'), card('07:00.0', hostname='kvm2'),
                                                 device('a', 'GRID P40-8Q', gpudevicetype='MDEV')]}}[command]
    e.service.human_call = human_call
    result = await e.service.gpu_overview(e.owner)
    assert [(g['address'], rows(g)) for g in result['gpus']] == [
        ('kvm1 07:00.0', [('Whole GPU', 'in use', 'web-1', None)]), ('kvm2 07:00.0', [('Whole GPU', 'free', None, None)])]
    assert not result['outdated'] and e.calls == []
    with pytest.raises(PermissionError):
        await e.service.gpu_overview({**e.owner, 'type': 2})

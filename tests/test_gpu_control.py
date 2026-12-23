import asyncio
import copy
import json
import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from dirigentenstab.gpu import FLAGS, effective_policy, operation_id, validate_policy
from dirigentenstab.gpu_control import Controller, Journal, NativeHost, NativeHosts, native_host
from dirigentenstab.limits import APP_ROOT_AGENT
from dirigentenstab.store import Store
from dirigentenstab.cloud import CloudError
from dirigentenstab.diagnostics import OperationError

ROOT, MAIN, CHILD, OTHER = 'root-domain', 'main-domain', 'child-domain', 'other-domain'
P8, P24, P2 = 'nvidia-51', 'nvidia-53', 'nvidia-47'
SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


def policy(maximum=3, **overrides):
    return {'profiles': [P8, P24, P2], 'max_allocations': maximum,
            **{flag: True for flag in FLAGS}, **overrides}


class Host:
    def __init__(self, parent='0000:07:00.0'):
        self.items, self.attached, self.calls = {}, set(), []
        self.fail_once = False
        self.parent = parent

    def cards(self):
        return [self]

    def address(self):
        return self.parent

    def defined(self, identifier):
        return identifier in self.items

    def profiles(self):
        return {p: {'id': p, 'name': name, 'maximum': maximum, 'memory': memory, 'heads': 4,
                    'available': 0 if any(x['profile'] != p for x in self.items.values()) else maximum - len(self.items)}
                for p, name, maximum, memory in [(P8, 'GRID P40-8Q', 3, 8192),
                                                (P24, 'GRID P40-24Q', 1, 24576), (P2, 'GRID P40-2Q', 12, 2048)]}

    def devices(self):
        return copy.deepcopy(self.items)

    def gpus(self):
        return [{'address': self.parent, 'managed': True, 'memory': 24576, 'slices': [
            {'uuid': i, 'profile': self.profiles()[d['profile']]['name'], 'memory': self.profiles()[d['profile']]['memory']}
            for i, d in self.items.items()]}]

    async def attachments(self):
        return set(self.attached)

    async def create(self, identifier, profile):
        if identifier not in self.items:
            assert self.profiles()[profile]['available'] > 0
            self.calls.append(('create', identifier, profile))
            self.items[identifier] = {'uuid': identifier, 'profile': profile}
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError('Interrupted after kernel mdev creation')

    async def remove(self, identifier):
        if identifier not in self.items:
            return
        assert identifier not in self.attached
        self.calls.append(('remove', identifier, self.items[identifier]['profile']))
        del self.items[identifier]


class Native:
    def __init__(self, host):
        self.host, self.devices, self.vms = host, {}, {}
        self.quotas = {MAIN: 3, CHILD: 2, OTHER: 3}
        self.detach, self.calls, self.pending = {}, [], False
        self.offers = {'o8': {'id': 'o8', 'gpucount': 1, 'vgpuprofilename': 'GRID P40-8Q', 'vgpuprofileid': 'profile8'},
                       'o24': {'id': 'o24', 'gpucount': 1, 'vgpuprofilename': 'GRID P40-24Q', 'vgpuprofileid': 'profile24'},
                       'o24x2': {'id': 'o24x2', 'gpucount': 2, 'vgpuprofilename': 'GRID P40-24Q', 'vgpuprofileid': 'profile24'},
                       'whole': {'id': 'whole', 'gpucount': 1, 'gpucardid': 'p40', 'vgpuprofilename': 'passthrough',
                                 'vgpuprofileid': 'profile-whole'},
                       'cpu': {'id': 'cpu', 'gpucount': 0}}
        self.scope = None

    def domains(self):
        result = [{'id': ROOT, 'name': 'ROOT', 'level': 0},
                  {'id': MAIN, 'name': 'Main', 'level': 1, 'parentdomainid': ROOT},
                  {'id': CHILD, 'name': 'Child', 'level': 2, 'parentdomainid': MAIN},
                  {'id': OTHER, 'name': 'Other', 'level': 1, 'parentdomainid': ROOT}]
        for item in result:
            item['gpulimit'] = self.quotas.get(item['id'], -1)
            item['gputotal'] = sum(1 for d in self.devices.values() if d.get('virtualmachineid') in self.vms and
                (self.vms[d['virtualmachineid']]['domainid'] == item['id'] or item['id'] == MAIN and
                 self.vms[d['virtualmachineid']]['domainid'] == CHILD))
        return result

    async def raw(self, command, params=None):
        params = params or {}
        self.calls.append((command, dict(params)))
        if command == 'listDomains':
            values = self.domains()
            if self.scope:
                values = [d for d in values if d['id'] == self.scope or self.scope == MAIN and d['id'] == CHILD]
            return {'domain': [d for d in values if not params.get('id') or d['id'] == params['id']]}
        if command == 'listResourceLimits':
            return {'resourcelimit': [{'max': self.quotas[params['domainid']]}]}
        if command == 'updateResourceLimit':
            self.quotas[params['domainid']] = params['max']
            return {'success': True}
        if command == 'listGpuDevices':
            return {'gpudevice': list(copy.deepcopy(self.devices).values())}
        if command == 'listAsyncJobs':
            return {'asyncjobs': [{'jobstatus': 0}] if self.pending else []}
        if command == 'unmanageGpuDevice':
            self.devices[params['ids']]['managedstate'] = 'Unmanaged'
            return {'success': True}
        if command == 'deleteGpuDevice':
            del self.devices[params['ids']]
            return {'success': True}
        if command == 'discoverGpuDevices':
            for card in self.host.cards():
                for key, item in card.items.items():
                    self.devices.setdefault(key, {'id': key, 'busaddress': key, 'gpudevicetype': 'MDEV',
                        'hostid': 'host', 'vgpuprofilename': card.profiles()[item['profile']]['name'],
                        'state': 'Free', 'managedstate': 'Managed'})
            return {'success': True}
        if command == 'listServiceOfferings':
            return {'serviceoffering': [o for o in self.offers.values() if o['id'] == params.get('id')]}
        if command == 'listVirtualMachines':
            return {'virtualmachine': [copy.deepcopy(v) for v in self.vms.values()
                                      if v['id'] == params.get('id') or params.get('name') and v.get('name') == params['name']]}
        if command == 'listAccounts':
            return {'account': [{'id': d + '-account', 'name': d + '-owner', 'domainid': d}
                                 for d in (MAIN, CHILD, OTHER) if d + '-account' == params.get('id')]}
        if command == 'updateConfiguration':
            self.detach[params['domainid']] = params['value'] == 'true'
            return {'success': True}
        raise AssertionError(command)

    async def catalogue(self):
        params = [{'name': k, 'type': 'string'} for k in ('id', 'serviceofferingid', 'templateid', 'zoneid', 'name')]
        return {name: {'params': params} for name in ('deployVirtualMachine', 'startVirtualMachine',
                'stopVirtualMachine', 'changeServiceForVirtualMachine')}


class Scoped:
    def __init__(self, native, domain):
        self.native, self.domain = native, domain

    async def raw(self, command, params=None):
        old = self.native.scope
        self.native.scope = self.domain
        try:
            return await self.native.raw(command, params)
        finally:
            self.native.scope = old

    async def catalogue(self):
        return await self.native.catalogue()


@pytest.fixture
async def controller(tmp_path):
    key = tmp_path / 'key'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'app.db'), str(key))
    agents = {APP_ROOT_AGENT: MAIN, 'child': CHILD, 'other': OTHER}
    for aid, domain in agents.items():
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                      (aid, aid, domain, domain+'-account', aid+'-user', store.seal({})))
        store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                      ('conversation-'+aid, aid, 'human', 'GPU task', 1, store.seal([])))
        store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                      ('run-'+aid, 'conversation-'+aid, 'running', aid, 1, 1, store.seal([])))
    store.execute('INSERT INTO managed_templates(id,name) VALUES(?,?)', ('base', 'Synthetic base'))
    store.execute('INSERT INTO sessions VALUES(?,?,?,?)', ('human-session', 'csrf', store.seal(
                  {'userid': 'human', 'account': 'admin', 'domainid': ROOT, 'type': 1}), 99999999999))
    host, native = Host(), None
    native = Native(host)
    class Service:
        human_type = 1
        gpu_local = False
        async def agent(self, aid):
            value = store.one('SELECT * FROM agents WHERE id=? AND enabled=1', (aid,))
            if not value:
                raise PermissionError('Unknown agent')
            return value
        async def execution_identity(self, aid, human_id):
            agent = await self.agent(aid)
            result = await (await self.cloud_client(agent)).raw('listDomains', {'id': agent['domain_id']})
            if not any(domain['id'] == agent['domain_id'] for domain in result.get('domain', [])):
                raise PermissionError('Native authority revoked')
            return {'_agent_id': aid, 'userid': human_id, 'domainid': agent['domain_id'], 'type': 2}
        async def cloud_client(self, agent):
            return Scoped(native, agent['domain_id'])
        async def authorize(self, identity, aid):
            agent = await self.agent(aid)
            allowed = {identity['domainid']}
            if identity['domainid'] == MAIN:
                allowed.add(CHILD)
            if identity['type'] != 1 and agent['domain_id'] not in allowed:
                raise PermissionError('Agent outside your CloudStack domain')
            return agent
        async def human_call(self, identity, command, params):
            if command == 'listUsers':
                return {'user': [{'id': identity['userid'], 'state': 'enabled'}]}
            return {'account': [{'name': identity['account'], 'domainid': identity['domainid'],
                                 'accounttype': self.human_type, 'state': 'enabled'}]}
        def redact(self, value):
            return value
        async def recover_deployments(self, operation_id=None):
            return
        async def execute(self, aid, command, params, *, managed=False):
            assert managed == (command == 'deployVirtualMachine')
            assert self.gpu_local, 'Controller native dispatch must not re-enter the GPU helper'
            await asyncio.sleep(.01)
            if command == 'deployVirtualMachine':
                agent = await self.agent(aid)
                vm_id = 'vm-'+str(len(native.vms))
                offering = native.offers[params['serviceofferingid']]
                device = next(d for d in native.devices.values() if d['state'] == 'Free' and
                              d['managedstate'] == 'Managed' and d['vgpuprofilename'] == offering['vgpuprofilename'])
                device.update(state='Allocated', virtualmachineid=vm_id)
                host.attached.add(device['busaddress'])
                vm = {'id': vm_id, 'state': 'Running', 'domainid': agent['domain_id'],
                      'account': agent['domain_id']+'-owner', 'serviceofferingid': offering['id']}
                native.vms[vm_id] = vm
                store.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key) VALUES(?,?,?,?)',
                              (vm_id, aid, 'dirigent', store.seal('synthetic')))
                store.execute('INSERT INTO vm_deployments VALUES(?,?,?,?,?,?,?)',
                              (self.gpu_deployment_id, aid, 'managed-'+vm_id, store.seal(params), vm_id, 'complete', 1))
            else:
                vm = native.vms[params['id']]
                if command == 'stopVirtualMachine':
                    vm['state'] = 'Stopped'
                elif command == 'changeServiceForVirtualMachine':
                    vm['serviceofferingid'] = params['serviceofferingid']
                for device in native.devices.values():
                    if device.get('virtualmachineid') == vm['id']:
                        host.attached.discard(device['busaddress'])
                        if command == 'changeServiceForVirtualMachine' or native.detach.get(vm['domainid']):
                            device.pop('virtualmachineid', None)
                            device['state'] = 'Free'
            return {'virtualmachine': copy.deepcopy(vm)}
    service = Service()
    service.store = store
    c = Controller(service, native, Journal(tmp_path / 'root-policy.db'), host, 'host')
    for domain, maximum in ((ROOT, -1), (MAIN, 3), (CHILD, 2), (OTHER, 3)):
        await c.dispatch({'action': 'set_policy', 'session': 'human-session', 'domain_id': domain,
                          'policy': policy(maximum)}, 10001)
    return c


def request(call, command='deployVirtualMachine', agent=APP_ROOT_AGENT, **params):
    if command == 'deployVirtualMachine':
        params = {'templateid': 'base', 'serviceofferingid': 'o8', 'zoneid': 'zone', **params}
    return {'action': 'execute', 'session': 'human-session', 'agent_id': agent, 'command': command, 'params': params,
            'context': {'run_id': 'run-'+agent, 'call_id': call}}


@pytest.fixture
async def gpu_socket(controller, tmp_path, monkeypatch):
    from dirigentenstab import gpu

    monkeypatch.syspath_prepend(str(SCRIPTS))
    from gpu_helper import connection

    unpack = gpu.struct.unpack
    def root_peer(format, data):
        values = unpack(format, data)
        return (values[0], 0, values[2]) if format == '3i' else values
    monkeypatch.setattr(gpu.struct, 'unpack', root_peer)
    directory = tempfile.mkdtemp(prefix='ds-gpu-', dir='/tmp')  # tmp_path can exceed the AF_UNIX path limit
    path = directory + '/s'
    try:
        async with await asyncio.start_unix_server(lambda r, w: connection(controller, r, w), path=path,
                                                   limit=65537):
            yield SimpleNamespace(gpu_helper_socket=path)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.mark.parametrize('changed', [False, True])
async def test_definitive_gpu_rejection_crosses_socket_and_releases_operation_block(controller, gpu_socket,
                                                                                 monkeypatch, changed, caplog):
    from dirigentenstab.gpu import helper_call

    if not changed:
        identifier = '00000000-0000-0000-0000-000000000100'
        await controller.host.create(identifier, P8)
        controller.journal.write('INSERT INTO pools VALUES(?,?,?)', (identifier, MAIN, P8))
        await controller.cloud.raw('discoverGpuDevices')
    original = controller.service.execute
    reason = 'rootdisksize override (20 GB) is smaller than template size (25 GB)'

    async def rejected(aid, command, params, **options):
        controller.service.store.execute('INSERT INTO vm_deployments VALUES(?,?,?,?,?,?,?)',
            (controller.service.gpu_deployment_id, aid, 'rejected-vm', controller.service.store.seal(params),
             None, 'rejected', 1))
        raise CloudError('private-payload', rejected=True, public_detail=reason)
    monkeypatch.setattr(controller.service, 'execute', rejected)
    payload = request('native-rejection')
    with pytest.raises(CloudError) as failure:
        await helper_call(gpu_socket, payload.pop('action'), **payload)
    assert failure.value.rejected and failure.value.public_detail == reason
    assert reason in str(failure.value) and 'private-payload' not in caplog.text
    receipt = controller.journal.rows('SELECT phase,changed FROM operations')[0]
    assert receipt == {'phase': 'failed', 'changed': int(changed)}
    assert not controller.cloud.vms and len(controller.host.items) == 1
    before = list(controller.host.calls)
    monkeypatch.setattr(controller.service, 'execute', original)
    corrected = request('corrected-deployment', templateid='smaller-base')
    result = await helper_call(gpu_socket, corrected.pop('action'), **corrected)
    assert result['virtualmachine']['state'] == 'Running' and controller.host.calls == before


@pytest.mark.parametrize('failure', ['transport', 'async-job', 'poll-denial'])
async def test_uncertain_gpu_dispatch_stays_blocked_across_socket(controller, gpu_socket, monkeypatch, failure):
    from dirigentenstab.gpu import helper_call

    calls = []
    async def uncertain(aid, command, params, **options):
        calls.append(command)
        controller.service.store.execute('INSERT INTO vm_deployments VALUES(?,?,?,?,?,?,?)',
            (controller.service.gpu_deployment_id, aid, 'pending-vm', controller.service.store.seal(params),
             None, 'dispatched', 1))
        if failure == 'transport':
            raise RuntimeError('Native dispatch interrupted')
        raise CloudError('Native outcome needs review', rejected=failure == 'poll-denial',
                         public_detail='Polling denied' if failure == 'poll-denial' else 'No destination found')
    monkeypatch.setattr(controller.service, 'execute', uncertain)
    payload = request('uncertain-dispatch')
    with pytest.raises(OperationError) as error:
        await helper_call(gpu_socket, payload.pop('action'), **payload)
    assert error.value.reconciliation
    assert controller.journal.rows('SELECT phase FROM operations')[0]['phase'] == 'reconciliation'
    with pytest.raises(PermissionError, match='Another GPU operation requires reconciliation'):
        await controller.dispatch(request('do-not-repeat'), 10001)
    assert calls == ['deployVirtualMachine']


async def test_gpu_rediscovery_rejection_after_success_does_not_close_dispatch_failed(controller, gpu_socket, monkeypatch):
    from dirigentenstab.gpu import helper_call

    original = controller.cloud.raw
    async def rediscovery(command, params=None):
        if command == 'discoverGpuDevices' and controller.cloud.vms:
            raise CloudError('Native discovery denied', rejected=True)
        return await original(command, params)
    monkeypatch.setattr(controller.cloud, 'raw', rediscovery)
    payload = request('post-dispatch-discovery')
    with pytest.raises(OperationError) as error:
        await helper_call(gpu_socket, payload.pop('action'), **payload)
    assert error.value.reconciliation and len(controller.cloud.vms) == 1
    assert controller.journal.rows('SELECT phase FROM operations')[0]['phase'] == 'reconciliation'


def test_policy_ancestors_only_narrow_and_missing_fields_deny():
    chain = [{'id': ROOT}, {'id': MAIN}, {'id': CHILD}]
    docs = {ROOT: policy(-1), MAIN: policy(3), CHILD: policy(1, profiles=[P8], reconfigure_unused=False)}
    effective = effective_policy(chain, docs)
    assert effective['profiles'] == {P8} and effective['max_allocations'] == 1 and not effective['reconfigure_unused']
    del docs[MAIN]
    effective = effective_policy(chain, docs)
    assert not effective['profiles'] and effective['max_allocations'] == 0 and not any(effective[f] for f in FLAGS)
    with pytest.raises(ValueError):
        validate_policy({'profiles': [P8]}, [P8])


async def test_helper_rejects_untrusted_peer_forged_role_and_child_escalation(controller):
    with pytest.raises(PermissionError, match='backend'):
        await controller.dispatch(request('bad-peer'), 1000)
    controller.service.human_type = 2
    with pytest.raises(PermissionError, match='human platform'):
        await controller.dispatch({'action': 'set_policy', 'session': 'human-session', 'domain_id': MAIN,
                                   'policy': policy(3)}, 10001)
    controller.service.human_type = 1
    with pytest.raises(PermissionError, match='ancestor'):
        await controller.dispatch({'action': 'set_policy', 'session': 'human-session', 'domain_id': CHILD,
                                   'policy': policy(4)}, 10001)
    with pytest.raises(PermissionError):
        await controller.dispatch({**request('bad'), 'policy': policy(99)}, 10001)
    forged = request('identity', agent='child')
    forged['context']['run_id'] = 'run-'+APP_ROOT_AGENT
    with pytest.raises(PermissionError, match='server-side'):
        await controller.dispatch(forged, 10001)


async def test_serialized_three_8q_to_one_24q_and_idempotence(controller):
    calls = [request('eight-'+str(i)) for i in range(3)]
    results = await asyncio.gather(*(controller.dispatch(r, 10001) for r in calls))
    assert len(controller.host.items) == 3 and len({r['virtualmachine']['id'] for r in results}) == 3
    assert all(x['profile'] == P8 for x in controller.host.items.values())
    assert await controller.dispatch(calls[0], 10001) == results[0]
    assert len(controller.cloud.vms) == 3
    for index, result in enumerate(results):
        vm = result['virtualmachine']
        await controller.dispatch(request('stop-'+str(index), 'stopVirtualMachine', id=vm['id']), 10001)
        await controller.dispatch(request('cpu-'+str(index), 'changeServiceForVirtualMachine',
                                           id=vm['id'], serviceofferingid='cpu'), 10001)
    result = await controller.dispatch(request('full', serviceofferingid='o24'), 10001)
    assert result['virtualmachine']['serviceofferingid'] == 'o24'
    assert len(controller.host.items) == 1 and next(iter(controller.host.items.values()))['profile'] == P24
    assert sum(c[0] == 'remove' for c in controller.host.calls) == 3


async def test_domain_admin_can_reconfigure_unused_owned_24q_for_managed_8q(controller):
    first = await controller.dispatch(request('full-first', serviceofferingid='o24'), 10001)
    vm_id = first['virtualmachine']['id']
    await controller.dispatch(request('stop-full', 'stopVirtualMachine', id=vm_id), 10001)
    await controller.dispatch(request('release-full', 'changeServiceForVirtualMachine',
                                      id=vm_id, serviceofferingid='cpu'), 10001)
    controller.service.human_type = 2
    controller.service.store.execute('UPDATE sessions SET identity=? WHERE token_hash=?', (
        controller.service.store.seal({'userid': 'human', 'account': 'admin', 'domainid': MAIN, 'type': 2}),
        'human-session'))
    new = request('registered-image', templateid='new-private-cloud-image')
    proof = await controller.dispatch({**new, 'action': 'authorize'}, 10001)
    assert proof['profile'] == P8
    assert len(controller.host.items) == 1 and next(iter(controller.host.items.values()))['profile'] == P24
    results = [await controller.dispatch(new, 10001)]
    results.extend([await controller.dispatch(request('eight-next-'+str(i)), 10001) for i in range(2)])
    assert len({r['virtualmachine']['id'] for r in results}) == 3
    assert len(controller.host.items) == 3 and all(d['profile'] == P8 for d in controller.host.items.values())
    assert sum(call[0] == 'remove' for call in controller.host.calls) == 1
    assert not controller.service.gpu_local and controller.service.gpu_deployment_id is None
    receipt = await controller.dispatch({'action': 'result', 'session': 'human-session',
        'operation_id': operation_id(new['context']), 'run_id': new['context']['run_id']}, 10001)
    assert receipt['phase'] == 'completed' and receipt['result'] == results[0]


@pytest.mark.parametrize('action', ['execute', 'authorize'])
async def test_gpu_dispatch_rejects_another_humans_durable_run(controller, action):
    original = request('human-owned')
    await controller.dispatch(original, 10001)
    controller.service.store.execute('INSERT INTO sessions VALUES(?,?,?,?)', (
        'another-session', 'csrf', controller.service.store.seal(
            {'userid': 'another-human', 'account': 'admin', 'domainid': ROOT, 'type': 1}), 99999999999))
    before = list(controller.host.calls)
    with pytest.raises(PermissionError, match='human conversation owner'):
        await controller.dispatch({**original, 'session': 'another-session', 'action': action}, 10001)
    assert controller.host.calls == before and len(controller.cloud.vms) == 1


async def test_domain_admin_gpu_dispatch_stays_within_human_scope(controller):
    controller.service.human_type = 2
    controller.service.store.execute('UPDATE sessions SET identity=? WHERE token_hash=?', (
        controller.service.store.seal({'userid': 'human', 'account': 'admin', 'domainid': OTHER, 'type': 2}),
        'human-session'))
    with pytest.raises(PermissionError, match='outside your CloudStack domain'):
        await controller.dispatch(request('outside-human-domain'), 10001)
    with pytest.raises(PermissionError, match='human platform'):
        await controller.dispatch({'action': 'set_policy', 'session': 'human-session', 'domain_id': OTHER,
                                   'policy': policy(3)}, 10001)
    assert not controller.host.calls


async def test_failed_native_dispatch_restores_controller_local_guard(controller, monkeypatch):
    async def fail(*args, **kwargs):
        assert controller.service.gpu_local
        raise RuntimeError('Native dispatch interrupted')
    monkeypatch.setattr(controller.service, 'execute', fail)
    with pytest.raises(RuntimeError, match='interrupted'):
        await controller.dispatch(request('native-failure'), 10001)
    assert not controller.service.gpu_local and controller.service.gpu_deployment_id is None
    assert controller.journal.rows('SELECT phase FROM operations')[0]['phase'] == 'reconciliation'


@pytest.mark.parametrize('blocked', ['foreign', 'unknown', 'allocated', 'reserved', 'attached'])
async def test_pool_transition_never_changes_foreign_unknown_allocated_or_reserved(controller, blocked):
    result = await controller.dispatch(request('first'), 10001)
    vm_id = result['virtualmachine']['id']
    await controller.dispatch(request('stop', 'stopVirtualMachine', id=vm_id), 10001)
    item = next(iter(controller.host.items))
    if blocked == 'foreign':
        controller.journal.write('UPDATE pools SET domain_id=?', (OTHER,))
    elif blocked == 'unknown':
        controller.journal.write('DELETE FROM pools')
    elif blocked == 'allocated':
        controller.cloud.devices[item].update(state='Allocated', virtualmachineid='unrelated-vm')
    elif blocked == 'reserved':
        controller.cloud.devices[item]['virtualmachineid'] = 'reserved-vm'
    else:
        controller.host.attached.add(item)
    before = list(controller.host.calls)
    with pytest.raises(PermissionError):
        await controller.dispatch(request('change', serviceofferingid='o24'), 10001)
    assert controller.host.calls == before and item in controller.host.items


async def test_stale_cloudstack_free_state_never_reuses_an_attached_device(controller):
    result = await controller.dispatch(request('first'), 10001)
    item = next(iter(controller.host.items))
    assert item in controller.host.attached
    controller.cloud.devices[item].update(state='Free', virtualmachineid=None)
    before = list(controller.host.calls)
    with pytest.raises(PermissionError, match='disagrees with libvirt'):
        await controller.dispatch(request('second'), 10001)
    assert controller.host.calls == before
    assert list(controller.cloud.vms) == [result['virtualmachine']['id']]


@pytest.mark.parametrize('action', ['execute', 'authorize'])
async def test_agent_context_cannot_trigger_host_controller_without_human_session(controller, action):
    request_without_session = {key: value for key, value in request('agent-only').items() if key != 'session'}
    request_without_session['action'] = action
    before = list(controller.cloud.calls)
    with pytest.raises(PermissionError, match='unauthorized operations or fields'):
        await controller.dispatch(request_without_session, 10001)
    with pytest.raises(PermissionError, match='current human platform-administrator'):
        await controller.dispatch({**request_without_session, 'session': 'missing-session'}, 10001)
    assert controller.cloud.calls == before
    assert controller.host.calls == []


async def test_subgroup_restrictions_and_native_quota_drift_fail_closed(controller):
    await controller.dispatch({'action': 'set_policy', 'session': 'human-session', 'domain_id': MAIN,
                               'policy': policy(3, subgroup_requests=False)}, 10001)
    with pytest.raises(PermissionError, match='Subgroup'):
        await controller.dispatch(request('child', agent='child'), 10001)
    controller.cloud.quotas[MAIN] = 20
    with pytest.raises(PermissionError, match='quota'):
        await controller.dispatch(request('drift'), 10001)
    assert not controller.host.calls


async def test_interrupted_mdev_creation_recovers_without_duplicate_devices(controller):
    controller.host.fail_once = True
    saved = request('interrupted')
    with pytest.raises(RuntimeError, match='Interrupted'):
        await controller.dispatch(saved, 10001)
    assert len(controller.host.items) == 1
    result = await controller.dispatch(saved, 10001)
    assert result['virtualmachine']['state'] == 'Running'
    assert len(controller.host.items) == 1 and len(controller.cloud.vms) == 1
    assert controller.journal.rows('SELECT phase FROM operations')[0]['phase'] == 'completed'


async def test_lost_completed_result_is_reconciled_without_another_vm(controller):
    saved = request('lost-result')
    result = await controller.dispatch(saved, 10001)
    identifier = operation_id(saved['context'])
    controller.journal.phase(identifier, 'reconciliation')
    restored = await controller.dispatch(saved, 10001)
    assert restored['recovered'] and restored['virtualmachine']['id'] == result['virtualmachine']['id']
    assert len(controller.cloud.vms) == 1


async def test_parent_can_release_subgroup_but_sibling_cannot_touch_its_device(controller):
    result = await controller.dispatch(request('child-owned', agent='child'), 10001)
    vm_id = result['virtualmachine']['id']
    with pytest.raises(PermissionError):
        await controller.dispatch(request('foreign-stop', 'stopVirtualMachine', agent='other', id=vm_id), 10001)
    stopped = await controller.dispatch(request('parent-stop', 'stopVirtualMachine', id=vm_id), 10001)
    assert stopped['virtualmachine']['state'] == 'Stopped'
    assert all(d['state'] == 'Free' for d in controller.cloud.devices.values())


async def test_allocated_device_cannot_race_pool_reconfiguration(controller, monkeypatch):
    result = await controller.dispatch(request('initial'), 10001)
    await controller.dispatch(request('stop', 'stopVirtualMachine', id=result['virtualmachine']['id']), 10001)
    original = controller.cloud.raw
    async def race(command, params=None):
        response = await original(command, params)
        if command == 'unmanageGpuDevice':
            controller.cloud.devices[params['ids']].update(state='Allocated', virtualmachineid='racing-job')
        return response
    monkeypatch.setattr(controller.cloud, 'raw', race)
    before = list(controller.host.calls)
    with pytest.raises(PermissionError, match='allocated'):
        await controller.dispatch(request('reconfigure', serviceofferingid='o24'), 10001)
    assert controller.host.calls == before
    assert controller.journal.rows("SELECT changed FROM operations WHERE phase='preparing'")[0]['changed'] == 1


async def test_context_cannot_change_arguments_and_unknown_actions_never_reach_host(controller):
    saved = request('stable')
    await controller.dispatch(saved, 10001)
    with pytest.raises(PermissionError, match='different arguments'):
        await controller.dispatch({**saved, 'params': {**saved['params'], 'zoneid': 'another-zone'}}, 10001)
    with pytest.raises(PermissionError):
        await controller.dispatch({'action': 'shell', 'command': 'arbitrary-host-command'}, 10001)
    assert len(controller.host.calls) == 1


async def test_controller_result_is_bound_to_the_original_human_and_agent(controller):
    saved = request('receipt')
    result = await controller.dispatch(saved, 10001)
    response = await controller.dispatch({'action': 'result', 'session': 'human-session',
        'operation_id': operation_id(saved['context']), 'run_id': saved['context']['run_id']}, 10001)
    assert response['result'] == result and response['phase'] == 'completed'
    with pytest.raises(PermissionError):
        await controller.dispatch({'action': 'result', 'session': 'human-session',
            'operation_id': operation_id(saved['context']), 'run_id': 'run-child'}, 10001)


async def test_accepted_gpu_work_continues_without_a_human_session(controller):
    controller.service.store.execute('DELETE FROM sessions')
    payload = {**request('background'), 'session': None}
    result = await controller.dispatch(payload, 10001)
    assert result['virtualmachine']['state'] == 'Running'
    response = await controller.dispatch({'action': 'result', 'session': None,
        'operation_id': operation_id(payload['context']), 'run_id': payload['context']['run_id']}, 10001)
    assert response['phase'] == 'completed'
    with pytest.raises(PermissionError, match='human platform'):
        await controller.dispatch({'action': 'set_policy', 'session': None, 'domain_id': MAIN,
                                   'policy': policy(100)}, 10001)


@pytest.mark.parametrize('revocation', ['disabled-agent', 'stopped-run', 'wrong-agent', 'untrusted-peer'])
async def test_background_gpu_work_keeps_agent_run_and_socket_authority(controller, revocation):
    controller.service.store.execute('DELETE FROM sessions')
    payload = {**request('revoked-background'), 'session': None}
    peer = 10001
    if revocation == 'disabled-agent':
        controller.service.store.execute('UPDATE agents SET enabled=0 WHERE id=?', (APP_ROOT_AGENT,))
    elif revocation == 'stopped-run':
        controller.service.store.execute("UPDATE chat_runs SET status='interrupted'")
    elif revocation == 'wrong-agent':
        payload['agent_id'] = 'child'
    else:
        peer = 12345
    with pytest.raises(PermissionError):
        await controller.dispatch(payload, peer)
    assert not controller.host.calls and not controller.cloud.vms


async def test_background_agent_explicitly_recovers_saved_preparation_without_status_replay(controller):
    payload = {**request('background-preparation'), 'session': None}
    controller.host.fail_once = True
    with pytest.raises(RuntimeError):
        await controller.dispatch(payload, 10001)
    controller.service.store.execute('DELETE FROM sessions')
    inspection = {'session': None, 'operation_id': operation_id(payload['context']), 'run_id': payload['context']['run_id']}
    response = await controller.dispatch({'action': 'result', **inspection}, 10001)
    assert response['phase'] == 'preparing' and not controller.cloud.vms
    response = await controller.dispatch({'action': 'recover', 'active_run_id': payload['context']['run_id'], **inspection}, 10001)
    assert response['phase'] == 'completed'
    assert len(controller.host.items) == 1 and len(controller.cloud.vms) == 1


@pytest.mark.parametrize('active_scope', ['same-conversation', 'stopped', 'different-conversation'])
async def test_gpu_preparation_recovery_keeps_original_identity_and_requires_current_instruction(controller, active_scope):
    payload = {**request('prior-instruction'), 'session': None}
    controller.host.fail_once = True
    with pytest.raises(RuntimeError):
        await controller.dispatch(payload, 10001)
    store = controller.service.store
    original_run = payload['context']['run_id']
    store.execute("UPDATE chat_runs SET status='interrupted' WHERE id=?", (original_run,))
    conversation = 'conversation-' + APP_ROOT_AGENT
    if active_scope == 'different-conversation':
        conversation = 'different-conversation'
        store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                      (conversation, APP_ROOT_AGENT, 'human', 'Other task', 1, store.seal([])))
    store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                  ('new-run', conversation, 'interrupted' if active_scope == 'stopped' else 'running',
                   APP_ROOT_AGENT, 2, 2, store.seal([])))
    recovery = {'action': 'recover', 'session': None, 'operation_id': operation_id(payload['context']),
                'run_id': original_run, 'active_run_id': 'new-run'}
    if active_scope == 'same-conversation':
        result = await controller.dispatch(recovery, 10001)
        assert result['phase'] == 'completed' and len(controller.cloud.vms) == 1
        assert store.one('SELECT status FROM chat_runs WHERE id=?', (original_run,))['status'] == 'interrupted'
    else:
        with pytest.raises(PermissionError, match='active instruction'):
            await controller.dispatch(recovery, 10001)
        assert not controller.cloud.vms


async def test_profiles_are_listed_only_to_an_active_agent_run(controller):
    listed = await controller.dispatch({'action': 'profiles', 'run_id': 'run-child'}, 10001)
    assert listed and set(listed[0]) == {'id', 'name'}
    controller.service.store.execute("UPDATE chat_runs SET status='completed' WHERE id='run-child'")
    with pytest.raises(PermissionError, match='active agent run'):
        await controller.dispatch({'action': 'profiles', 'run_id': 'run-child'}, 10001)


async def parent_pools(controller, count=2):
    ids = [f'00000000-0000-0000-0000-00000000020{i}' for i in range(count)]
    for item in ids:
        await controller.host.create(item, P8)
        controller.journal.write('INSERT INTO pools VALUES(?,?,?)', (item, MAIN, P8))
    await controller.cloud.raw('discoverGpuDevices')
    return ids


def pool_request(action, uuid):
    return {'action': action, 'session': 'human-session', 'uuid': uuid, **({'domain_id': CHILD} if action == 'claim' else {})}


async def test_parent_owned_pools_block_child_24q_until_owner_releases_and_claims(controller):
    ids = await parent_pools(controller)
    deploy = request('child-24q', agent='child', serviceofferingid='o24')
    with pytest.raises(PermissionError) as refused:
        await controller.dispatch(deploy, 10001)
    assert all(item in str(refused.value) for item in ids) and 'request_gpu_devices' in str(refused.value)
    assert not any(call[0] == 'remove' for call in controller.host.calls)
    for item in ids:
        assert await controller.dispatch(pool_request('release', item), 10001) == {'released': item}
        assert item not in controller.journal.owners()
        await controller.dispatch(pool_request('claim', item), 10001)
    result = await controller.dispatch(request('child-24q-again', agent='child', serviceofferingid='o24'), 10001)
    assert result['virtualmachine']['serviceofferingid'] == 'o24'
    assert [d['profile'] for d in controller.host.items.values()] == [P24]


async def test_release_is_refused_for_unowned_attached_or_not_free_devices(controller):
    first, second = await parent_pools(controller)
    with pytest.raises(PermissionError, match='no pool owner'):
        await controller.dispatch(pool_request('release', '00000000-0000-0000-0000-000000000999'), 10001)
    controller.host.attached.add(first)
    controller.cloud.devices[second].update(state='Allocated', virtualmachineid='vm-x')
    for item in (first, second):
        with pytest.raises(PermissionError, match='free, unattached'):
            await controller.dispatch(pool_request('release', item), 10001)
    assert set(controller.journal.owners()) == {first, second}
    controller.service.store.execute('DELETE FROM sessions')
    with pytest.raises(PermissionError, match='human platform-administrator'):
        await controller.dispatch(pool_request('release', first), 10001)


async def test_abandoned_failed_gpu_deployment_reconciles_before_corrected_dispatch(controller, gpu_socket, monkeypatch):
    from types import MethodType
    from dirigentenstab.gpu import helper_call
    from dirigentenstab.service import Service

    original = controller.service.execute
    saved = request('failed-async-deployment', name='failed-gpu')
    identifier = operation_id(saved['context'])

    async def failed(aid, command, params, **options):
        controller.service.store.execute('INSERT INTO vm_deployments VALUES(?,?,?,?,?,?,?)',
            (identifier, aid, params['name'], controller.service.store.seal(
                {'request': params, 'result': {'jobid': 'finished-job'}}), None, 'failed', 1))
        raise CloudError('No destination found', operation_id=identifier)

    monkeypatch.setattr(controller.service, 'execute', failed)
    with pytest.raises(OperationError):
        await helper_call(gpu_socket, saved['action'], **{k: v for k, v in saved.items() if k != 'action'})
    assert controller.journal.rows('SELECT phase FROM operations') == [{'phase': 'reconciliation'}]
    for name in ('recover_operation', '_close_deployment', '_owned_matches'):
        monkeypatch.setattr(controller.service, name, MethodType(getattr(Service, name), controller.service), raising=False)
    raw = controller.cloud.raw

    async def finished_job(command, params=None):
        if command == 'queryAsyncJobResult':
            assert params == {'jobid': 'finished-job'}
            return {'jobstatus': 2}
        return await raw(command, params)

    monkeypatch.setattr(controller.cloud, 'raw', finished_job)
    assert (await controller.service.recover_operation(APP_ROOT_AGENT, identifier, abandon=True))['phase'] == 'rejected'
    before = list(controller.host.calls)
    monkeypatch.setattr(controller.service, 'execute', original)
    corrected = request('corrected-after-abandon')
    result = await helper_call(gpu_socket, corrected['action'], **{k: v for k, v in corrected.items() if k != 'action'})
    assert result['virtualmachine']['state'] == 'Running'
    assert controller.journal.rows('SELECT phase FROM operations WHERE id=?', (identifier,)) == [{'phase': 'failed'}]
    assert len(controller.cloud.vms) == 1 and controller.host.calls == before


@pytest.mark.parametrize('blocker', ['pending-job', 'live-vm', 'inspection-error', 'wrong-agent', 'unresolved', 'missing', 'preparing'])
async def test_gpu_guard_keeps_unproven_receipts_and_rejects_new_call_without_a_receipt(controller, gpu_socket,
                                                                                     monkeypatch, blocker):
    from dirigentenstab.gpu import helper_call

    saved = request('existing-blocker', name='old-gpu')
    identifier = operation_id(saved['context'])
    controller.journal.write('INSERT INTO operations(id,fingerprint,request,phase,updated) VALUES(?,?,?,?,?)',
        (identifier, 'saved', json.dumps(saved), 'preparing' if blocker == 'preparing' else 'reconciliation', 1))
    if blocker not in {'missing', 'preparing'}:
        controller.service.store.execute('INSERT INTO vm_deployments VALUES(?,?,?,?,?,?,?)',
            (identifier, 'other' if blocker == 'wrong-agent' else APP_ROOT_AGENT, 'old-gpu',
             controller.service.store.seal(saved['params']), None,
             'failed' if blocker == 'unresolved' else 'rejected', 1))
    if blocker == 'pending-job':
        controller.cloud.pending = True
    if blocker == 'live-vm':
        controller.cloud.vms['live'] = {'id': 'live', 'name': 'old-gpu', 'state': 'Running'}
    if blocker == 'inspection-error':
        raw = controller.cloud.raw
        async def unavailable(command, params=None):
            if command == 'listVirtualMachines':
                raise RuntimeError('Inspection unavailable')
            return await raw(command, params)
        monkeypatch.setattr(controller.cloud, 'raw', unavailable)
    payload = request('blocked-new-call')
    with pytest.raises(PermissionError, match=identifier):
        await helper_call(gpu_socket, payload['action'], **{k: v for k, v in payload.items() if k != 'action'})
    assert controller.journal.rows('SELECT id,phase FROM operations') == [
        {'id': identifier, 'phase': 'preparing' if blocker == 'preparing' else 'reconciliation'}]
    assert not controller.host.calls


@pytest.mark.parametrize('command,extra,initial_state,final_state,job_status,expected_phase', [
    ('scaleVirtualMachine', {'serviceofferingid': 'o24'}, 'Stopped', 'Stopped', None, 'completed'),
    ('destroyVirtualMachine', {}, 'Running', 'Destroyed', None, 'completed'),
    ('destroyVirtualMachine', {}, 'Running', None, None, 'completed'),
    ('rebootVirtualMachine', {}, 'Running', 'Running', 1, 'completed'),
    ('rebootVirtualMachine', {}, 'Running', 'Running', 2, 'failed'),
    ('recoverVirtualMachine', {}, 'Destroyed', 'Stopped', None, 'completed'),
    ('restoreVirtualMachine', {}, 'Running', 'Running', 1, 'completed'),
    ('restoreVirtualMachine', {}, 'Running', 'Running', 2, 'failed'),
])
async def test_reconcile_handles_all_gpu_commands_and_async_jobs(
        controller, monkeypatch, command, extra, initial_state, final_state, job_status, expected_phase):
    vm_id = 'vm-reconcile'
    controller.cloud.vms[vm_id] = {'id': vm_id, 'state': initial_state, 'domainid': MAIN,
                                   'account': MAIN + '-owner', 'serviceofferingid': 'o8'}
    req = request('rec-' + command, command, id=vm_id, **extra)
    identifier = operation_id(req['context'])
    saved_result = json.dumps({'jobid': 'job-123'}) if job_status is not None else None
    controller.journal.write(
        'INSERT INTO operations(id,fingerprint,request,phase,result,updated) VALUES(?,?,?,?,?,?)',
        (identifier, 'fp', json.dumps(req), 'reconciliation', saved_result, 1))
    if final_state is None:
        controller.cloud.vms.pop(vm_id, None)
    else:
        controller.cloud.vms[vm_id]['state'] = final_state
        if 'serviceofferingid' in extra and expected_phase == 'completed':
            controller.cloud.vms[vm_id]['serviceofferingid'] = extra['serviceofferingid']
    raw = controller.cloud.raw

    async def patched_raw(cmd, params=None):
        if cmd == 'queryAsyncJobResult':
            assert params == {'jobid': 'job-123'}
            return {'jobstatus': job_status, 'jobresult': {'errortext': 'Async failed'} if job_status == 2 else {}}
        return await raw(cmd, params)
    monkeypatch.setattr(controller.cloud, 'raw', patched_raw)
    result = await controller.dispatch({'action': 'reconcile', 'session': 'human-session', 'operation_id': identifier}, 10001)
    assert controller.journal.rows('SELECT phase FROM operations WHERE id=?', (identifier,))[0]['phase'] == expected_phase
    if expected_phase == 'failed':
        assert result['rejected'] is True
    else:
        assert result['recovered'] is True


async def test_reconcile_rejects_pending_job_and_unproven_vm_state(controller, monkeypatch):
    controller.cloud.vms['vm-1'] = {'id': 'vm-1', 'state': 'Running', 'domainid': MAIN,
                                    'account': MAIN + '-owner', 'serviceofferingid': 'o8'}
    req = request('rec-pending', 'rebootVirtualMachine', id='vm-1')
    identifier = operation_id(req['context'])
    controller.journal.write(
        'INSERT INTO operations(id,fingerprint,request,phase,result,updated) VALUES(?,?,?,?,?,?)',
        (identifier, 'fp', json.dumps(req), 'reconciliation', json.dumps({'jobid': 'job-0'}), 1))
    raw = controller.cloud.raw

    async def pending_job(cmd, params=None):
        if cmd == 'queryAsyncJobResult':
            return {'jobstatus': 0}
        return await raw(cmd, params)
    monkeypatch.setattr(controller.cloud, 'raw', pending_job)
    with pytest.raises(RuntimeError, match='still pending'):
        await controller.dispatch({'action': 'reconcile', 'session': 'human-session', 'operation_id': identifier}, 10001)


async def test_platform_admin_resume_succeeds_even_after_originating_run_ended(controller):
    controller.host.fail_once = True
    saved = request('admin-resume-ended')
    with pytest.raises(RuntimeError):
        await controller.dispatch(saved, 10001)
    identifier = operation_id(saved['context'])
    controller.service.store.execute("UPDATE chat_runs SET status='interrupted' WHERE id=?", (saved['context']['run_id'],))
    with pytest.raises(PermissionError, match='durable server-side'):
        await controller.dispatch(saved, 10001)
    resumed = await controller.dispatch({'action': 'resume', 'session': 'human-session', 'operation_id': identifier}, 10001)
    assert resumed['virtualmachine']['state'] == 'Running'
    assert controller.journal.rows('SELECT phase FROM operations WHERE id=?', (identifier,)) == [{'phase': 'completed'}]


async def test_missing_subgroup_policy_raises_permission_error_not_keyerror(controller):
    child_vm = await controller.dispatch(request('child-vm', agent='child'), 10001)
    controller.journal.write('DELETE FROM policies WHERE domain_id=?', (CHILD,))
    with pytest.raises(PermissionError, match='subgroup’s effective policy'):
        await controller.dispatch(request('parent-stop-missing', 'stopVirtualMachine', id=child_vm['virtualmachine']['id']), 10001)


async def test_native_host_command_cleanup_and_attachments_parsing(monkeypatch):
    from dirigentenstab.gpu_control import NativeHost

    host = NativeHost('0000:01:00.0')
    killed = []

    class StuckProc:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(10)

        def kill(self):
            killed.append(True)
            raise ProcessLookupError

    async def fake_exec(*args, **kwargs):
        return StuckProc()

    async def fast_wait_for(coro, seconds):
        assert seconds == 5
        coro.close()
        raise TimeoutError

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', fake_exec)
    monkeypatch.setattr(asyncio, 'wait_for', fast_wait_for)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0):
            await host.command('virsh', 'list')
    assert killed == [True]

    commands = []

    async def fake_command(*args):
        commands.append(args)
        if 'list' in args:
            return 'vm with spaces\n-dash-vm\n\n'
        return "<domain><devices><hostdev type='mdev'><source><address uuid='u-1'/></source></hostdev></devices></domain>"

    monkeypatch.setattr(host, 'command', fake_command)
    attached = await host.attachments()
    assert attached == {'u-1'}
    assert ('virsh', '-c', 'qemu:///system', 'dumpxml', '--', 'vm with spaces') in commands
    assert ('virsh', '-c', 'qemu:///system', 'dumpxml', '--', '-dash-vm') in commands


async def test_helper_call_maps_malformed_json_and_disconnect_to_runtime_error(monkeypatch):
    from dirigentenstab import gpu

    class BadReader:
        async def readline(self):
            return b'{not-json\n'

    class DummyWriter:
        def get_extra_info(self, name):
            class Sock:
                def getsockopt(self, *args):
                    return b'\x00' * 12
            return Sock()

        def write(self, data):
            pass

        async def drain(self):
            pass

        def close(self):
            pass

        async def wait_closed(self):
            pass

    monkeypatch.setattr(asyncio, 'open_unix_connection', lambda *a, **kw: asyncio.sleep(0, result=(BadReader(), DummyWriter())))
    with pytest.raises(RuntimeError, match='GPU controller unavailable'):
        await gpu.helper_call(SimpleNamespace(gpu_helper_socket='/tmp/s'), 'status', session='s')


@pytest.mark.parametrize('command,extra', [
    ('rebootVirtualMachine', {}),
    ('restoreVirtualMachine', {}),
    ('scaleVirtualMachine', {'details[0].cpunumber': '8', 'details[0].memory': '16384'}),
    ('scaleVirtualMachine', {}),
])
async def test_reconcile_refuses_unproven_unchanged_vm_without_job_success(controller, command, extra):
    vm_id = 'vm-unproven'
    controller.cloud.vms[vm_id] = {'id': vm_id, 'state': 'Running', 'domainid': MAIN,
                                   'account': MAIN + '-owner', 'serviceofferingid': 'o8', 'cpunumber': 4, 'memory': 8192}
    req = request('unproven-' + command, command, id=vm_id, **extra)
    identifier = operation_id(req['context'])
    controller.journal.write('INSERT INTO operations(id,fingerprint,request,phase,result,updated) VALUES(?,?,?,?,?,?)',
                             (identifier, 'fp', json.dumps(req), 'reconciliation', None, 1))
    with pytest.raises(RuntimeError, match='not proven'):
        await controller.dispatch({'action': 'reconcile', 'session': 'human-session', 'operation_id': identifier}, 10001)
    assert controller.journal.rows('SELECT phase FROM operations WHERE id=?', (identifier,))[0]['phase'] == 'reconciliation'


async def test_reconcile_custom_scaling_verifies_requested_resources_and_execute_persists_jobid_before_poll(controller, monkeypatch):
    from dirigentenstab.cloud import wait_for_job

    vm_id = 'vm-custom'
    controller.cloud.vms[vm_id] = {'id': vm_id, 'state': 'Stopped', 'domainid': MAIN,
                                   'account': MAIN + '-owner', 'serviceofferingid': 'o8', 'cpunumber': 8, 'memory': 16384}
    controller.service.store.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key) VALUES(?,?,?,?)',
                                     (vm_id, APP_ROOT_AGENT, 'dirigent', controller.service.store.seal('k')))
    req = request('custom-scale-ok', 'scaleVirtualMachine', id=vm_id,
                  **{'details[0].cpunumber': '8', 'details[0].memory': '16384'})
    identifier = operation_id(req['context'])
    controller.journal.write('INSERT INTO operations(id,fingerprint,request,phase,result,updated) VALUES(?,?,?,?,?,?)',
                             (identifier, 'fp', json.dumps(req), 'reconciliation', None, 1))
    res = await controller.dispatch({'action': 'reconcile', 'session': 'human-session', 'operation_id': identifier}, 10001)
    assert res['recovered'] is True

    # Simulate cancellation mid-poll in wait_for_job: jobid must persist before polling finishes.
    poll_started = asyncio.Event()
    async def cancelled_execute(aid, command, params, *, managed=False):
        async def call(cmd, p=None):
            poll_started.set()
            await asyncio.sleep(10)
        return await wait_for_job(call, {'jobid': 'persisted-job-1'}, lambda d: d)

    monkeypatch.setattr(controller.service, 'execute', cancelled_execute)
    stop_req = request('cancel-mid-poll', 'stopVirtualMachine', id=vm_id)
    task = asyncio.create_task(controller.dispatch(stop_req, 10001))
    await asyncio.wait_for(poll_started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    op = controller.journal.rows('SELECT phase,result FROM operations WHERE id=?',
                               (operation_id(stop_req['context']),))[0]
    assert op['phase'] == 'reconciliation' and json.loads(op['result']) == {'jobid': 'persisted-job-1'}


@pytest.mark.parametrize('state', ['Error', 'Recovering', '', None])
async def test_reconcile_rejects_unproven_recover_vm_states_without_job_success(controller, state):
    vm_id = f'vm-rec-{state}'
    vm = {'id': vm_id, 'domainid': MAIN, 'account': MAIN + '-owner'}
    if state is not None:
        vm['state'] = state
    controller.cloud.vms[vm_id] = vm
    req = request(f'unproven-recover-{state}', 'recoverVirtualMachine', id=vm_id)
    identifier = operation_id(req['context'])
    controller.journal.write('INSERT INTO operations(id,fingerprint,request,phase,result,updated) VALUES(?,?,?,?,?,?)',
                             (identifier, 'fp', json.dumps(req), 'reconciliation', None, 1))
    with pytest.raises(RuntimeError, match='not proven'):
        await controller.dispatch({'action': 'reconcile', 'session': 'human-session', 'operation_id': identifier}, 10001)
    assert controller.journal.rows('SELECT phase FROM operations WHERE id=?', (identifier,))[0]['phase'] == 'reconciliation'


@pytest.mark.parametrize(('state', 'job_complete'), [('Stopped', False), ('Running', False), ('Recovering', True)])
async def test_reconcile_accepts_proven_recover_vm_states_or_job_complete(controller, monkeypatch, state, job_complete):
    vm_id = f'vm-ok-{state}-{job_complete}'
    controller.cloud.vms[vm_id] = {'id': vm_id, 'domainid': MAIN, 'account': MAIN + '-owner', 'state': state}
    req = request(f'proven-recover-{state}-{job_complete}', 'recoverVirtualMachine', id=vm_id)
    identifier = operation_id(req['context'])
    saved = {'jobid': 'recover-job-1'} if job_complete else None
    if job_complete:
        original_raw = controller.cloud.raw

        async def raw_with_job(command, params=None):
            if command == 'queryAsyncJobResult' and (params or {}).get('jobid') == 'recover-job-1':
                return {'jobstatus': 1, 'jobresult': {'virtualmachine': controller.cloud.vms[vm_id]}}
            return await original_raw(command, params)

        monkeypatch.setattr(controller.cloud, 'raw', raw_with_job)
    controller.journal.write('INSERT INTO operations(id,fingerprint,request,phase,result,updated) VALUES(?,?,?,?,?,?)',
                             (identifier, 'fp', json.dumps(req), 'reconciliation', json.dumps(saved) if saved else None, 1))
    resumed = await controller.dispatch({'action': 'reconcile', 'session': 'human-session', 'operation_id': identifier}, 10001)
    assert resumed['recovered'] is True
    assert controller.journal.rows('SELECT phase FROM operations WHERE id=?', (identifier,))[0]['phase'] == 'completed'


def switch_to_24q():
    return request('big', serviceofferingid='o24')


async def three_free_8q(controller):
    await controller.dispatch(request('first'), 10001)
    vm_id = next(iter(controller.cloud.vms))
    controller.cloud.detach[MAIN] = True
    await controller.dispatch(request('stop', 'stopVirtualMachine', id=vm_id), 10001)


@pytest.mark.parametrize('appears_late', [False, True])
async def test_pending_job_leaves_gpu_pool_unchanged_and_does_not_block_later_work(controller, monkeypatch, appears_late):
    from dirigentenstab import gpu_control
    monkeypatch.setattr(gpu_control, 'JOB_WAIT', 0)
    await three_free_8q(controller)
    native, host = controller.cloud, controller.host
    original = native.raw

    async def raw(command, params=None):
        if command == 'manageGpuDevice':
            native.calls.append((command, dict(params)))
            native.devices[params['ids']]['managedstate'] = 'Managed'
            return {'success': True}
        result = await original(command, params)
        if command == 'unmanageGpuDevice' and appears_late:
            native.pending = True  # An unrelated job appears between the check and the change.
        return result

    monkeypatch.setattr(native, 'raw', raw)
    native.pending = not appears_late
    before, calls = host.devices(), list(host.calls)
    with pytest.raises(PermissionError, match='pending jobs'):
        await controller.dispatch(switch_to_24q(), 10001)
    assert host.devices() == before and host.calls == calls
    assert all(device['managedstate'] == 'Managed' for device in native.devices.values())
    assert any(command == 'unmanageGpuDevice' for command, _ in native.calls) == appears_late
    assert not controller.journal.rows("SELECT id FROM operations WHERE phase IN ('preparing','dispatching','reconciliation')")
    monkeypatch.setattr(native, 'raw', original)
    native.pending = False
    await controller.dispatch(request('later', serviceofferingid='o24'), 10001)


async def test_periodic_cleanup_closes_only_proven_operations(controller, monkeypatch):
    await controller.dispatch(request('first'), 10001)
    vm_id = next(iter(controller.cloud.vms))
    for identifier, command in (('proven', 'startVirtualMachine'), ('unproven', 'stopVirtualMachine'),
                                ('saved-plan', 'deployVirtualMachine')):
        saved = request(identifier, command, **({} if identifier == 'saved-plan' else {'id': vm_id}))
        controller.journal.write('INSERT INTO operations(id,fingerprint,request,phase,result,updated) VALUES(?,?,?,?,NULL,1)',
                                 (identifier, identifier, json.dumps(saved),
                                  'preparing' if identifier == 'saved-plan' else 'reconciliation'))
    native_calls = len(controller.cloud.calls)
    await controller.reconcile_pending()
    phases = {op['id']: op['phase'] for op in controller.journal.rows('SELECT id,phase FROM operations')}
    assert phases['proven'] == 'completed'
    assert phases['unproven'] == 'reconciliation' and phases['saved-plan'] == 'preparing'
    assert all(command.startswith(('list', 'query')) for command, _ in controller.cloud.calls[native_calls:])


async def test_failed_status_checks_are_repeated_but_the_job_is_never_resubmitted(monkeypatch):
    from dirigentenstab import cloud
    from dirigentenstab.cloud import wait_for_job
    pauses, calls, replies = [], [], [CloudError('unreachable'), TimeoutError(), OSError(), {'jobstatus': 0},
                                      CloudError('unreachable'), {'jobstatus': 1, 'jobresult': {'ok': True}}]

    async def sleep(seconds):
        pauses.append(seconds)

    async def call(command, params):
        calls.append(command)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(cloud.asyncio, 'sleep', sleep)
    assert await wait_for_job(call, {'jobid': 'job'}, str) == {'ok': True}
    assert set(calls) == {'queryAsyncJobResult'} and pauses == [2, 4, 8, 2, 2]

    replies[:] = [CloudError('denied', rejected=True)]
    pauses.clear()
    with pytest.raises(CloudError, match='status unavailable') as failure:
        await wait_for_job(call, {'jobid': 'job'}, str)
    assert failure.value.job_id == 'job' and not pauses

    clock = [0.0]

    async def passing(seconds):
        pauses.append(seconds)
        clock[0] += seconds

    async def down(command, params):
        raise CloudError('unreachable')

    monkeypatch.setattr(cloud.asyncio, 'sleep', passing)
    monkeypatch.setattr(cloud.time, 'monotonic', lambda: clock[0])
    with pytest.raises(CloudError, match='status unavailable'):
        await wait_for_job(down, {'jobid': 'job'}, str)
    assert max(pauses) == 30 and 500 < clock[0] < 600


def operations(controller):
    return {op['phase'] for op in controller.journal.rows('SELECT phase FROM operations')}


@pytest.mark.parametrize('error', [CloudError('unreachable'), RuntimeError('boom'), asyncio.CancelledError()])
async def test_preparation_that_changed_nothing_never_blocks_later_gpu_work(controller, monkeypatch, error):
    original = controller.cloud.raw

    async def raw(command, params=None):
        if command == 'discoverGpuDevices':
            raise error
        return await original(command, params)

    monkeypatch.setattr(controller.cloud, 'raw', raw)
    with pytest.raises(type(error)):
        await controller.dispatch(request('broken'), 10001)
    assert operations(controller) == {'failed'}
    monkeypatch.setattr(controller.cloud, 'raw', original)
    await controller.dispatch(request('later'), 10001)


async def test_preparation_that_changed_something_still_blocks(controller):
    controller.host.fail_once = True
    with pytest.raises(RuntimeError, match='Interrupted'):
        await controller.dispatch(request('broken'), 10001)
    with pytest.raises(PermissionError, match='requires reconciliation'):
        await controller.dispatch(request('later'), 10001)


@pytest.mark.parametrize('changed', [0, 1])
async def test_helper_start_closes_only_unchanged_preparations(controller, changed):
    controller.journal.write('INSERT INTO operations(id,fingerprint,request,phase,result,updated,changed) '
                             "VALUES('stopped','x',?,'preparing',NULL,1,?)", (json.dumps(request('stopped')), changed))
    controller.journal = Journal(controller.journal.path)
    if changed:
        with pytest.raises(PermissionError, match='requires reconciliation'):
            await controller.dispatch(request('later'), 10001)
    else:
        await controller.dispatch(request('later'), 10001)
    assert ('preparing' in operations(controller)) == bool(changed)


async def interrupted_start(controller, state='Running'):
    """The production case: a start interrupted after its preparation changed something, five weeks ago."""
    await controller.dispatch(request('first'), 10001)
    vm_id = next(iter(controller.cloud.vms))
    controller.cloud.vms[vm_id]['state'] = state
    saved = request('five-weeks', 'startVirtualMachine', id=vm_id)
    identifier = operation_id(saved['context'])
    controller.journal.write('INSERT INTO operations(id,fingerprint,request,phase,result,updated,changed) '
                             "VALUES(?,'x',?,'preparing',NULL,?,1)", (identifier, json.dumps(saved), time.time() - 35 * 86400))
    controller.service.store.execute("UPDATE chat_runs SET status='completed'")
    controller.journal = Journal(controller.journal.path)  # the helper restarts and must keep the entry
    return identifier, vm_id


def phase_of(controller, identifier):
    return controller.journal.rows('SELECT phase FROM operations WHERE id=?', (identifier,))[0]['phase']


async def test_interrupted_start_is_closed_once_its_vm_runs_with_its_slice(controller):
    identifier, _ = await interrupted_start(controller)
    calls, host_calls = len(controller.cloud.calls), list(controller.host.calls)
    await controller.reconcile_pending()
    assert phase_of(controller, identifier) == 'completed'
    assert controller.service.store.one("SELECT 1 FROM audit WHERE operation='gpu-reconcile' AND target=?", (identifier,))
    assert all(command.startswith('list') for command, _ in controller.cloud.calls[calls:])
    assert controller.host.calls == host_calls
    controller.service.store.execute("UPDATE chat_runs SET status='running'")
    await controller.dispatch(request('later'), 10001)  # no longer blocked


@pytest.mark.parametrize('case', ['stopped', 'gone', 'no slice', 'other profile', 'unreachable'])
async def test_unproven_interrupted_start_is_neither_closed_nor_repeated(controller, monkeypatch, case):
    identifier, vm_id = await interrupted_start(controller, 'Stopped' if case == 'stopped' else 'Running')
    device = next(d for d in controller.cloud.devices.values() if d.get('virtualmachineid') == vm_id)
    if case == 'gone':
        del controller.cloud.vms[vm_id]
    elif case == 'no slice':
        device.pop('virtualmachineid')
    elif case == 'other profile':
        device['vgpuprofilename'] = 'GRID P40-2Q'
    elif case == 'unreachable':
        async def down(command, params=None):
            raise CloudError('unreachable')
        monkeypatch.setattr(controller.cloud, 'raw', down)

    async def never(*args, **kwargs):
        raise AssertionError('An unproven action must not be repeated')
    monkeypatch.setattr(controller.service, 'execute', never)
    host_calls = list(controller.host.calls)
    await controller.reconcile_pending()
    assert phase_of(controller, identifier) == 'preparing' and controller.host.calls == host_calls
    if case != 'unreachable':  # the manual check asks for the same proof
        with pytest.raises(RuntimeError, match='not proven'):
            await controller.dispatch({'action': 'reconcile', 'session': 'human-session', 'operation_id': identifier}, 10001)


async def test_automatic_check_waits_for_a_running_operation(controller, monkeypatch):
    identifier, vm_id = await interrupted_start(controller)
    checked = []
    reconcile = controller.reconcile

    async def watched(op):
        checked.append(op['id'])
        return await reconcile(op)
    monkeypatch.setattr(controller, 'reconcile', watched)
    async with controller.lock:  # as execute() holds it while it prepares and dispatches
        task = asyncio.create_task(controller.reconcile_pending())
        await asyncio.sleep(.05)
        assert not checked and phase_of(controller, identifier) == 'preparing'
        controller.journal.phase(identifier, 'failed', {'rejected': True})  # the running operation ends by itself
    await task
    assert not checked and phase_of(controller, identifier) == 'failed'


async def test_status_describes_unfinished_operations_and_limits_domain_administrators(controller):
    identifier, vm_id = await interrupted_start(controller)
    for number in range(40):
        controller.journal.write("INSERT INTO operations(id,fingerprint,request,phase,result,updated) VALUES(?,'x',?,'completed',NULL,?)",
                                 (str(number), json.dumps(request(str(number))), time.time()))
    device = next(iter(controller.cloud.devices.values()))
    device['gpucardname'] = 'Tesla P40'
    status = await controller.dispatch({'action': 'status', 'session': 'human-session'}, 10001)
    first = status['operations'][0]
    assert len(status['operations']) == 30 and set(status['operations'][1]) == {'id', 'phase', 'updated'}
    assert (first['id'], first['command'], first['agent_id'], first['vm_id']) == (
        identifier, 'startVirtualMachine', APP_ROOT_AGENT, vm_id)
    assert status['gpus'][0]['name'] == 'Tesla P40' and status['gpus'][0]['slices'][0]['memory'] == 8192
    store = controller.service.store
    store.execute('UPDATE sessions SET identity=?', (store.seal({'userid': 'human', 'account': 'admin', 'domainid': MAIN, 'type': 2}),))
    controller.service.human_type = 2
    limited = await controller.dispatch({'action': 'status', 'session': 'human-session'}, 10001)
    assert set(status) - set(limited) == {'domains', 'policies'}
    with pytest.raises(PermissionError):
        await controller.dispatch({'action': 'reconcile', 'session': 'human-session', 'operation_id': identifier}, 10001)


def fake_gpu(devices, address, types, physical=None):
    root = devices / address / 'mdev_supported_types'
    for name, (label, memory, maximum, slices) in types.items():
        (root / name / 'devices').mkdir(parents=True)
        (root / name / 'name').write_text(label + '\n')
        (root / name / 'available_instances').write_text('1\n')
        (root / name / 'description').write_text(f'num_heads=4, framebuffer={memory}M, max_instance={maximum}\n')
        for item in slices:
            (root / name / 'devices' / item).mkdir()
    if physical:
        (devices / physical).mkdir(exist_ok=True)
        (devices / address / 'physfn').symlink_to(devices / physical)


def test_host_lists_every_gpu_and_joins_virtual_functions(tmp_path):
    from dirigentenstab.gpu_control import NativeHost
    host = NativeHost('0000:07:00.0')
    host.path = tmp_path / host.parent
    assert host.gpus() == []
    # The same type id means another profile on another GPU model.
    fake_gpu(tmp_path, '0000:41:00.0', {'nvidia-51': ('GRID V100-16Q', 16384, 2, [])})
    fake_gpu(tmp_path, '0000:07:00.0', {'nvidia-51': ('GRID P40-8Q', 8192, 3, ['a', 'b']), 'nvidia-53': ('GRID P40-24Q', 24576, 1, [])})
    fake_gpu(tmp_path, '0000:81:00.4', {'nvidia-700': ('GRID A40-12Q', 12288, 4, ['c'])}, '0000:81:00.0')
    fake_gpu(tmp_path, '0000:81:00.5', {'nvidia-700': ('GRID A40-12Q', 12288, 4, ['d'])}, '0000:81:00.0')
    # One odd GPU is left out and hides no other: no profiles, or a description without the memory size.
    (tmp_path / '0000:01:00.0' / 'mdev_supported_types').mkdir(parents=True)
    fake_gpu(tmp_path, '0000:02:00.0', {'nvidia-1': ('GRID odd', 1, 1, [])})
    (tmp_path / '0000:02:00.0/mdev_supported_types/nvidia-1/description').write_text('num_heads=4')
    gpus = host.gpus()
    assert [(g['address'], g['managed'], g['memory'], sorted(s['uuid'] for s in g['slices'])) for g in gpus] == [
        ('0000:07:00.0', True, 24576, ['a', 'b']), ('0000:41:00.0', False, 32768, []), ('0000:81:00.0', False, 49152, ['c', 'd'])]
    assert gpus[0]['slices'][0]['profile'] == 'GRID P40-8Q'


class Hosts(NativeHosts):
    """Two synthetic cards behind the real multi-GPU host; libvirt attachments are per host, not per card."""
    def __init__(self, cards):
        super().__init__(cards)
        self.attached = cards[0].attached = cards[1].attached = set()

    def gpus(self):
        return [gpu for card in self.all for gpu in card.gpus()]

    async def attachments(self):
        return set(self.attached)


def second_card(controller):
    first, second = controller.host, Host('0000:41:00.0')
    controller.host = controller.cloud.host = Hosts([first, second])
    return first, second


def whole_card(controller, address, **values):
    """CloudStack's record of a physical card, as its discovery writes it."""
    device = {'id': 'pci-' + address, 'busaddress': address, 'gpudevicetype': 'PCI', 'vgpuprofilename': 'passthrough',
              'vgpuprofileid': 'profile-whole', 'gpucardname': 'Tesla P40', 'state': 'Free', 'managedstate': 'Managed', **values}
    controller.cloud.devices[device['id']] = device
    return device


async def slices(controller, card, profile, count, domain=MAIN):
    """Unused slices on one card, known to CloudStack and owned by a domain."""
    created = [f'{card.parent[5:7]}-{profile}-{number}' for number in range(count)]
    for item in created:
        card.items[item] = {'uuid': item, 'profile': profile}
        controller.journal.write('INSERT INTO pools VALUES(?,?,?)', (item, domain, profile))
    await controller.cloud.raw('discoverGpuDevices')
    return created


async def test_new_profile_uses_the_free_card_and_leaves_the_other_alone(controller):
    first, second = second_card(controller)
    unused = await slices(controller, first, P8, 2)
    result = await controller.dispatch(request('large', serviceofferingid='o24'), 10001)
    assert result['virtualmachine']['state'] == 'Running'
    assert set(first.items) == set(unused) and first.calls == []
    assert [d['profile'] for d in second.items.values()] == [P24] and [c[0] for c in second.calls] == ['create']
    assert 'unmanageGpuDevice' not in [c for c, _ in controller.cloud.calls]


async def test_switching_one_card_never_touches_slices_or_vms_of_another(controller):
    first, second = second_card(controller)
    vm = await controller.dispatch(request('small'), 10001)
    kept, free = dict(first.items), await slices(controller, second, P2, 3)
    first.calls.clear()
    await controller.dispatch(request('large', serviceofferingid='o24'), 10001)
    assert first.items == kept and first.calls == []
    assert [c[1] for c in second.calls if c[0] == 'remove'] == free
    assert [d['profile'] for d in second.items.values()] == [P24]
    changed = {params['ids'] for name, params in controller.cloud.calls if name in {'unmanageGpuDevice', 'deleteGpuDevice'}}
    assert changed == set(free) and controller.cloud.vms[vm['virtualmachine']['id']]['state'] == 'Running'


@pytest.mark.parametrize('both_foreign', [False, True])
async def test_card_with_foreign_slices_is_skipped_for_one_that_may_change(controller, both_foreign):
    first, second = second_card(controller)
    foreign = await slices(controller, first, P8, 1, OTHER)
    own = await slices(controller, second, P2, 2, OTHER if both_foreign else MAIN)
    if both_foreign:
        with pytest.raises(PermissionError, match='foreign or have unknown ownership'):
            await controller.dispatch(request('large', serviceofferingid='o24'), 10001)
        assert set(second.items) == set(own) and not controller.cloud.vms
        assert controller.journal.rows('SELECT phase FROM operations') == [{'phase': 'failed'}]
    else:
        await controller.dispatch(request('large', serviceofferingid='o24'), 10001)
        assert [d['profile'] for d in second.items.values()] == [P24]
    assert set(first.items) == set(foreign) and first.calls == []


async def test_several_slices_spread_over_cards_and_a_shortage_changes_nothing(controller):
    first, second = second_card(controller)
    await slices(controller, second, P8, 1)
    controller.cloud.offers['o24x2']['gpucount'] = 3
    with pytest.raises(PermissionError, match='do not have enough capacity'):
        await controller.dispatch(request('three', serviceofferingid='o24x2'), 10001)
    assert not first.calls and not second.calls
    controller.cloud.offers['o24x2']['gpucount'] = 2
    await controller.dispatch(request('two', serviceofferingid='o24x2'), 10001)
    assert [[d['profile'] for d in card.items.values()] for card in (first, second)] == [[P24], [P24]]


async def test_interrupted_creation_continues_on_the_card_where_it_began(controller):
    first, second = second_card(controller)
    second.fail_once = True
    controller.host.all.reverse()  # the interrupted attempt prefers the second card, the resumed one the first
    with pytest.raises(RuntimeError, match='Interrupted'):
        await controller.dispatch(request('resume', serviceofferingid='o24'), 10001)
    (item, saved), = second.items.items()
    second.items.clear()  # defined for mdevctl, but not started
    second.defined = lambda identifier: identifier == item
    controller.host.all.reverse()
    await controller.dispatch(request('resume', serviceofferingid='o24'), 10001)
    assert second.items == {item: saved} and first.items == {}


@pytest.mark.parametrize('attached', [False, True])
async def test_card_held_by_a_vm_as_a_whole_is_never_sliced(controller, attached):
    """Also while its VM is stopped: libvirt does not know such a VM, but CloudStack keeps the card for it."""
    host = controller.host
    whole_card(controller, '07:00.0', state='Allocated', virtualmachineid='vm-whole')
    with pytest.raises(PermissionError, match='given to a VM as a whole'):
        await controller.dispatch(request('sliced'), 10001)
    assert host.calls == [] and controller.journal.rows('SELECT phase,changed FROM operations') == [{'phase': 'failed', 'changed': 0}]
    first, second = second_card(controller)
    if attached:
        first.attached.add('0000:07:00.0')
        first.profiles = lambda: (_ for _ in ()).throw(PermissionError('The configured GPU exposes no real mediated profiles'))
    await controller.dispatch(request('elsewhere'), 10001)
    assert not first.items and len(second.items) == 1


def test_several_native_cards_are_read_together(tmp_path, monkeypatch):
    fake_gpu(tmp_path, '0000:07:00.0', {'nvidia-51': ('GRID P40-8Q', 8192, 3, ['a'])})
    fake_gpu(tmp_path, '0000:41:00.0', {'nvidia-51': ('GRID P40-8Q', 8192, 3, ['b'])})
    (tmp_path / '0000:81:00.0').mkdir()  # with a VM as a whole: no profiles
    host = native_host('0000:07:00.0,0000:41:00.0,0000:81:00.0')
    for card in host.all:
        card.path = tmp_path / card.parent
    assert [card.parent for card in host.cards()] == ['0000:07:00.0', '0000:41:00.0']
    assert set(host.devices()) == {'a', 'b'} and list(host.profiles()) == ['nvidia-51']
    assert [g['managed'] for g in host.gpus()] == [True, True]
    (tmp_path / '0000:41:00.0/mdev_supported_types/nvidia-51/name').write_text('GRID V100-16Q')
    with pytest.raises(PermissionError, match='nvidia-51 for different profiles'):
        host.profiles()
    assert type(native_host('0000:07:00.0')) is NativeHost
    for wrong in ('0000:07:00.0,0000:07:00.0', '0000:07:00.0,', '07:00.0'):
        with pytest.raises(ValueError):
            native_host(wrong)


async def test_attached_physical_card_stops_only_the_single_card_controller(monkeypatch):
    async def command(self, *args):
        return 'vm\n' if 'list' in args else (
            "<domain><hostdev type='pci'><source><address domain='0x0000' bus='0x07' slot='0x00' function='0x0'/></source></hostdev>"
            "<hostdev type='mdev'><source><address uuid='u-1'/></source></hostdev></domain>")
    monkeypatch.setattr(NativeHost, 'command', command)
    with pytest.raises(PermissionError, match='physical GPU is attached'):
        await native_host('0000:07:00.0').attachments()
    assert await native_host('0000:07:00.0,0000:41:00.0').attachments() == {'0000:07:00.0', 'u-1'}


def ask(call, **values):
    return {**request(call, **{'serviceofferingid': 'whole', **values}), 'action': 'authorize'}


async def grant_whole(controller, *domains):
    for domain in domains:
        maximum = {ROOT: -1, MAIN: 3, CHILD: 2}[domain]
        await controller.dispatch({'action': 'set_policy', 'session': 'human-session', 'domain_id': domain,
                                   'policy': policy(maximum, profiles=[P8, P24, P2, 'passthrough'])}, 10001)


async def test_whole_gpus_need_the_permission_of_every_ancestor_and_no_preparation(controller):
    with pytest.raises(PermissionError, match='whole GPUs need the profile "passthrough"'):
        await controller.dispatch(ask('main'), 10001)
    with pytest.raises(PermissionError, match='only narrow'):
        await grant_whole(controller, CHILD)
    await grant_whole(controller, ROOT, MAIN)
    with pytest.raises(PermissionError, match='denied by an ancestor'):
        await controller.dispatch(ask('child', agent='child'), 10001)
    await grant_whole(controller, CHILD)
    async with controller.lock:  # a running vGPU operation does not hold up the question
        for agent in (APP_ROOT_AGENT, 'child'):
            assert (await controller.dispatch(ask(agent, agent=agent), 10001))['profile'] == 'passthrough'
    controller.cloud.quotas[MAIN] = 9
    with pytest.raises(PermissionError, match='no longer enforces'):
        await controller.dispatch(ask('child', agent='child'), 10001)
    # The controller itself still dispatches vGPU work only.
    with pytest.raises(PermissionError, match='actual mediated profile'):
        await controller.dispatch(request('execute', serviceofferingid='whole'), 10001)
    assert controller.journal.rows('SELECT * FROM operations') == [] and controller.host.calls == []
    names = await controller.dispatch({'action': 'profiles', 'run_id': 'run-' + APP_ROOT_AGENT}, 10001)
    assert names[-1] == {'id': 'passthrough', 'name': 'Whole GPU (passthrough)'}


async def test_whole_card_with_slices_unknown_to_cloudstack_is_refused(controller):
    await grant_whole(controller, ROOT, MAIN)
    card = whole_card(controller, '07:00.0')
    await controller.dispatch(ask('empty'), 10001)
    controller.host.items['new'] = {'uuid': 'new', 'profile': P8}
    with pytest.raises(PermissionError, match='07:00.0 as a whole although it carries vGPU slices'):
        await controller.dispatch(ask('sliced'), 10001)
    card['gpudevicetype'] = 'VGPUOnly'  # CloudStack found the slices and now keeps the card back by itself
    await controller.dispatch(ask('known'), 10001)


async def test_status_reports_whole_cards_even_when_the_managed_card_is_one(controller):
    status = {'action': 'status', 'session': 'human-session'}
    card = whole_card(controller, '07:00.0')
    result = await controller.dispatch(status, 10001)
    assert result['cards'] == [card] and result['devices'] == [] and result['profiles'][-1]['id'] == 'passthrough'
    def gone():
        raise PermissionError('The configured GPU exposes no real mediated profiles')
    controller.host.profiles, controller.host.gpus = gone, lambda: []
    with pytest.raises(PermissionError, match='no real mediated profiles'):  # the vGPU Manager is missing
        await controller.dispatch(status, 10001)
    card.update(state='Allocated', virtualmachineid='vm-whole')
    result = await controller.dispatch(status, 10001)
    assert result['cards'] == [card] and [p['id'] for p in result['profiles']] == ['passthrough']

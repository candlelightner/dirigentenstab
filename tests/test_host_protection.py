import json
import logging
import time
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from dirigentenstab.cloud import Cloud as SignedCloud
from dirigentenstab.service import Service
from dirigentenstab.store import Store

GIB = 1024


def publish(path, *, available=6 * GIB, age=0, only_local=True, local=('local-host',), minimum=3 * GIB):
    path.write_text(json.dumps({'version': 1, 'updated': time.time() - age, 'healthy': True, 'hosts': [], 'issues': [],
                                'resources': {'memory': {'available_mb': available, 'min_available_mb': minimum,
                                                         'total_mb': 32 * GIB},
                                              'only_local_host': only_local, 'local_host_ids': list(local)}}))


class Cloud:
    def __init__(self):
        self.sent = []
        self.vms = {'stopped': {'id': 'stopped', 'state': 'Stopped', 'memory': 4 * GIB},
                    'small': {'id': 'small', 'state': 'Stopped', 'memory': GIB},
                    'running': {'id': 'running', 'state': 'Running', 'memory': 2 * GIB}}
        self.offerings = {'large': {'id': 'large', 'memory': 8 * GIB}, 'medium': {'id': 'medium', 'memory': 4 * GIB},
                          'small': {'id': 'small', 'memory': GIB}, 'custom': {'id': 'custom', 'iscustomized': True}}
        self.snapshots = {'memory': {'id': 'memory', 'virtualmachineid': 'stopped', 'type': 'DiskAndMemory'},
                          'disk': {'id': 'disk', 'virtualmachineid': 'stopped', 'type': 'Disk'}}

    async def raw(self, command, params):
        key, field, values = {'listVirtualMachines': ('id', 'virtualmachine', self.vms),
                              'listServiceOfferings': ('id', 'serviceoffering', self.offerings),
                              'listVMSnapshot': ('vmsnapshotid', 'vmSnapshot', self.snapshots)}[command]
        value = values.get(params[key])
        return {field: [value] if value else []}

    async def execute(self, command, params):
        self.sent.append(command)
        return {'ok': command}


@pytest.fixture
def e(tmp_path):
    master = tmp_path / 'master'
    master.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'state.db'), str(master))
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                  ('agent', 'agent', 'domain', 'account', 'user', store.seal({})))
    service = Service(store, SimpleNamespace(platform_status=str(tmp_path / 'status.json'), max_output=65536))
    cloud = Cloud()

    async def cloud_client(agent):
        return cloud

    service.cloud_client = cloud_client
    return SimpleNamespace(service=service, cloud=cloud, status=tmp_path / 'status.json', store=store,
                           run=lambda command, params, **kwargs: service.execute('agent', command, params, **kwargs))


NEEDS_MEMORY = [('deployVirtualMachine', {'serviceofferingid': 'medium'}),
                ('deployVnfAppliance', {'serviceofferingid': 'medium'}),
                ('createVMFromBackup', {'serviceofferingid': 'medium'}),
                ('deployVirtualMachine', {'serviceofferingid': 'custom', 'details[0].memory': 4096}),
                ('startVirtualMachine', {'id': 'stopped'}),
                ('scaleVirtualMachine', {'id': 'running', 'serviceofferingid': 'large'}),
                ('revertToVMSnapshot', {'vmsnapshotid': 'memory'})]


@pytest.mark.parametrize('command,params', NEEDS_MEMORY)
async def test_operations_needing_memory_the_host_lacks_are_refused_before_dispatch(e, command, params):
    publish(e.status)
    with pytest.raises(PermissionError, match=r'Host memory is low: 6\.0 GB available, this VM needs (4|6)\.0 GB more, '
                                              r'and the limit is to keep 3\.0 GB available'):
        await e.run(command, params)
    assert e.cloud.sent == []
    assert e.store.one('SELECT status FROM audit ORDER BY id DESC')['status'] == 'failed'
    publish(e.status, available=16 * GIB)
    await e.run(command, params)
    assert e.cloud.sent == [command]


async def test_managed_deployment_is_refused_without_rows(e):
    publish(e.status)
    with pytest.raises(PermissionError, match='Host memory is low'):
        await e.run('deployVirtualMachine', {'serviceofferingid': 'medium'}, managed=True)
    assert e.store.all('SELECT * FROM vm_deployments') == [] and e.store.all('SELECT * FROM vm_access') == []


@pytest.mark.parametrize('command,params', [
    ('stopVirtualMachine', {'id': 'running'}), ('destroyVirtualMachine', {'id': 'stopped'}),
    ('listVirtualMachines', {}), ('deleteSnapshot', {'id': 'x'}), ('rebootVirtualMachine', {'id': 'running'}),
    ('restoreVirtualMachine', {'id': 'running'}), ('recoverVirtualMachine', {'id': 'stopped'}),
    ('changeServiceForVirtualMachine', {'id': 'stopped', 'serviceofferingid': 'large'}),
    ('startVirtualMachine', {'id': 'running'}), ('scaleVirtualMachine', {'id': 'running', 'serviceofferingid': 'small'}),
    ('scaleVirtualMachine', {'id': 'stopped', 'serviceofferingid': 'large'}),
    ('deployVirtualMachine', {'serviceofferingid': 'large', 'startvm': False}),
    ('revertToVMSnapshot', {'vmsnapshotid': 'disk'}),
])
async def test_everything_else_works_on_a_full_host(e, command, params):
    publish(e.status, available=100)
    assert await e.run(command, params) == {'ok': command}


async def test_the_needed_size_counts_and_an_unknown_size_checks_only_what_is_left(e):
    publish(e.status)
    await e.run('startVirtualMachine', {'id': 'small'})  # 6 - 1 keeps more than 3 GB
    for params in ({'serviceofferingid': 'unknown'}, {'serviceofferingid': 'custom'}):
        publish(e.status)
        await e.run('deployVirtualMachine', params)
        publish(e.status, available=2 * GIB)
        with pytest.raises(PermissionError, match=r'2\.0 GB available, and the limit is to keep 3\.0 GB'):
            await e.run('deployVirtualMachine', params)


async def test_operations_started_since_the_last_measurement_are_counted(e):
    publish(e.status, available=8 * GIB)
    await e.run('startVirtualMachine', {'id': 'stopped'})
    with pytest.raises(PermissionError, match=r'8\.0 GB available, 4\.0 GB of it taken by operations just started'):
        await e.run('startVirtualMachine', {'id': 'stopped'})
    publish(e.status, available=8 * GIB, age=-1)  # the watchdog measured again
    await e.run('startVirtualMachine', {'id': 'stopped'})


@pytest.mark.parametrize('text', [None, '{', '[]', '{"updated": 0}', 'old', 'no resources', 'bad resources'])
async def test_missing_old_or_broken_status_only_warns(e, caplog, text):
    if text == 'old':
        publish(e.status, available=0, age=301)
    elif text == 'no resources':  # written by the previous watchdog release
        e.status.write_text(json.dumps({'updated': time.time(), 'healthy': True}))
    elif text == 'bad resources':
        e.status.write_text(json.dumps({'updated': time.time(), 'resources': {'memory': {'available_mb': 'x'}}}))
    elif text:
        e.status.write_text(text)
    with caplog.at_level(logging.WARNING, 'dirigentenstab.limits'):
        await e.run('startVirtualMachine', {'id': 'stopped'})
    assert e.cloud.sent == ['startVirtualMachine'] and 'Host memory not checked' in caplog.text


async def test_only_vms_that_land_on_this_host_are_refused(e):
    publish(e.status, only_local=False)
    await e.run('deployVirtualMachine', {'serviceofferingid': 'large'})
    await e.run('deployVirtualMachine', {'serviceofferingid': 'large', 'hostid': 'other-host'})
    with pytest.raises(PermissionError, match='Host memory is low'):
        await e.run('deployVirtualMachine', {'serviceofferingid': 'large', 'hostid': 'local-host'})
    e.cloud.vms['stopped']['hostid'] = 'local-host'
    with pytest.raises(PermissionError, match='Host memory is low'):
        await e.run('startVirtualMachine', {'id': 'stopped'})


async def test_the_gpu_helper_does_not_check_again_what_the_hub_dispatched(e):
    publish(e.status, available=0)
    e.service.gpu_local = True
    await e.run('startVirtualMachine', {'id': 'stopped'})
    assert e.cloud.sent == ['startVirtualMachine']


async def test_the_check_reads_through_the_signed_transport_and_sends_nothing_when_it_refuses(e, cloudstack):
    cloud = SignedCloud(cloudstack.settings, cloudstack.credentials)

    async def cloud_client(agent):
        return cloud
    e.service.cloud_client = cloud_client
    offerings = [{'id': 'medium', 'memory': 4 * GIB}]
    answers = {'listServiceOfferings': lambda: (200, {'listserviceofferingsresponse': {'serviceoffering': offerings}}),
               'listVirtualMachines': lambda: (200, {'listvirtualmachinesresponse': {
                   'virtualmachine': [e.cloud.vms['stopped']]}}),
               'listVMSnapshot': lambda: (200, {'listvmsnapshotresponse': {'vmSnapshot': [e.cloud.snapshots['memory']]}}),
               'listApis': lambda: (200, {'listapisresponse': {'api': [{'name': 'deployVirtualMachine', 'params': [
                   {'name': 'serviceofferingid', 'type': 'uuid'}]}]}})}
    cloudstack.answer = lambda values: answers.get(
        values['command'], lambda: (200, {values['command'].lower() + 'response': {'id': 'done'}}))()
    publish(e.status)
    for command, params in (('deployVirtualMachine', {'serviceofferingid': 'medium'}),
                            ('startVirtualMachine', {'id': 'stopped'}),
                            ('revertToVMSnapshot', {'vmsnapshotid': 'memory'})):
        with pytest.raises(PermissionError, match=r'this VM needs 4\.0 GB more'):
            await e.run(command, params)
    sent = [request.values['command'] for request in cloudstack.requests]
    assert sent == ['listServiceOfferings', 'listVirtualMachines', 'listVMSnapshot', 'listVirtualMachines']
    publish(e.status, available=16 * GIB)
    assert await e.run('startVirtualMachine', {'id': 'stopped'}) == {'id': 'done'}
    # CloudStack refusing to name the size leaves it unknown: only the reserve itself is checked then.
    answers['listVirtualMachines'] = lambda: (431, {'errorresponse': {'errorcode': 431, 'errortext': 'no such VM'}})
    publish(e.status)
    await e.run('startVirtualMachine', {'id': 'stopped'})
    assert [request.values['command'] for request in cloudstack.requests].count('startVirtualMachine') == 2

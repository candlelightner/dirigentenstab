import importlib.util
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('platform_watchdog',
    Path(__file__).parents[1] / 'scripts/platform_watchdog.py')
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)

NOW = 1_000_000.0


def data(status='Up', resource='Enabled', api=True, vm='Running', agent_host=None, nfsd=(8, 8, 0), stale=(), jobs=0):
    return {'hosts': [{'name': 'kvm-host', 'status': status, 'resource_state': resource, 'address': '10.253.80.1', 'id': 'host-uuid'}],
            'system_vms': [{'name': 's-1-VM', 'type': 'SecondaryStorageVm', 'state': vm}],
            'capacity': {'cpu_allocated_pct': 50.0, 'memory_allocated_pct': 40.0, 'local_storage_used_pct': None,
                         'cpu_threshold_pct': 85.0, 'memory_threshold_pct': 85.0},
            'agent_host': agent_host or f'{wd.ADDRESS}@static', 'api': api,
            'nfsd': {'threads': nfsd[0], 'control_hung': False, 'running': nfsd[1], 'blocked': nfsd[2], 'not_responding': False},
            'stale_jvm': {unit: unit in stale for unit in wd.STALE_JVM_UNITS}, 'running_jobs': jobs}


@pytest.fixture(autouse=True)
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(wd, 'DIRECTORY', tmp_path)
    monkeypatch.setattr(wd, 'STATUS', tmp_path / 'status.json')
    monkeypatch.setattr(wd, 'STATE', tmp_path / 'state.json')
    props = tmp_path / 'agent.properties'
    props.write_text('zone=1\nhost=10.0.0.203@static\nport=8250\n')
    monkeypatch.setattr(wd, 'PROPERTIES', props)
    (tmp_path / 'nfsd-threads').write_text('8\n')
    monkeypatch.setattr(wd, 'write_threads', lambda count: (tmp_path / 'nfsd-threads').write_text(f'{count}\n'))
    # A fixed, comfortable machine instead of the one running the tests.
    monkeypatch.setattr(wd, 'MEMINFO', tmp_path / 'meminfo')
    meminfo(tmp_path)
    monkeypatch.setattr(wd, 'storage_paths', lambda: ())
    monkeypatch.setattr(wd, 'GPU_JOURNAL', tmp_path / 'gpu-control.db')
    monkeypatch.setattr(wd, 'BACKUP_SCHEDULE', tmp_path / 'backup-schedule.json')
    return tmp_path


def meminfo(directory, total=32768, available=20000, swap=8192, swap_free=8192):
    (directory / 'meminfo').write_text(''.join(
        f'{key}:  {value * 1024} kB\n' for key, value in (('MemTotal', total), ('MemAvailable', available),
                                                          ('SwapTotal', swap), ('SwapFree', swap_free))))


def run(d, now=NOW, dry_run=False, restarts=None):
    restarts = [] if restarts is None else restarts
    status = wd.main(dry_run=dry_run, now=now, collector=lambda: d, restart=restarts.append)
    return status, restarts


def test_collect_parses_queries_and_shape(monkeypatch):
    def query(sql):
        if 'FROM host ' in sql:
            return [['kvm-host', 'Up', 'Enabled', '10.253.80.1', 'host-uuid']]
        if 'vm_instance' in sql:
            return [['v-2-VM', 'ConsoleProxy', 'Running', 'Alert'], ['r-3-VM', 'DomainRouter', 'Running', 'NULL']]
        if 'async_job' in sql:
            assert 'UTC_TIMESTAMP()' in sql
            return [['2']]
        if 'cluster_details' in sql:
            return [['1', 'cpuOvercommitRatio', '2'], ['2', 'memoryOvercommitRatio', '1.0']]
        if 'op_host_capacity' in sql:
            return [['1', '1', '40', '5', '200'], ['1', '0', '10', '0', '100'], ['1', '9', '30', '0', '60']]
        return [['cluster.cpu.allocated.capacity.disablethreshold', '0.85'],
                ['cluster.memory.allocated.capacity.disablethreshold', '0.9']]
    result = wd.collect(query, lambda url: url.endswith(f'{wd.ADDRESS}:8080/client/'),
                        lambda unit: unit == 'cloudstack-agent')
    # Raw CPU total 200 x overcommit ratio 2 -> 400 allocatable: (40 + 5) / 400 would be 11.2; ratio is applied to the raw total.
    assert result['stale_jvm'] == {'cloudstack-agent': True, 'cloudstack-management': False}
    assert result['running_jobs'] == 2
    assert result['system_vms'] == [{'name': 'v-2-VM', 'type': 'ConsoleProxy', 'state': 'Running', 'agent_state': 'Alert'},
                                    {'name': 'r-3-VM', 'type': 'DomainRouter', 'state': 'Running'}]
    assert result['api'] is True and result['agent_host'] == '10.0.0.203@static'
    assert result['capacity'] == {'cpu_allocated_pct': 11.2, 'memory_allocated_pct': 10.0,
                                  'local_storage_used_pct': 50.0, 'cpu_threshold_pct': 85.0,
                                  'memory_threshold_pct': 90.0}


def test_status_shape_and_file_modes(paths):
    status, _ = run(data())
    on_disk = json.loads((paths / 'status.json').read_text())
    assert on_disk == status
    assert set(status) == {'version', 'updated', 'healthy', 'hosts', 'management_api', 'system_vms',
                           'capacity', 'secondary_nfs', 'issues', 'actions', 'resources'}
    assert set(status['hosts'][0]) == {'name', 'status', 'resource_state', 'since'}
    assert status['version'] == 1 and status['management_api'] == {'reachable': True}
    assert (paths / 'status.json').stat().st_mode & 0o777 == 0o644
    assert not list(paths.glob('*.tmp'))


@pytest.mark.parametrize('kwargs,healthy', [
    ({}, True),
    ({'status': 'Disconnected'}, False),
    ({'resource': 'Disabled'}, False),
    ({'api': False}, False),
    ({'vm': 'Stopped'}, False),
])
def test_healthy_computation(kwargs, healthy):
    status, _ = run(data(**kwargs))
    assert status['healthy'] is healthy
    assert bool(status['issues']) is (not healthy)


def test_capacity_issue_and_since_tracking():
    d = data()
    d['capacity']['cpu_allocated_pct'] = 87.0
    status, _ = run(d)
    assert status['issues'] == ['CPU allocation 87% >= threshold 85%'] and status['healthy']
    run(data(status='Disconnected'), now=NOW + 10)
    status, _ = run(data(status='Disconnected'), now=NOW + 70)
    assert status['hosts'][0]['since'] == NOW + 10
    status, _ = run(data(), now=NOW + 80)
    assert status['hosts'][0]['since'] == NOW + 80


def test_three_minute_threshold_then_fix_and_restart(paths):
    for offset in (0, 60, 120):
        _, restarts = run(data(status='Disconnected'), now=NOW + offset)
        assert restarts == []
    assert wd.PROPERTIES.read_text().count('10.0.0.203') == 1
    status, restarts = run(data(status='Disconnected', agent_host='10.0.0.203@static'), now=NOW + 180)
    assert restarts == ['cloudstack-agent']
    assert [a['action'] for a in status['actions']] == ['fix-agent-host', 'restart-cloudstack-agent']


def test_restart_rate_limited_to_fifteen_minutes():
    d = data(status='Disconnected')
    run(d, now=NOW)
    _, first = run(d, now=NOW + 180)
    _, early = run(d, now=NOW + 180 + 899)
    _, late = run(d, now=NOW + 180 + 900)
    assert (first, early, late) == (['cloudstack-agent'], [], ['cloudstack-agent'])


def test_agent_properties_fix_backs_up_and_preserves_other_lines():
    d = data(status='Disconnected', agent_host='10.0.0.203@static')
    run(d, now=NOW)
    run(d, now=NOW + 180)
    assert wd.PROPERTIES.read_text() == f'zone=1\nhost={wd.ADDRESS}@static\nport=8250\n'
    backups = list(wd.PROPERTIES.parent.glob('agent.properties.bak-*'))
    assert len(backups) == 1 and 'host=10.0.0.203@static' in backups[0].read_text()
    # Correct address: untouched, no further backups.
    run(data(status='Disconnected'), now=NOW + 2000)
    assert len(list(wd.PROPERTIES.parent.glob('agent.properties.bak-*'))) == 1


def test_agent_host_match_is_exact_on_the_host_part():
    down = {'nfsd_blocked_runs': 0, 'hosts': {'kvm-host': {'not_up_since': NOW - 300}}}
    wrong_prefix = data(status='Disconnected', agent_host=f'{wd.ADDRESS}0@static')
    assert [s[0] for s in wd.plan(wrong_prefix, down, NOW)] == ['fix-agent-host', 'restart-cloudstack-agent']
    assert [s[0] for s in wd.plan(data(status='Disconnected'), down, NOW)] == ['restart-cloudstack-agent']
    bare = data(status='Disconnected', agent_host=wd.ADDRESS)
    assert [s[0] for s in wd.plan(bare, down, NOW)] == ['restart-cloudstack-agent']


def test_agent_host_fix_rate_limited(paths):
    d = data(status='Disconnected', agent_host='10.0.0.203@static')
    run(d, now=NOW)
    run(d, now=NOW + 180)
    assert wd.PROPERTIES.read_text().count(wd.ADDRESS) == 1
    wd.PROPERTIES.write_text('host=10.0.0.203@static\n')
    status, _ = run(d, now=NOW + 240)
    assert 'host=10.0.0.203' in wd.PROPERTIES.read_text()
    assert [a['action'] for a in status['actions']].count('fix-agent-host') == 1
    run(d, now=NOW + 180 + wd.AGENT_HOST_FIX_INTERVAL)
    assert wd.PROPERTIES.read_text().startswith(f'host={wd.ADDRESS}@static')
    assert len(list(wd.PROPERTIES.parent.glob('agent.properties.bak-*'))) == 2


def test_no_remediation_for_api_or_system_vm_problems(paths):
    for offset in (0, 300):
        status, restarts = run(data(api=False, vm='Stopped'), now=NOW + offset)
        assert restarts == [] and status['actions'] == []
    assert 'host=10.0.0.203' in wd.PROPERTIES.read_text()


def test_database_failure_reports_without_remediation(paths):
    def broken():
        raise OSError('no socket')
    status = wd.main(now=NOW, collector=broken, restart=lambda s: pytest.fail('restart'))
    assert not status['healthy'] and 'database unreadable' in status['issues'][0]


def test_dry_run_changes_nothing(paths, capsys):
    d = data(status='Disconnected', agent_host='10.0.0.203@static')
    run(d, now=NOW)
    before = {p.name: p.read_bytes() for p in paths.iterdir()}
    status, restarts = run(d, now=NOW + 200, dry_run=True)
    out = json.loads(capsys.readouterr().out)
    assert [a['action'] for a in out['planned_actions']] == ['fix-agent-host', 'restart-cloudstack-agent']
    assert restarts == [] and {p.name: p.read_bytes() for p in paths.iterdir()} == before


def nfs_threads(paths):
    return int((paths / 'nfsd-threads').read_text())


def test_nfsd_stuck_needs_two_runs_then_reports_and_raises(paths):
    stuck = data(nfsd=(8, 8, 8))
    status, _ = run(stuck)
    assert status['healthy'] is True and status['secondary_nfs'] == {'nfsd_threads': 8, 'blocked': 8, 'stuck': False}
    assert nfs_threads(paths) == 8
    status, _ = run(stuck, now=NOW + 60)
    assert status['healthy'] is False and status['secondary_nfs']['stuck'] is True
    assert any('nfsd threads blocked' in issue for issue in status['issues'])
    assert nfs_threads(paths) == 24
    assert status['actions'][-1]['action'] == 'raise-nfsd-threads'


def test_nfsd_blocked_run_counter_resets_when_recovered(paths):
    run(data(nfsd=(8, 8, 8)))
    run(data(), now=NOW + 60)
    status, _ = run(data(nfsd=(8, 8, 8)), now=NOW + 120)
    assert status['secondary_nfs']['stuck'] is False and nfs_threads(paths) == 8


def test_nfsd_raise_rate_limited_and_capped_at_64(paths):
    run(data(nfsd=(8, 8, 8)))
    run(data(nfsd=(8, 8, 8)), now=NOW + 60)
    assert nfs_threads(paths) == 24
    run(data(nfsd=(24, 24, 24)), now=NOW + 120)
    assert nfs_threads(paths) == 24  # inside the 15 minute window
    run(data(nfsd=(24, 24, 24)), now=NOW + 60 + 900)
    assert nfs_threads(paths) == 40
    run(data(nfsd=(56, 56, 56)), now=NOW + 60 + 1800)
    assert nfs_threads(paths) == 64
    status, _ = run(data(nfsd=(64, 64, 64)), now=NOW + 60 + 2700)
    assert nfs_threads(paths) == 64 and status['secondary_nfs']['stuck'] is True  # reported, nothing more to raise
    assert [a['action'] for a in status['actions']].count('raise-nfsd-threads') == 3


def test_nfsd_no_action_when_healthy_or_mostly_idle(paths):
    for minute in range(4):
        status, _ = run(data(nfsd=(8, 8, 1)), now=NOW + 60 * minute)
    assert nfs_threads(paths) == 8 and status['healthy'] is True and status['actions'] == []


def test_nfsd_dry_run_changes_nothing(paths, capsys):
    run(data(nfsd=(8, 8, 8)))
    run(data(nfsd=(8, 8, 8)), now=NOW + 60, dry_run=True)
    assert nfs_threads(paths) == 8
    assert 'raise-nfsd-threads' in capsys.readouterr().out
    assert json.loads((paths / 'status.json').read_text())['updated'] == NOW


def test_nfsd_control_hung_reports_stuck_and_never_raises(paths, monkeypatch):
    def hang():
        raise subprocess.TimeoutExpired('cat', 5)
    monkeypatch.setattr(wd, 'read_threads', hang)
    monkeypatch.setattr(wd, 'write_threads', lambda count: pytest.fail('write would hang'))
    nfsd = wd.nfsd_state()
    assert nfsd['threads'] is None and nfsd['control_hung'] is True
    hung = data()
    hung['nfsd'] = {**hung['nfsd'], 'threads': None, 'control_hung': True}
    status, _ = run(hung)
    assert status['healthy'] is False and status['secondary_nfs']['stuck'] is True
    assert any('nfsd control interface hung' in issue for issue in status['issues'])
    assert status['actions'] == [] and nfs_threads(paths) == 8


def test_overcommit_ratio_multiplies_raw_total():
    def query(sql):
        if 'FROM host ' in sql or 'vm_instance' in sql or 'configuration' in sql:
            return []
        if 'async_job' in sql:
            return [['0']]
        if 'cluster_details' in sql:
            return [['1', 'cpuOvercommitRatio', '2']]
        return [['1', '1', '8500', '0', '13600'], ['1', '0', '1', '0', '10']]
    capacity = wd.collect(query, lambda url: True, lambda unit: False)['capacity']
    assert capacity['cpu_allocated_pct'] == 31.2 and capacity['memory_allocated_pct'] == 10.0


def test_stale_agent_reports_and_restarts():
    status, restarts = run(data(stale=('cloudstack-agent',)))
    assert status['healthy'] is False
    assert status['issues'] == ['cloudstack-agent runs replaced Java files (JDK upgraded under it); '
                                'process spawning fails until restart']
    assert restarts == ['cloudstack-agent']
    assert status['actions'][-1]['action'] == 'restart-stale-jvm'


def test_stale_management_deferred_while_jobs_running():
    d = data(stale=('cloudstack-management',), jobs=3)
    status, restarts = run(d)
    assert restarts == [] and status['actions'] == [] and status['healthy'] is False
    assert 'restart deferred: 3 CloudStack jobs running' in status['issues'][0]
    _, restarts = run(data(stale=('cloudstack-management',)), now=NOW + 60)
    assert restarts == ['cloudstack-management']


def test_stale_restart_rate_limited_per_unit():
    both = data(stale=wd.STALE_JVM_UNITS)
    _, first = run(both)
    _, early = run(both, now=NOW + 899)
    _, late = run(both, now=NOW + 900)
    assert first == list(wd.STALE_JVM_UNITS) and early == [] and late == list(wd.STALE_JVM_UNITS)
    _, other = run(data(stale=('cloudstack-management',)), now=NOW + 1000)
    assert other == []  # management stamped at NOW + 900
    _, fresh = run(data(stale=('cloudstack-agent',)), now=NOW + 2000)
    assert fresh == ['cloudstack-agent']


def test_stale_agent_not_restarted_twice_with_not_up_path():
    down = {'nfsd_blocked_runs': 0, 'hosts': {'kvm-host': {'not_up_since': NOW - 300}}}
    steps = wd.plan(data(status='Disconnected', stale=wd.STALE_JVM_UNITS), down, NOW)
    assert steps == [('restart-cloudstack-agent', 'host(s) not Up for 3+ minutes: kvm-host'),
                     ('restart-stale-jvm', 'cloudstack-management runs replaced Java files')]


def test_a_remote_host_being_down_never_restarts_the_local_agent(monkeypatch):
    monkeypatch.setattr(wd.socket, 'gethostname', lambda: 'here.lan')
    down = {'nfsd_blocked_runs': 0, 'hosts': {'remote': {'not_up_since': NOW - 300}, 'here': {'not_up_since': NOW - 300}}}
    remote = data(agent_host='10.0.0.203@static')
    remote['hosts'] = [{'name': 'remote', 'status': 'Down', 'resource_state': 'Enabled', 'address': '10.9.9.9'}]
    assert wd.plan(remote, down, NOW) == []
    remote['hosts'].append({'name': 'here', 'status': 'Down', 'resource_state': 'Enabled', 'address': '10.9.9.8'})
    steps = dict(wd.plan(remote, down, NOW))
    assert set(steps) == {'fix-agent-host', 'restart-cloudstack-agent'}
    assert steps['restart-cloudstack-agent'].endswith(': here')


def test_memory_limit_default_fits_small_and_large_hosts(paths):
    for total, limit in ((4096, 1024), (8192, 2048), (16384, 2048), (32768, 3276), (262144, 8192)):
        meminfo(paths, total=total, available=total)
        usage, low = wd.resources()
        assert usage['memory']['min_available_mb'] == limit and low == []


def test_memory_and_swap_thresholds_and_overrides(paths, monkeypatch):
    meminfo(paths, available=3276, swap_free=2048)  # exactly at both limits
    assert wd.resources()[1] == []
    meminfo(paths, available=3275, swap_free=2047)
    assert wd.resources()[1] == ['Host memory low: 3.2 GB available, limit 3.2 GB',
                                 'Host swap high: 6.0 GB of 8.0 GB used, limit 75%']
    meminfo(paths, swap=0, swap_free=0)
    assert wd.resources()[1] == []
    meminfo(paths, available=6551, swap_free=0)  # just below twice the memory limit
    assert wd.resources()[1] == ['Host swap high: 8.0 GB of 8.0 GB used, limit 75%']
    meminfo(paths, available=6552, swap_free=0)
    assert wd.resources()[1] == []
    monkeypatch.setitem(wd.CONFIG, 'HOST_MAX_SWAP_USED_PCT', '0')
    meminfo(paths, swap_free=8000)
    assert wd.resources()[1] == []  # an explicit swap limit does not bypass the memory condition
    monkeypatch.setitem(wd.CONFIG, 'HOST_MIN_AVAILABLE_MEMORY_MB', '30000')
    meminfo(paths, swap_free=8000)
    assert [issue.split(':')[0] for issue in wd.resources()[1]] == ['Host memory low', 'Host swap high']


@pytest.mark.parametrize('available, issues', [
    (17408, []),  # idle pages in swap with plenty of memory
    (4096, ['Host swap high: 6.6 GB of 8.0 GB used, limit 75%']),
])
def test_high_swap_is_reported_only_when_memory_is_short(paths, available, issues):
    meminfo(paths, available=available, swap_free=1434)
    status, _ = run(data())
    assert status['issues'] == issues and status['healthy'] is (not issues)


def test_disk_thresholds_report_each_file_system_once(paths, monkeypatch):
    names = ('VM storage', 'database', 'Docker')
    folders = [paths / name for name in names]
    for folder in folders:
        folder.mkdir()
    monkeypatch.setattr(wd, 'storage_paths', lambda: [*zip(names, map(str, folders), strict=True), ('gone', str(paths / 'gone'))])
    free = [10 * 2**30]
    monkeypatch.setattr(wd.shutil, 'disk_usage', lambda path: wd.shutil._ntuple_diskusage(4096 * 2**30, 0, free[0]))
    usage, low = wd.resources()
    assert usage['disks'] == [{'name': 'VM storage, database, Docker', 'free_mb': 10240, 'total_mb': 4194304,
                               'min_free_mb': 20480}]
    assert low == ['Disk space low (VM storage, database, Docker): 10.0 GB free, limit 20.0 GB']
    monkeypatch.setitem(wd.CONFIG, 'HOST_MIN_FREE_DISK_GB', '10')
    assert wd.resources()[1] == []
    monkeypatch.setitem(wd.CONFIG, 'HOST_MIN_FREE_DISK_GB', '')
    monkeypatch.setattr(wd.shutil, 'disk_usage', lambda path: wd.shutil._ntuple_diskusage(50 * 2**30, 0, 6 * 2**30))
    assert wd.resources()[0]['disks'][0]['min_free_mb'] == 5120 and wd.resources()[1] == []


def test_storage_paths_follow_the_agent_and_docker_configuration(tmp_path, monkeypatch):
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    monkeypatch.setattr(real, 'PROPERTIES', tmp_path / 'agent.properties')
    monkeypatch.setattr(real, 'DOCKER_CONFIG', tmp_path / 'daemon.json')
    assert dict(real.storage_paths()) == {'VM storage': '/var/lib/libvirt/images', 'database': '/var/lib/mysql',
                                          'Docker': '/var/lib/docker'}
    (tmp_path / 'agent.properties').write_text('local.storage.path=/srv/vms\n')
    (tmp_path / 'daemon.json').write_text('{"data-root": "/srv/docker"}')
    assert [path for _, path in real.storage_paths()] == ['/srv/vms', '/var/lib/mysql', '/srv/docker']


def test_low_resources_are_reported_first_and_change_nothing_on_the_host(paths):
    meminfo(paths, available=500)
    status, restarts = run(data(agent_host='10.0.0.1@static', api=False))
    assert status['healthy'] is False and status['issues'][0].startswith('Host memory low: 0.5 GB')
    assert status['issues'][1].startswith('Management API')
    assert restarts == [] and status['actions'] == [] and nfs_threads(paths) == 8
    assert json.loads((paths / 'status.json').read_text())['resources']['memory']['available_mb'] == 500


def test_resources_are_reported_without_the_database_and_optional(paths):
    def broken():
        raise OSError('disk full')
    meminfo(paths, available=500)
    status = wd.main(now=NOW, collector=broken)
    assert status['issues'][0].startswith('Host memory low') and 'database unreadable' in status['issues'][1]
    assert status['resources']['only_local_host'] is False and status['resources']['local_host_ids'] == []
    (paths / 'meminfo').unlink()
    status, _ = run(data())
    assert 'resources' not in status and status['healthy'] is True
    assert json.loads((paths / 'status.json').read_text()) == status


def test_status_says_whether_new_vms_land_on_this_host(paths):
    def resources(*hosts):
        d = data()
        d['hosts'] = [{'name': name, 'status': state, 'resource_state': 'Enabled', 'address': address, 'id': name + '-id'}
                      for name, state, address in hosts]
        return run(d)[0]['resources']
    local, remote = ('kvm-host', 'Up', wd.ADDRESS), ('other', 'Up', '10.0.0.9')
    assert resources(local) == resources(local) | {'local_host_ids': ['kvm-host-id'], 'only_local_host': True}
    assert resources(local, remote)['only_local_host'] is False
    assert resources(local, ('other', 'Disconnected', '10.0.0.9'))['only_local_host'] is True
    assert resources(remote) == resources(remote) | {'local_host_ids': [], 'only_local_host': False}


def gpu_journal(paths, *operations):
    from dirigentenstab.gpu_control import Journal
    journal = Journal(paths / 'gpu-control.db')
    for number, (command, phase, age) in enumerate(operations):
        request = json.dumps({'command': command, 'agent_id': 'secret-agent', 'params': {'id': 'secret-vm', 'name': 'secret-name'}})
        journal.write('INSERT INTO operations(id,fingerprint,request,phase,updated,changed) VALUES(?,?,?,?,?,1)',
                      (str(number), 'x', request, phase, NOW - age))
    return paths / 'gpu-control.db'


def test_gpu_operations_open_for_over_an_hour_are_reported_without_names(paths):
    from dirigentenstab import platform_status
    day = 86400
    path = gpu_journal(paths, ('startVirtualMachine', 'preparing', 35 * day), ('deployVirtualMachine', 'dispatching', 7300),
                       ('stopVirtualMachine', 'reconciliation', 3600), ('unknown', 'preparing', 3599),
                       ('rebootVirtualMachine', 'completed', 9 * day), ('rebootVirtualMachine', 'failed', 9 * day))
    before = path.read_bytes()
    status, restarts = run(data())
    hint = ' of a VM. It blocks new GPU work and updates. Resources → GPUs → Reconcile.'
    assert status['issues'] == ['GPU operation open for 35 d: start' + hint, 'GPU operation open for 2 h: deployment' + hint,
                                'GPU operation open for 1 h: stop' + hint]
    assert not status['healthy'] and not status['actions'] and not restarts
    assert 'secret' not in (paths / 'status.json').read_text()
    assert path.read_bytes() == before and not list(paths.glob('gpu-control.db-*'))
    assert 'GPU operation open for 35 d' in platform_status.banner({**status, 'stale': False})[0]
    # Neither the agents' view (200 characters an issue) cuts the way out.
    assert platform_status.summary(status)['issues'][0].endswith('Reconcile.')


@pytest.mark.parametrize('case', ['missing', 'locked', 'damaged', 'no table', 'no request'])
def test_an_unreadable_gpu_journal_never_disturbs_the_watchdog(paths, monkeypatch, case, capsys):
    path, lock = paths / 'gpu-control.db', None
    connect = sqlite3.connect
    monkeypatch.setattr(wd.sqlite3, 'connect', lambda *args, **kwargs: connect(*args, **{**kwargs, 'timeout': 0}))
    if case == 'damaged':
        path.write_bytes(b'not a database' * 100)
    elif case == 'no table':
        connect(path).close()
        path.touch()
    elif case != 'missing':
        gpu_journal(paths, ('startVirtualMachine', 'preparing', 9999))
        lock = connect(path, isolation_level=None)
        lock.execute('BEGIN EXCLUSIVE' if case == 'locked' else "UPDATE operations SET request='not json'")
    before = path.read_bytes() if path.exists() else None
    status, _ = run(data())
    if lock:
        lock.close()
    assert status['healthy'] and status['issues'] == [] and (paths / 'status.json').exists()
    assert ('GPU journal unreadable' in capsys.readouterr().err) == (case != 'missing')
    assert (path.read_bytes() if path.exists() else None) == before


def test_gpu_operations_are_reported_without_the_cloudstack_database(paths):
    gpu_journal(paths, ('startVirtualMachine', 'preparing', 9999))

    def broken():
        raise OSError('down')
    status = wd.main(now=NOW, collector=broken)
    assert len(status['issues']) == 2 and status['issues'][1].startswith('GPU operation open for 2 h')


def test_overdue_scheduled_backup_reaches_the_owner_banner(paths):
    from dirigentenstab import platform_status
    assert run(data())[0]['healthy']  # no schedule, no banner
    schedule = {'overdue': NOW, 'target': '/mnt/private', 'last': {'at': NOW - 200_000}, 'error': {'text': 'private'}}
    (paths / 'backup-schedule.json').write_text(json.dumps(schedule))
    assert run(data())[0]['healthy']
    status, _ = run(data(), now=NOW + 1)
    text, unhealthy = platform_status.banner({**status, 'stale': False})
    assert unhealthy and 'Scheduled backup overdue: last good one' in text and 'private' not in json.dumps(status)
    (paths / 'backup-schedule.json').write_text(json.dumps({'overdue': NOW}))
    assert 'none has succeeded yet' in run(data(), now=NOW + 1)[0]['issues'][0]
    (paths / 'backup-schedule.json').write_text('{')
    status, _ = run(data())
    assert not status['healthy'] and status['issues'] == ['Backup schedule unreadable: JSONDecodeError']


def system_vm(kind='SecondaryStorageVm', agent='Disconnected', state='Running'):
    d = data()
    d['system_vms'] = [{'name': 's-1-VM', 'type': kind, 'state': state,
                        **({} if agent is None else {'agent_state': agent})}]
    return d


@pytest.mark.parametrize('kind,effect', [('SecondaryStorageVm', 'Snapshots, templates and backups cannot be managed'),
                                         ('ConsoleProxy', 'Consoles do not open')])
def test_a_system_vm_agent_not_up_for_three_minutes_is_reported_and_only_reported(paths, kind, effect):
    for offset in (0, 60, 179):
        status, _ = run(system_vm(kind), now=NOW + offset)
        assert status['healthy'] and not status['issues']
    status, restarts = run(system_vm(kind, 'Alert'), now=NOW + 180)
    [issue] = status['issues']
    assert f'agent Alert since {wd.clock(NOW)}' in issue and effect in issue and 'Restart' in issue
    assert len(issue) <= 200  # the agent-facing summary cuts longer ones
    assert not status['healthy'] and not restarts and not status['actions']


def test_a_recovered_system_vm_agent_clears_the_issue_and_the_grace_time_starts_again():
    run(system_vm(), now=NOW)
    assert run(system_vm(), now=NOW + 200)[0]['issues']
    status, _ = run(system_vm(agent='Up'), now=NOW + 260)
    assert status['healthy'] and not status['issues']
    assert run(system_vm(), now=NOW + 320)[0]['issues'] == []
    run(system_vm(state='Stopped'), now=NOW + 400)  # a restart of the VM is not counted to the agent
    assert run(system_vm(), now=NOW + 600)[0]['issues'] == []


@pytest.mark.parametrize('kwargs', [{'kind': 'DomainRouter'}, {'agent': None}])
def test_no_agent_issue_for_the_router_or_without_the_field(kwargs):
    run(system_vm(**kwargs), now=NOW)
    status, _ = run(system_vm(**kwargs), now=NOW + 3600)
    assert status['healthy'] and not status['issues']

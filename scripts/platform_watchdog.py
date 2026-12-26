#!/usr/bin/env python3
"""Root-run host watchdog: publish CloudStack platform health and repair one known agent failure.

Read-only data sources: the CloudStack DB (root MySQL socket auth), the management API landing page,
agent.properties, the GPU controller's journal and the backup schedule (only reported, never changed), /proc/meminfo and the free space of the VM storage, database and Docker file systems. Low memory,
swap or disk space is only reported: nothing is killed, stopped or freed.
The only changes it ever makes are fixing the agent's management address (with a backup), restarting cloudstack-agent, restarting cloudstack-agent/cloudstack-management only when their JVM
runs deleted Java files (a JDK upgrade replaced them; the JVM can no longer spawn processes) and only while no
CloudStack job is running, and raising the nfsd thread count (never above 64), all rate limited. It never
restarts nfs-server, never unmounts, and never touches VMs, volumes or the database.

CloudStack 4.23 capacity types (org.apache.cloudstack.api.ApiConstants / com.cloud.capacity.Capacity):
0 memory, 1 cpu (both: allocated, summed per cluster over hosts; total is the RAW capacity, so it is multiplied
by the cluster's cpu/memoryOvercommitRatio from cluster_details, default 1.0, as the allocator does),
2 storage (used), 3 storage allocated, 6 secondary storage, 9 local storage (used, per local pool).
"""

import argparse
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from network_config import load_network

CONFIG = load_network()
ADDRESS = CONFIG['CLOUDSTACK_GATEWAY']
DIRECTORY = Path('/var/lib/dirigentenstab/platform')
STATUS = DIRECTORY / 'status.json'
STATE = DIRECTORY / 'state.json'
PROPERTIES = Path('/etc/cloudstack/agent/agent.properties')
MEMINFO = Path('/proc/meminfo')
DOCKER_CONFIG = Path('/etc/docker/daemon.json')
GPU_JOURNAL = Path('/var/lib/dirigentenstab/gpu-control.db')
BACKUP_SCHEDULE = Path('/var/lib/dirigentenstab/backup-schedule.json')
GPU_OPEN_SECONDS = 3600  # the controller itself ends an operation after 11 minutes
GPU_ACTIONS = {'deployVirtualMachine': 'deployment', 'startVirtualMachine': 'start', 'stopVirtualMachine': 'stop',
               'rebootVirtualMachine': 'reboot', 'destroyVirtualMachine': 'deletion', 'recoverVirtualMachine': 'recovery',
               'restoreVirtualMachine': 'reinstallation', 'scaleVirtualMachine': 'resize',
               'changeServiceForVirtualMachine': 'resize'}
NOT_UP_SECONDS = 180
RESTART_INTERVAL = 900
AGENT_HOST_FIX_INTERVAL = 900
MAX_ACTIONS = 20
NFSD_THREADS = Path('/proc/fs/nfsd/threads')
NFSD_RAISE_INTERVAL = 900
NFSD_STEP, NFSD_MAX = 16, 64
NFSD_STUCK_RUNS = 2
CAPACITY_MEMORY, CAPACITY_CPU, CAPACITY_LOCAL_STORAGE = 0, 1, 9
STALE_JVM_UNITS = ('cloudstack-agent', 'cloudstack-management')
JVM_DIRECTORY = '/usr/lib/jvm/'
RECENT_JOB_MINUTES = 30
SYSTEM_VM_TYPES = ('SecondaryStorageVm', 'ConsoleProxy', 'DomainRouter')
# The system VMs with an agent of their own, and what stops working without it. The router has none.
SYSTEM_VM_AGENTS = {'SecondaryStorageVm': ('Secondary storage VM', 'Snapshots, templates and backups cannot be managed'),
                    'ConsoleProxy': ('Console proxy VM', 'Consoles do not open')}


def mysql(sql):
    result = subprocess.run(['mysql', '-N', 'cloud', '-e', sql], capture_output=True, text=True,
                            timeout=20, check=True)
    return [line.split('\t') for line in result.stdout.splitlines()]


def http_ok(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


def systemctl_restart(service):
    subprocess.run(['systemctl', 'restart', service], capture_output=True, text=True, timeout=120, check=True)


def clock(epoch):
    return datetime.fromtimestamp(epoch).strftime('%H:%M')


def pct(used, total):
    return round(100 * used / total, 1) if total else 0.0


def nfsd_control(command, text=None):
    """Run cat/tee on the nfsd control file in a child: a wedged nfsd mutex leaves it in D state, so on timeout kill it and never wait."""
    child = subprocess.Popen(command, stdin=subprocess.PIPE if text else subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True)
    try:
        out = child.communicate(text, timeout=5)[0]
    except subprocess.TimeoutExpired:
        child.kill()  # no wait()/communicate(): a D-state child cannot die
        raise
    if child.returncode:
        raise OSError(f'{command[0]} exited {child.returncode}')
    return out


def read_threads():
    return int(nfsd_control(['cat', str(NFSD_THREADS)]))


def write_threads(count):
    nfsd_control(['tee', str(NFSD_THREADS)], f'{count}\n')


def nfsd_state():
    """Loopback secondary storage: nfsd threads in uninterruptible sleep (D) and the configured thread count."""
    total = blocked = 0
    reader_stuck = False
    for stat in Path('/proc').glob('[0-9]*/stat'):
        try:
            text = stat.read_text()
        except OSError:
            continue  # the process exited
        name, _, rest = text.rpartition(')')
        if name.partition('(')[2] == 'nfsd':
            total += 1
            blocked += rest.split()[0] == 'D'
        elif rest.split()[0] == 'D':
            try:  # a reader left by an earlier run: do not pile up another
                reader_stuck = reader_stuck or str(NFSD_THREADS) in stat.with_name('cmdline').read_text()
            except OSError:
                pass
    hung, configured = reader_stuck, 0
    if not hung:
        try:
            configured = read_threads()
        except subprocess.TimeoutExpired:
            hung = True
        except (OSError, ValueError):
            pass
    # Supporting signal only: the latest client message about the server is "not responding", not "OK".
    try:
        lines = subprocess.run(['dmesg'], capture_output=True, text=True, timeout=10).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        lines = []
    last = [line for line in lines if re.search(r'nfs: server \S+ (not responding|OK)', line)]
    return {'threads': None if hung else configured, 'control_hung': hung, 'running': total, 'blocked': blocked,
            'not_responding': bool(last) and 'not responding' in last[-1]}


def stale_jvm(unit):
    """True when the unit's running JVM maps deleted files under /usr/lib/jvm (the JDK was replaced under it)."""
    shown = subprocess.run(['systemctl', 'show', '-p', 'MainPID', '--value', unit], capture_output=True, text=True,
                           timeout=10)
    pid = shown.stdout.strip()
    if not pid.isdigit() or int(pid) == 0:
        return False
    try:
        lines = Path(f'/proc/{pid}/maps').read_text().splitlines()
    except OSError:
        return False
    return any(JVM_DIRECTORY in line and line.endswith(' (deleted)') for line in lines)


def limit(key, default):
    """An operator's override from .env (installed with the network values), else the default for this host."""
    return int(CONFIG.get(key) or default)


def gib(megabytes):
    return f'{megabytes / 1024:.1f} GB'


def storage_paths():
    try:
        match = re.search(r'^local\.storage\.path=(.+)$', PROPERTIES.read_text(), re.M)
    except OSError:
        match = None
    try:
        docker = json.loads(DOCKER_CONFIG.read_text()).get('data-root')
    except (OSError, ValueError, AttributeError):
        docker = None
    return (('VM storage', match.group(1).strip() if match else '/var/lib/libvirt/images'),
            ('database', '/var/lib/mysql'), ('Docker', docker or '/var/lib/docker'))


def resources():
    """(memory, swap and free disk space of this machine with their limits, one message per low resource)."""
    info = {key: int(value.split()[0]) // 1024 for key, _, value in
            (line.partition(':') for line in MEMINFO.read_text().splitlines())}
    total = info['MemTotal']
    # Keep a tenth of the host free, at least 2 GB (a quarter on hosts under 8 GB) and never more than 8 GB.
    memory = {'available_mb': info['MemAvailable'], 'total_mb': total,
              'min_available_mb': limit('HOST_MIN_AVAILABLE_MEMORY_MB', max(min(total // 4, 2048), min(total // 10, 8192)))}
    swap = {'used_mb': info['SwapTotal'] - info['SwapFree'], 'total_mb': info['SwapTotal'],
            'max_used_pct': limit('HOST_MAX_SWAP_USED_PCT', 75)}
    disks = {}
    for name, path in storage_paths():
        try:
            device, usage = os.stat(path).st_dev, shutil.disk_usage(path)
        except OSError:
            continue
        if device in disks:  # one file system, reported once
            disks[device]['name'] += f', {name}'
            continue
        size = usage.total // 2**20
        minimum = CONFIG.get('HOST_MIN_FREE_DISK_GB')
        disks[device] = {'name': name, 'free_mb': usage.free // 2**20, 'total_mb': size,
                         'min_free_mb': int(minimum) * 1024 if minimum else min(size // 10, 20480)}
    low = []
    if memory['available_mb'] < memory['min_available_mb']:
        low.append(f"Host memory low: {gib(memory['available_mb'])} available, limit {gib(memory['min_available_mb'])}")
    # Linux leaves idle pages in swap; that is harmless while memory is plentiful.
    if (100 * swap['used_mb'] > swap['max_used_pct'] * swap['total_mb']
            and memory['available_mb'] < 2 * memory['min_available_mb']):
        low.append(f"Host swap high: {gib(swap['used_mb'])} of {gib(swap['total_mb'])} used, "
                   f"limit {swap['max_used_pct']}%")
    low += [f"Disk space low ({d['name']}): {gib(d['free_mb'])} free, limit {gib(d['min_free_mb'])}"
            for d in disks.values() if d['free_mb'] < d['min_free_mb']]
    return {'memory': memory, 'swap': swap, 'disks': list(disks.values())}, low


def gpu_issues(now):
    """One message per GPU operation left open; without VM or agent names, because every agent reads the status."""
    if not GPU_JOURNAL.exists():
        return []
    with closing(sqlite3.connect(f'{GPU_JOURNAL.as_uri()}?mode=ro', uri=True, timeout=2)) as journal:
        rows = journal.execute("SELECT json_extract(request,'$.command'), updated FROM operations WHERE updated<=? "
                               "AND phase IN ('preparing','dispatching','reconciliation') ORDER BY updated, id",
                               (now - GPU_OPEN_SECONDS,)).fetchall()
    ages = [(command, int(now - updated) // 3600) for command, updated in rows]
    return [f"GPU operation open for {f'{hours // 24} d' if hours >= 24 else f'{hours} h'}: "
            f"{GPU_ACTIONS.get(command, 'action')} of a VM. It blocks new GPU work and updates. "
            'Resources → GPUs → Reconcile.' for command, hours in ages]


def backup_issues(now):
    """The scheduled run itself writes until when the next good backup is due (maintenance.py, overdue_after)."""
    try:
        schedule = json.loads(BACKUP_SCHEDULE.read_text())
    except FileNotFoundError:
        return []
    if now <= schedule['overdue']:
        return []
    last = schedule.get('last')
    since = datetime.fromtimestamp(last['at']).strftime('last good one %Y-%m-%d %H:%M') if last else 'none has succeeded yet'
    return [f'Scheduled backup overdue: {since}. Run `.venv/bin/dirigentenstab schedule` on the host to see why.']


def add_resources(status, sample, hosts):
    """Put the host's resources into the status; the hub refuses new VMs only where they are sure to land here."""
    usage, low = sample
    candidates = [h for h in hosts if h['status'] == 'Up' and h['resource_state'] == 'Enabled']
    status['resources'] = {**usage, 'local_host_ids': [h['id'] for h in hosts if local_host(h)],
                           'only_local_host': bool(candidates) and all(local_host(h) for h in candidates)}
    status['issues'] = low + status['issues']  # first: the owner banner shows only a few
    status['healthy'] = status['healthy'] and not low


def collect(query=mysql, reachable=http_ok, jvm_stale=stale_jvm):
    """Read the platform; raises on database failure so callers never act on missing data."""
    hosts = [{'name': n, 'status': s, 'resource_state': r, 'address': a, 'id': i} for n, s, r, a, i in query(
        "SELECT name, status, resource_state, private_ip_address, uuid FROM host "
        "WHERE type='Routing' AND removed IS NULL")]
    # agent_state is what listSystemVms calls `agentstate`: the status of the host row named like the VM.
    vms = [{'name': n, 'type': t, 'state': s, **({} if a in (None, 'NULL') else {'agent_state': a})}
           for n, t, s, a in query(
        "SELECT v.name, v.type, v.state, h.status FROM vm_instance v LEFT JOIN host h ON h.name=v.name "
        "AND h.data_center_id=v.data_center_id AND h.type IN ('SecondaryStorageVM','ConsoleProxy') "
        "AND h.removed IS NULL WHERE v.removed IS NULL AND v.type IN ("
        + ','.join(f"'{t}'" for t in SYSTEM_VM_TYPES) + ')')]
    # Per cluster: allocated (used + reserved) over total; the worst cluster is reported.
    ratios = {}
    for cluster, name, value in query("SELECT cluster_id, name, value FROM cluster_details "
                                      "WHERE name IN ('cpuOvercommitRatio','memoryOvercommitRatio')"):
        ratios[cluster, name] = float(value)
    totals = {}
    for cluster, kind, used, reserved, total in query(
            'SELECT cluster_id, capacity_type, SUM(used_capacity), SUM(reserved_capacity), SUM(total_capacity) '
            f'FROM op_host_capacity WHERE capacity_type IN ({CAPACITY_MEMORY},{CAPACITY_CPU},'
            f'{CAPACITY_LOCAL_STORAGE}) GROUP BY cluster_id, capacity_type'):
        kind = int(kind)
        ratio = ratios.get((cluster, {CAPACITY_CPU: 'cpuOvercommitRatio', CAPACITY_MEMORY: 'memoryOvercommitRatio'}.get(kind)), 1.0)
        value = pct(float(used) + float(reserved), float(total) * ratio)
        totals[kind] = max(totals.get(kind, 0.0), value)
    thresholds = dict(query(
        "SELECT name, value FROM configuration WHERE name IN "
        "('cluster.cpu.allocated.capacity.disablethreshold','cluster.memory.allocated.capacity.disablethreshold')"))
    capacity = {
        'cpu_allocated_pct': totals.get(CAPACITY_CPU, 0.0),
        'memory_allocated_pct': totals.get(CAPACITY_MEMORY, 0.0),
        'local_storage_used_pct': totals.get(CAPACITY_LOCAL_STORAGE),
        'cpu_threshold_pct': round(100 * float(thresholds.get('cluster.cpu.allocated.capacity.disablethreshold', 0.85)), 1),
        'memory_threshold_pct': round(100 * float(thresholds.get('cluster.memory.allocated.capacity.disablethreshold', 0.85)), 1),
    }
    try:
        text = PROPERTIES.read_text()
        match = re.search(r'^host=(.*)$', text, re.M)
        agent_host = match.group(1).strip() if match else None
    except OSError:
        agent_host = None
    # async_job.created is stored in UTC.
    jobs = int(query('SELECT COUNT(*) FROM async_job WHERE job_status=0 AND created > '
                     f'UTC_TIMESTAMP() - INTERVAL {RECENT_JOB_MINUTES} MINUTE')[0][0])
    return {'hosts': hosts, 'system_vms': vms, 'capacity': capacity, 'agent_host': agent_host,
            'api': reachable(f'http://{ADDRESS}:8080/client/'), 'nfsd': nfsd_state(),
            'stale_jvm': {unit: jvm_stale(unit) for unit in STALE_JVM_UNITS}, 'running_jobs': jobs}


def evaluate(data, state, now):
    """Pure: build the status document and the new state from collected data."""
    known = state.get('hosts', {})
    hosts, tracked, issues = [], {}, []
    for host in data['hosts']:
        old = known.get(host['name'], {})
        key = (host['status'],)
        since = old['since'] if old.get('key') == list(key) else now
        up = host['status'] == 'Up'
        not_up_since = None if up else old.get('not_up_since') or now
        tracked[host['name']] = {'key': list(key), 'since': since, 'not_up_since': not_up_since}
        hosts.append({'name': host['name'], 'status': host['status'],
                      'resource_state': host['resource_state'], 'since': since})
        if not up:
            issues.append(f"Host {host['name']} {host['status']} since {clock(since)}")
        elif host['resource_state'] != 'Enabled':
            issues.append(f"Host {host['name']} is {host['resource_state']}, not Enabled")
    if not data['hosts']:
        issues.append('No Routing hosts registered')
    if not data['api']:
        issues.append(f'Management API at {ADDRESS}:8080 unreachable')
    known_vms = state.get('system_vms', {})
    agents, agents_lost = {}, False
    for vm in data['system_vms']:
        if vm['state'] != 'Running':
            issues.append(f"System VM {vm['name']} ({vm['type']}) is {vm['state']}")
        elif vm['type'] in SYSTEM_VM_AGENTS and vm.get('agent_state', 'Up') != 'Up':
            # Not Up for a moment is normal after a restart, so the same grace time as for hosts.
            since = agents[vm['name']] = known_vms.get(vm['name'], now)
            if now - since >= NOT_UP_SECONDS:
                agents_lost = True
                label, effect = SYSTEM_VM_AGENTS[vm['type']]
                issues.append(f"{label} {vm['name']}: agent {vm['agent_state']} since {clock(since)}. {effect}. "
                              'Restart the VM in CloudStack or its `cloud` service (docs/RECOVERY.md).')
    capacity = data['capacity']
    for label, key in (('CPU', 'cpu'), ('Memory', 'memory')):
        if capacity[f'{key}_allocated_pct'] >= capacity[f'{key}_threshold_pct']:
            issues.append(f"{label} allocation {capacity[f'{key}_allocated_pct']:.0f}% >= threshold "
                          f"{capacity[f'{key}_threshold_pct']:.0f}%")
    nfsd = data['nfsd']
    # Most or all nfsd threads blocked, on consecutive runs: the loopback NFS export is deadlocked.
    blocked_now = nfsd['running'] > 0 and 4 * nfsd['blocked'] >= 3 * nfsd['running']
    runs = state.get('nfsd_blocked_runs', 0) + 1 if blocked_now else 0
    stuck = runs >= NFSD_STUCK_RUNS or nfsd['control_hung']
    if nfsd['control_hung']:
        issues.append('Secondary storage NFS stuck: nfsd control interface hung (/proc/fs/nfsd/threads not answering)')
    elif stuck:
        issues.append(f"Secondary storage NFS stuck: {nfsd['blocked']}/{nfsd['running']} nfsd threads blocked"
                      + (' (kernel reports server not responding)' if nfsd['not_responding'] else ''))
    stale = [unit for unit in STALE_JVM_UNITS if data['stale_jvm'][unit]]
    for unit in stale:
        issues.append(f'{unit} runs replaced Java files (JDK upgraded under it); process spawning fails until restart'
                      + (f"; restart deferred: {data['running_jobs']} CloudStack jobs running" if data['running_jobs'] else ''))
    healthy = (bool(hosts) and not stuck and not stale and not agents_lost and all(h['status'] == 'Up' and h['resource_state'] == 'Enabled' for h in hosts)
               and data['api'] and all(v['state'] == 'Running' for v in data['system_vms']))
    status = {'version': 1, 'updated': now, 'healthy': healthy, 'hosts': hosts,
              'management_api': {'reachable': data['api']}, 'system_vms': data['system_vms'],
              'capacity': capacity,
              'secondary_nfs': {'nfsd_threads': nfsd['threads'], 'blocked': nfsd['blocked'], 'stuck': stuck},
              'issues': issues, 'actions': list(state.get('actions', []))[-MAX_ACTIONS:]}
    return status, {**state, 'hosts': tracked, 'system_vms': agents, 'nfsd_blocked_runs': runs}


def local_host(host):
    """Only this machine's agent can be repaired here; another host being down says nothing about it."""
    return host['address'] == ADDRESS or host['name'].split('.')[0] == socket.gethostname().split('.')[0]


def plan(data, state, now):
    """Pure: the remediations due now, as (name, detail) tuples."""
    steps = []
    nfsd = data['nfsd']
    if (state['nfsd_blocked_runs'] >= NFSD_STUCK_RUNS and 0 < (nfsd['threads'] or 0) < NFSD_MAX
            and now - state.get('last_nfsd_raise', 0) >= NFSD_RAISE_INTERVAL):
        target = min(NFSD_MAX, nfsd['threads'] + NFSD_STEP)
        steps.append(('raise-nfsd-threads', f"{nfsd['blocked']}/{nfsd['running']} nfsd threads blocked; "
                                            f"{nfsd['threads']} -> {target}"))
    stuck = [h['name'] for h in data['hosts']
             if state['hosts'][h['name']]['not_up_since'] is not None
             and now - state['hosts'][h['name']]['not_up_since'] >= NOT_UP_SECONDS and local_host(h)]
    if stuck:
        if (data['agent_host'] is not None and data['agent_host'].partition('@')[0] != ADDRESS
                and now - state.get('last_agent_host_fix', 0) >= AGENT_HOST_FIX_INTERVAL):
            steps.append(('fix-agent-host', f"agent.properties host={data['agent_host']} -> {ADDRESS}@static"))
        if now - state.get('last_agent_restart', 0) >= RESTART_INTERVAL:
            steps.append(('restart-cloudstack-agent', 'host(s) not Up for 3+ minutes: ' + ', '.join(stuck)))
    restarting = any(name == 'restart-cloudstack-agent' for name, _ in steps)
    for unit in STALE_JVM_UNITS:
        if (data['stale_jvm'][unit] and not data['running_jobs'] and not (restarting and unit == 'cloudstack-agent')
                and now - state.get(f'last_stale_restart:{unit}', 0) >= RESTART_INTERVAL):
            steps.append(('restart-stale-jvm', f'{unit} runs replaced Java files'))
    return steps


def fix_agent_host(now):
    text = PROPERTIES.read_text()
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    backup = PROPERTIES.with_name(PROPERTIES.name + f'.bak-{stamp}')
    backup.write_text(text)
    os.chmod(backup, PROPERTIES.stat().st_mode & 0o777)
    fixed = re.sub(r'^host=.*$', f'host={ADDRESS}@static', text, flags=re.M)
    temp = PROPERTIES.with_name(PROPERTIES.name + '.watchdog-tmp')
    temp.write_text(fixed)
    os.chmod(temp, PROPERTIES.stat().st_mode & 0o777)
    temp.replace(PROPERTIES)
    return f'backup {backup.name}'


def execute(steps, state, now, restart=systemctl_restart):
    actions = []
    for name, detail in steps:
        try:
            if name == 'fix-agent-host':
                state['last_agent_host_fix'] = now  # set first: a failing write must not be retried every minute
                result = f'{detail}; ' + fix_agent_host(now)
            elif name == 'raise-nfsd-threads':
                state['last_nfsd_raise'] = now  # set first: a failing write must not be retried every minute
                write_threads(detail.rpartition(' -> ')[2])
                result = f'{detail}; raised'
            elif name == 'restart-stale-jvm':
                unit = detail.partition(' ')[0]
                state[f'last_stale_restart:{unit}'] = now  # set first: a failing restart must not be retried every minute
                restart(unit)
                result = f'{detail}; restarted'
            else:
                restart('cloudstack-agent')
                state['last_agent_restart'] = now
                result = f'{detail}; restarted'
        except (OSError, subprocess.SubprocessError) as error:
            result = f'failed: {error}'
            if name == 'restart-cloudstack-agent':
                state['last_agent_restart'] = now  # a failing restart must not be retried every minute
        actions.append({'at': now, 'action': name, 'result': result})
        print(f'platform-watchdog: {name}: {result}', file=sys.stderr, flush=True)
    return actions


def write_atomic(path, document, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(document, indent=2) + '\n')
    os.chmod(temp, mode)
    temp.replace(path)


def load_state():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def main(dry_run=False, now=None, collector=collect, restart=systemctl_restart, sampler=resources):
    now = time.time() if now is None else now
    state = load_state()
    data = None
    try:
        data = collector()
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        # Never remediate on missing data; just say so.
        status = {'version': 1, 'updated': now, 'healthy': False, 'hosts': [],
                  'management_api': {'reachable': False}, 'system_vms': [], 'capacity': {
                      'cpu_allocated_pct': 0.0, 'memory_allocated_pct': 0.0, 'local_storage_used_pct': None,
                      'cpu_threshold_pct': 0.0, 'memory_threshold_pct': 0.0},
                  'issues': [f'CloudStack database unreadable: {error}'],
                  'actions': list(state.get('actions', []))[-MAX_ACTIONS:]}
        steps, state = [], state
    else:
        status, state = evaluate(data, state, now)
        steps = plan(data, state, now)
    try:  # independent of the database: a full disk may be why that one is unreadable
        add_resources(status, sampler(), data['hosts'] if data else [])
    except (OSError, ValueError, KeyError, IndexError) as error:
        print(f'platform-watchdog: resources unreadable: {error}', file=sys.stderr, flush=True)
    try:
        stuck = gpu_issues(now)
        status['issues'] += stuck
        status['healthy'] = status['healthy'] and not stuck
    except (OSError, sqlite3.Error, TypeError) as error:
        print(f'platform-watchdog: GPU journal unreadable: {error}', file=sys.stderr, flush=True)
    try:
        overdue = backup_issues(now)
    except (OSError, ValueError, KeyError, TypeError) as error:
        overdue = [f'Backup schedule unreadable: {type(error).__name__}']  # not silent: a backup may be missing
    status['issues'] += overdue
    status['healthy'] = status['healthy'] and not overdue
    if dry_run:
        print(json.dumps({'status': status, 'planned_actions': [{'action': a, 'detail': d} for a, d in steps]},
                         indent=2))
        return status
    state['actions'] = (state.get('actions', []) + execute(steps, state, now, restart))[-MAX_ACTIONS:]
    status['actions'] = state['actions']
    write_atomic(STATE, state, 0o600)
    write_atomic(STATUS, status, 0o644)
    return status


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='Print status and planned actions; change nothing')
    main(parser.parse_args().dry_run)

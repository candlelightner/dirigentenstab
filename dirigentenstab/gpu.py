"""GPU policy semantics and the private, backend-only host-controller transport."""
import asyncio
from contextvars import ContextVar
import hashlib
import json
import re
import socket
import struct
from .diagnostics import OperationError
from .cloud import CloudError
from .limits import gpu_count

GPU_CONTEXT = ContextVar('gpu_context', default=None)
GPU_COMMANDS = frozenset({'deployVirtualMachine', 'startVirtualMachine', 'stopVirtualMachine',
                         'rebootVirtualMachine', 'destroyVirtualMachine', 'recoverVirtualMachine',
                         'restoreVirtualMachine', 'scaleVirtualMachine', 'changeServiceForVirtualMachine'})
UNFINISHED = ('preparing', 'dispatching', 'reconciliation')  # Each blocks new GPU work and `dirigentenstab update`.
FLAGS = ('release_on_stop', 'reconfigure_unused', 'subgroup_requests')
FLAG_LABELS = {'release_on_stop': 'Release GPU when its VM stops', 'reconfigure_unused': 'May switch unused GPU sizes',
               'subgroup_requests': 'GPU capacity requests'}

PASSTHROUGH = 'passthrough'
PASSTHROUGH_PROFILE = {'id': PASSTHROUGH, 'name': 'Whole GPU (passthrough)'}  # As a permission in GPU policies.


def is_passthrough(offering):
    """Whether this compute offering certainly gives a VM whole physical GPUs, which needs no preparation here.

    CloudStack (4.21 and later) describes a whole card as one more vGPU profile of that card. No response field marks it;
    CloudStack's own discovery and KVM agent recognise it by exactly this name, which is unique per card.
    """
    return bool(gpu_count(offering) and offering.get('gpucardid') and offering.get('vgpuprofileid')
                and offering.get('vgpuprofilename') == PASSTHROUGH)


def pci_address(value):
    """CloudStack leaves out PCI domain 0: '07:00.0' is '0000:07:00.0'."""
    return value if value.count(':') == 2 else '0000:' + value


def whole_cards(devices):
    """Physical cards in a listGpuDevices answer. SR-IOV functions are PCI devices too, but carry their own profile."""
    return [d for d in devices if d.get('gpudevicetype') != 'MDEV' and d.get('vgpuprofilename') == PASSTHROUGH
            and d.get('busaddress')]


def validate_policy(value, available):
    if set(value) != {'profiles', 'max_allocations', *FLAGS}:
        raise ValueError('Specify every GPU policy permission explicitly')
    if (not isinstance(value['profiles'], list) or not set(value['profiles']) <= set(available)
            or type(value['max_allocations']) is not int or value['max_allocations'] < -1
            or any(type(value[flag]) is not bool for flag in FLAGS)):
        raise ValueError('Invalid GPU policy permissions or native quota')
    return value


def effective_policy(chain, policies):
    """Every ancestor is authoritative; missing documents and missing fields deny access."""
    effective = {'profiles': None, 'max_allocations': -1, **{flag: True for flag in FLAGS}}
    for domain in chain:
        policy = policies.get(domain['id'], {})
        profiles = set(policy.get('profiles', []))
        effective['profiles'] = profiles if effective['profiles'] is None else effective['profiles'] & profiles
        maximum = policy.get('max_allocations', 0)
        if maximum >= 0:
            effective['max_allocations'] = maximum if effective['max_allocations'] < 0 else min(effective['max_allocations'], maximum)
        for flag in FLAGS:
            effective[flag] &= policy.get(flag) is True
    if not chain:
        return {'profiles': set(), 'max_allocations': 0, **{flag: False for flag in FLAGS}}
    return effective


def narrows(policy, parent):
    return (set(policy['profiles']) <= parent['profiles'] and
            all(not policy[flag] or parent[flag] for flag in FLAGS) and
            (parent['max_allocations'] < 0 or 0 <= policy['max_allocations'] <= parent['max_allocations']))


def policy_gain(old, new, names):
    """What `new` allows beyond `old`: profile names, a larger max (-1 = unlimited) and newly enabled flags."""
    before, after = old['max_allocations'], new['max_allocations']
    return {'profiles': sorted(names.get(p, p) for p in set(new['profiles']) - set(old['profiles'])),
            'max': [before, after] if before != -1 and (after == -1 or after > before) else None,
            'flags': [flag for flag in FLAGS if new[flag] and not old[flag]]}


def describe_plan(plan):
    """Plain-text lines for the ancestors a policy change widens and the policies that become more effective."""
    def line(item):
        parts = ['allow ' + ', '.join(item['profiles'])] if item['profiles'] else []
        parts += [f"max {item['max'][0]} to {item['max'][1]}"] if item['max'] else []
        parts += [f"enable \"{FLAG_LABELS[flag]}\"" for flag in item['flags']]
        return f"{item['name']}: " + '; '.join(parts)
    return ([line(item) for item in plan['changes']]
            + ['Also becomes more effective for ' + line(item) for item in plan['activated']])


def overview(data, vms, agents, owners):
    """The Resources card from a helper status. `vms` (id: name) and `agents` hold only what the viewer may see:
    any other holder stays unnamed. `owners` maps a VM to its agent. An older helper sends no `gpus` and no `cards`."""
    devices = {d['busaddress']: d for d in data['devices']}
    pools = {p['uuid']: p['domain_id'] for p in data['pools']}
    by_domain = {a['domain_id']: a['name'] for a in agents.values()}
    sizes = {p['name']: p.get('memory') for p in data['profiles']}

    def agent_name(agent_id):
        return agents[agent_id]['name'] if agent_id in agents else None

    def entry(identifier, profile, memory, device=None):
        device = device or devices.get(identifier, {})
        vm = device.get('virtualmachineid')
        if vm or device.get('state') == 'Allocated':
            state, agent = 'in use', agent_name(owners.get(vm))
        elif device.get('state') == 'Free' and device.get('managedstate') in {None, 'Managed'}:
            state, agent = 'free', by_domain.get(pools.get(identifier))
        else:
            state, agent = 'reserved', None
        return {'profile': profile, 'memory': memory, 'state': state, 'vm': vms.get(vm), 'agent': agent}

    def block(name, address, managed, memory, slices, whole=False):
        short = re.search(r'\[(.+)\]', name or '')  # 'NVIDIA Corporation GP102GL [Tesla P40]'
        return {'name': short[1] if short else name or 'GPU', 'address': address, 'managed': managed, 'memory': memory, 'slices': slices,
                'whole': whole, 'used': sum(s['memory'] or 0 for s in slices if s['state'] == 'in use')}

    gpus = [block(g.get('name'), g['address'].removeprefix('0000:'), g['managed'], g['memory'],
                  [entry(s['uuid'], s['profile'], s['memory']) for s in sorted(g['slices'], key=lambda s: s['uuid'])])
            for g in data.get('gpus', [])]
    cards = whole_cards(data.get('cards', []))
    hosts = {c.get('hostname') for c in cards}
    for card in cards:
        address = pci_address(card['busaddress']).removeprefix('0000:')
        used = card.get('virtualmachineid') or card.get('state') == 'Allocated'
        listed = next((n for n, g in enumerate(gpus) if g['address'] == address), None)
        # Without a VM of its own, a card that can be or is split shows its slices instead.
        if not used and (listed is not None or card.get('gpudevicetype') == 'VGPUOnly'):
            continue
        item = entry(None, 'Whole GPU', None, card)
        if card.get('state') == 'Error':  # CloudStack's discovery did not find it any more.
            item |= {'state': 'missing on the host'}
        shown = block(card.get('gpucardname'), address, True, None, [item], whole=True)
        if len(hosts) > 1:
            shown['address'] = f"{card.get('hostname')} {address}"
        if listed is None:
            gpus.append(shown)
        else:
            shown['slices'] += gpus[listed]['slices']
            gpus[listed] = shown
    gpus.sort(key=lambda g: pci_address(g['address']))
    placed = {s['uuid'] for g in data.get('gpus', []) for s in g['slices']}
    rest = {}  # An older helper, or slices CloudStack lists that no GPU of the host has.
    for identifier, device in sorted(devices.items()):
        if identifier not in placed:
            key = str(device.get('parentgpudeviceid') or device.get('gpucardid') or '')
            rest.setdefault(key, []).append((identifier, device))
    for _, items in sorted(rest.items()):
        slices = [entry(i, d.get('vgpuprofilename') or 'GPU slice', sizes.get(d.get('vgpuprofilename'))) for i, d in items]
        if 'gpus' in data:  # The host was read and does not have them, so they cannot be used.
            slices = [s if s['state'] == 'in use' else s | {'state': 'missing on the host', 'agent': None} for s in slices]
        gpus.append(block(items[0][1].get('gpucardname'), None, True, None, slices))
    operations = [{'id': o['id'], 'phase': o['phase'], 'updated': o['updated'], 'command': o.get('command'),
                   'vm': vms.get(o.get('vm_id')) or (o.get('vm_name') if o.get('agent_id') in agents else None),
                   'agent': agent_name(o.get('agent_id'))} for o in data['operations'] if o['phase'] in UNFINISHED]
    return {'gpus': gpus, 'operations': operations, 'outdated': 'gpus' not in data}


async def helper_call(settings, action, **payload):
    path = getattr(settings, 'gpu_helper_socket', '')
    if not path:
        raise PermissionError('Host GPU preparation requires the platform GPU controller and an explicit operator policy')
    request = {'action': action, **payload}
    data = json.dumps(request).encode() + b'\n'
    if len(data) > 65536:
        raise ValueError('GPU request exceeds its size limit')
    try:
        async with asyncio.timeout(720):
            reader, writer = await asyncio.open_unix_connection(path, limit=1048576)
            try:
                peer = struct.unpack('3i', writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
                if peer != 0:
                    raise PermissionError('GPU controller peer is not the trusted root service')
                writer.write(data)
                await writer.drain()
                result = json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()
    except PermissionError:
        raise
    except (OSError, TimeoutError, ValueError):
        raise RuntimeError('GPU controller unavailable or operation interrupted; inspect its durable operation before retrying') from None
    if result.get('error'):
        if result.get('reconciliation'):
            raise OperationError('gpu', result['error'], (payload.get('context') or {}).get('run_id', 'gpu'),
                                 reconciliation=True)
        if result.get('cloudstack'):
            raise CloudError(result['error'], rejected=result.get('rejected') is True,
                             operation_id=result.get('operation_id'), public_detail=result.get('public_detail'))
        raise PermissionError(result['error']) if result.get('denied') else RuntimeError(result['error'])
    return result['result']


def operation_id(context):
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()[:32]

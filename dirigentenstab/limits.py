"""GPU and host memory preflight checks; CloudStack retains atomic quota accounting and permissions. Also the hub's
own run slots."""
import asyncio
from collections import deque
from contextlib import suppress
import logging
import time

from .cloud import CloudError

logger = logging.getLogger(__name__)

APP_ROOT_AGENT = '00000000000000000000000000000001'
GLOBAL_ADMIN_AGENT = '00000000000000000000000000000002'
VM_POLICY_COMMANDS = frozenset({'deployVirtualMachine', 'startVirtualMachine', 'rebootVirtualMachine', 'scaleVirtualMachine',
                                'restoreVirtualMachine', 'recoverVirtualMachine', 'changeServiceForVirtualMachine'})
# Commands that can occupy more host memory. Reboot and restoreVirtualMachine keep a VM's power state,
# recoverVirtualMachine leaves it stopped, and an offering change needs a stopped VM.
DEPLOY_COMMANDS = frozenset({'deployVirtualMachine', 'deployVnfAppliance', 'createVMFromBackup'})
HOST_MEMORY_COMMANDS = DEPLOY_COMMANDS | {'startVirtualMachine', 'scaleVirtualMachine', 'revertToVMSnapshot'}

RUN_SLOTS = (1, 32, 4)  # min, max, default: runs that may use their model at the same time
GUEST_COMMANDS_PER_SLOT = 4  # a run waiting for a guest command holds no slot, so more commands than runs can be active


def run_slots(store):
    row = store.one("SELECT value FROM platform_settings WHERE name='run_slots'")
    return int(row['value']) if row else RUN_SLOTS[2]


class Slots:
    """A semaphore served strictly in order whose limit can change while others wait."""

    def __init__(self, limit):
        self.limit, self.used, self._waiting = limit, 0, deque()

    def locked(self):
        return self.used >= self.limit

    def resize(self, limit):
        """A lower limit takes nothing away: slots are not given out again until enough have come back."""
        self.limit = limit
        self._grant()

    def _grant(self):
        while self._waiting and self.used < self.limit:
            place = self._waiting.popleft()
            if not place.done():
                self.used += 1
                place.set_result(None)

    async def acquire(self):
        place = asyncio.get_running_loop().create_future()
        self._waiting.append(place)
        self._grant()
        try:
            await place
        except asyncio.CancelledError:
            if place.cancelled():
                with suppress(ValueError):
                    self._waiting.remove(place)
            else:  # stopped in the moment the slot was given
                self.release()
            raise

    def release(self):
        self.used -= 1
        self._grant()

    async def __aenter__(self):
        await self.acquire()

    async def __aexit__(self, *exc):
        self.release()


class RunSlot:
    """The slot of one run. Taking it twice or giving it back twice changes nothing, so any wait may give it back."""

    def __init__(self, slots):
        self.slots, self.held = slots, False

    async def take(self):
        if not self.held:
            await self.slots.acquire()
            self.held = True

    def release(self):
        if self.held:
            self.held = False
            self.slots.release()


def gpu_count(offering):
    details = offering.get('details') or {}
    if not isinstance(details, dict):
        raise PermissionError('Cannot establish the GPU requirements of this compute offering')
    legacy = any(str(key).lower() in {'pcidevice', 'vgputype'} for key in details)
    indicated = legacy or any(offering.get(key) for key in ('vgpuprofileid', 'gpucardid', 'gpuenabled'))
    try:
        count = int(offering.get('gpucount') or 0)
    except (ValueError, TypeError):
        raise PermissionError('Cannot establish the GPU count of this compute offering') from None
    if count < 0 or (indicated and count == 0):
        # Legacy pciDevice/vgpuType offerings do not enter CloudStack's native GPU resource counter.
        raise PermissionError('GPU offerings require a positive native GPU count; use a vGPU-profile offering')
    return count


def _one(response, key, object_id):
    return next((value for value in response.get(key, []) if value.get('id') == object_id), None)


async def ancestor_domains(read, domain_id, last):
    """A domain and its ancestors, up to the first for which `last(domain)` holds, as CloudStack links them now.

    `read(domain_id)` returns one domain or None. Any level that cannot be verified refuses the whole walk.
    """
    chain, seen = [], set()
    while domain_id:
        if domain_id in seen or len(seen) >= 64:
            raise PermissionError('Cannot verify CloudStack ancestor domains')
        seen.add(domain_id)
        domain = await read(domain_id)
        if not domain:
            break
        if type(domain.get('level')) is not int or domain['level'] < 0:
            raise PermissionError('CloudStack ancestor domain depth is unavailable')
        if chain and domain['level'] != chain[-1]['level'] - 1:
            raise PermissionError('CloudStack ancestor domain levels are inconsistent')
        chain.append(domain)
        if last(domain):
            return chain
        domain_id = domain.get('parentdomainid')
    raise PermissionError('Cannot verify every ancestor domain')


async def verified_ancestors(service, agent, domain_id, read, last):
    """`ancestor_domains` with an identity that may see them; `read(cloud, domain_id)` asks as that identity.

    The Main Agent reads what CloudStack shows it, its own subtree. Everything else is read by Global Admin.
    This only verifies ancestry; execution uses the acting agent's keys.
    """
    main = service.store.one('SELECT * FROM agents WHERE id=?', (APP_ROOT_AGENT,)) if agent['id'] != GLOBAL_ADMIN_AGENT else None
    cloud = first = None
    if main and main['enabled']:
        cloud = await service.cloud_client(main)
        try:
            first = await read(cloud, domain_id)
        except CloudError as exc:
            if not exc.rejected:  # an outage does not say where the domain is
                raise
    if not first:
        try:
            cloud = await service.cloud_client(await service.agent(GLOBAL_ADMIN_AGENT))
        except PermissionError:
            revoked = service.store.one('SELECT 1 FROM agents WHERE id=?', (GLOBAL_ADMIN_AGENT,))
            raise PermissionError('Cannot verify every ancestor: this domain is outside the Main Agent\'s domain, which needs '
                                  'Global Admin, and Global Admin ' + (
                                      'was revoked, which is final: it cannot be set up again' if revoked else
                                      'is not set up. The owner sets it up with '
                                      '"sudo .venv/bin/python scripts/admin.py provision-global-admin"')) from None

    async def ask(identifier):
        return first if first and identifier == domain_id else await read(cloud, identifier)
    chain = await ancestor_domains(ask, domain_id, last)
    # Global Admin never stands in for a Main Agent that was revoked or lost its access.
    if main and not first and any(domain['id'] == main['domain_id'] for domain in chain):
        raise PermissionError('Cannot verify every ancestor: the Main Agent cannot read its own domain')
    return chain


async def _domain_chain(service, domain_id, agent):
    async def read(cloud, identifier):  # never a remembered answer: it carries the quota in use
        return _one(await cloud.raw('listDomains', {'id': identifier, 'listall': True}), 'domain', identifier)
    # Native ROOT is always unlimited and rejects updateResourceLimit. App /Agents is level one.
    return await verified_ancestors(service, agent, domain_id, read, lambda domain: domain['level'] in {0, 1})


async def check_vm_policy(service, agent, params, *, command='deployVirtualMachine'):
    if command not in VM_POLICY_COMMANDS:
        raise ValueError('Unsupported VM policy operation')
    cloud = await service.cloud_client(agent)
    vm = None
    target_domain = params.get('domainid') or agent['domain_id']
    if command != 'deployVirtualMachine':
        vm_id = params.get('id')
        vm = _one(await cloud.raw('listVirtualMachines', {'id': vm_id, 'listall': True}), 'virtualmachine', vm_id)
        if not vm:
            raise PermissionError('VM is unavailable to this agent')
        target_domain = vm.get('domainid')
        if not target_domain:
            raise PermissionError('Cannot establish the VM owner domain')
    offering_id = params.get('serviceofferingid') or (vm or {}).get('serviceofferingid')
    if not offering_id:
        raise ValueError('An explicit compute offering is required')
    offering = _one(await cloud.raw('listServiceOfferings', {'id': offering_id}), 'serviceoffering', offering_id)
    if not offering:
        raise PermissionError('Compute offering is unavailable to this agent or domain')
    units = gpu_count(offering)
    restriction = offering.get('domainid') or []
    if isinstance(restriction, str):
        restriction = [value.strip() for value in restriction.split(',') if value.strip()]
    if not isinstance(restriction, list) or not all(isinstance(value, str) for value in restriction):
        raise PermissionError('Cannot verify compute offering domain restrictions')
    if not units and not restriction:
        return
    # Verify caller visibility before the trusted reader accesses ancestor-only information.
    if not _one(await cloud.raw('listDomains', {'id': target_domain, 'listall': True}), 'domain', target_domain):
        raise PermissionError('VM owner domain is outside this agent’s scope')
    chain = await _domain_chain(service, target_domain, agent)
    if restriction and not set(restriction).intersection(domain['id'] for domain in chain):
        raise PermissionError('Compute offering is restricted to another CloudStack domain')
    if not units:
        return
    delta = units
    if vm and command in {'startVirtualMachine', 'rebootVirtualMachine', 'restoreVirtualMachine', 'scaleVirtualMachine', 'changeServiceForVirtualMachine'}:
        previous_id = vm.get('serviceofferingid')
        previous = offering if previous_id == offering_id else _one(
            await cloud.raw('listServiceOfferings', {'id': previous_id}), 'serviceoffering', previous_id)
        if not previous:
            raise PermissionError('Cannot establish current VM GPU allocation')
        delta = max(0, units - gpu_count(previous))
    for domain in chain:
        if int(domain['level']) == 0:
            continue
        raw_limit = domain.get('gpulimit')
        try:
            limit = -1 if str(raw_limit).lower() == 'unlimited' else int(raw_limit)
            used = int(domain['gputotal'])
        except (KeyError, ValueError, TypeError):
            raise PermissionError('Cannot verify every ancestor GPU quota') from None
        if limit < -1 or used < 0:
            raise PermissionError('CloudStack returned an invalid GPU quota')
        if limit == 0 or limit >= 0 and used + delta > limit:
            raise PermissionError(f"GPU quota exceeded in ancestor domain {domain['id']}: "
                                  f'limit={limit}, used={used}, additional={delta}')


async def _memory_needed(call, command, params):
    """(VM or None, additional host memory in MB; 0 for none, None when unknown)."""
    vm = None

    async def find(api, key, field, object_id):
        return _one(await call(api, {key: object_id, 'listall': True}), field, object_id) if object_id else None

    try:
        if command in DEPLOY_COMMANDS:
            if str(params.get('startvm', True)).lower() == 'false':
                return None, 0
        elif command == 'revertToVMSnapshot':
            snapshot = await find('listVMSnapshot', 'vmsnapshotid', 'vmSnapshot', params.get('vmsnapshotid'))
            if snapshot and snapshot.get('type') == 'Disk':
                return None, 0
            vm = await find('listVirtualMachines', 'id', 'virtualmachine', (snapshot or {}).get('virtualmachineid'))
        else:
            vm = await find('listVirtualMachines', 'id', 'virtualmachine', params.get('id'))
        if command in {'startVirtualMachine', 'revertToVMSnapshot'}:
            if vm and vm.get('state') in {'Running', 'Starting'}:
                return vm, 0
            return vm, int(vm['memory']) if vm and vm.get('memory') else None
        if command == 'scaleVirtualMachine' and vm and vm.get('state') != 'Running':
            return vm, 0
        # A custom offering takes the size from the request.
        memory = next((value for key, value in params.items()
                       if key.startswith('details[') and key.endswith('.memory')), None)
        if memory is None and (offering_id := params.get('serviceofferingid')):
            offering = _one(await call('listServiceOfferings', {'id': offering_id}), 'serviceoffering', offering_id)
            memory = (offering or {}).get('memory')
        if memory is None:
            return vm, None
        if command == 'scaleVirtualMachine':
            return vm, max(0, int(memory) - int(vm['memory'])) if vm and vm.get('memory') else None
        return vm, int(memory)
    except (CloudError, ValueError, TypeError):
        return vm, None


async def check_host_memory(service, call, command, params):
    """Refuse, before anything is sent, a VM operation for which this host lacks memory.

    `call` reads CloudStack as the caller. A missing or old watchdog status never blocks: it only warns.
    """
    if command not in HOST_MEMORY_COMMANDS or not isinstance(params, dict):
        return
    status = service.platform_status()
    try:
        if status['stale']:
            raise ValueError
        resources = status['resources']
        available = int(resources['memory']['available_mb'])
        minimum = int(resources['memory']['min_available_mb'])
        local_ids, only_local = list(resources['local_host_ids']), resources['only_local_host'] is True
        updated = float(status['updated'])
    except (KeyError, TypeError, ValueError):
        logger.warning('Host memory not checked for %s: the platform watchdog status is missing or old', command)
        return
    vm, needed = await _memory_needed(call, command, params)
    target = params.get('hostid') or (vm or {}).get('hostid')
    # With several hosts the local values say nothing about where the others would put the VM.
    if needed == 0 or not (target in local_ids if target else only_local):
        return
    # Operations admitted since the watchdog measured are not in its value yet.
    admitted = [(at, size) for at, size in service.memory_admitted if at >= updated]
    pending = sum(size for _, size in admitted)
    if available - pending - (needed or 0) < minimum:
        raise PermissionError(
            f'Host memory is low: {available / 1024:.1f} GB available'
            + (f', {pending / 1024:.1f} GB of it taken by operations just started' if pending else '')
            + (f', this VM needs {needed / 1024:.1f} GB more' if needed else '')
            + f', and the limit is to keep {minimum / 1024:.1f} GB available. Nothing was sent to CloudStack. '
              'Stop or delete a VM or choose a smaller offering, then retry.')
    service.memory_admitted = [*admitted, (time.time(), needed or 0)]

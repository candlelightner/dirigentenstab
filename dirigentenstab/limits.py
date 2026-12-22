"""GPU preflight checks; CloudStack retains atomic quota accounting and permissions. Also the hub's own run slots."""
import asyncio
from collections import deque
from contextlib import suppress

APP_ROOT_AGENT = '00000000000000000000000000000001'
GLOBAL_ADMIN_AGENT = '00000000000000000000000000000002'
VM_POLICY_COMMANDS = frozenset({'deployVirtualMachine', 'startVirtualMachine', 'rebootVirtualMachine', 'scaleVirtualMachine',
                                'restoreVirtualMachine', 'recoverVirtualMachine', 'changeServiceForVirtualMachine'})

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


def ancestry_reader_id(service, agent):
    root_id = APP_ROOT_AGENT
    if agent['id'] == GLOBAL_ADMIN_AGENT:
        root_id = GLOBAL_ADMIN_AGENT
    elif hasattr(service, 'store'):
        member = agent['id']
        seen = set()
        while member not in seen:
            seen.add(member)
            op = service.store.one('SELECT parent_id FROM provisioning WHERE id=?', (member,))
            if not op or not op['parent_id']:
                break
            member = op['parent_id']
            if member in {APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT}:
                root_id = member
                break
    return root_id


async def _domain_chain(service, domain_id, agent):
    root = await service.agent(ancestry_reader_id(service, agent))
    reader = await service.cloud_client(root)
    chain, seen = [], set()
    while domain_id:
        if domain_id in seen or len(seen) >= 64:
            raise PermissionError('Cannot verify CloudStack ancestor domains')
        seen.add(domain_id)
        domain = _one(await reader.raw('listDomains', {'id': domain_id, 'listall': True}), 'domain', domain_id)
        if not domain:
            raise PermissionError('Cannot verify every ancestor GPU quota')
        try:
            level = int(domain['level'])
        except (KeyError, ValueError, TypeError):
            raise PermissionError('CloudStack domain depth is unavailable') from None
        if chain and level != int(chain[-1]['level']) - 1:
            raise PermissionError('CloudStack ancestor domain levels are inconsistent')
        chain.append(domain)
        # Native ROOT is always unlimited and rejects updateResourceLimit. App /Agents is level one.
        if level in {0, 1}:
            return chain
        domain_id = domain.get('parentdomainid')
    raise PermissionError('Cannot verify every ancestor GPU quota')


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

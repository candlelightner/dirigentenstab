import asyncio
import base64
from datetime import datetime
from http.cookiejar import CookieJar, DefaultCookiePolicy
import hashlib
import ipaddress
import json
import logging
from pathlib import Path
import re
import shlex
import time
import uuid
from types import SimpleNamespace
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from urllib.parse import quote, quote_plus, urlparse

import httpx

from .cloud import Cloud, CloudError, NAME, error_detail, redact, validate, wait_for_job, job_status
from .headers import APP_VERSION, validate_headers
from .settings import endpoint, dashboard_endpoint
from .diagnostics import OperationError
from .hierarchy import validate_child
from . import shell_image
from .shell_tunnel import SHELL_TUNNEL_PORT, ShellTunnel
from .limits import (APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT, RUN_SLOTS, VM_POLICY_COMMANDS, ancestor_domains, check_host_memory, check_vm_policy,
                     gpu_count, run_slots)
from .auth import NATIVE_POLL_SECONDS
from .gpu import (FLAGS, GPU_COMMANDS, GPU_CONTEXT, effective_policy, helper_call, is_passthrough, overview, policy_gain,
                  validate_policy, whole_cards)
from .gpu_control import Controller
from . import platform_status

_UNSET = object()


def _deploy_inflight(service, op_id):
    return op_id in getattr(service, '_inflight_deploys', ()) or bool(
        service.store.one('SELECT 1 FROM inflight_deploys WHERE id=? AND expires>?', (op_id, time.time())))
SECRET_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63}')
MCP_PLACEHOLDER = re.compile(r'\{\{mcp_(key|url|hosts)\}\}')
SECRET_PLACEHOLDER = re.compile(r'\{\{secret:([A-Za-z_][A-Za-z0-9_]{0,63})\}\}')
SHELL_IMAGE, SHELL_NETWORK, SHELL_ENV_DIR = 'dirigentenstab-shell:latest', 'dirigentenstab-shells', '/var/lib/dirigentenstab-shells'
SHELL_HOST_OWNERS = (APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT)  # a lower agent must not redirect other agents' keys into a VM it controls
SHELL_TAG = 'dirigentenstab-agent-shell-host'
SHELL_BUILD_SECONDS, SHELL_ERROR_CHARS = 900, 600
SHELL_AGENT = re.compile(r'[A-Za-z0-9_-]{1,64}')
SHELL_HOMES, SHELL_LOGINS_VOLUME, SHELL_HOME_UID = f'{SHELL_ENV_DIR}/homes', 'ws-logins', 1000
SHELL_HOME_DIR = '.dshome'  # the bind source lives inside the filesystem: unmounted image -> missing source -> container will not start
SHELL_RESERVED = re.compile(r'DIRIGENTENSTAB_.*|LD_.*|LC_.*|PATH|HOME|USER|LOGNAME|SHELL|PWD|OLDPWD|HOSTNAME|TERM|LANG|IFS|ENV|BASH_ENV|PS[0-9]|PROMPT_COMMAND')
SHELL_HOME_GIB = (1, 50, 5)  # min, max, default
BUILTIN_SKILL_ERROR = 'Built-in skills are managed by Dirigentenstab and updated automatically; create a new skill to customize.'
DEFAULT_PROVIDER_TIMEOUT, PROVIDER_TIMEOUT_RANGE = 60, (10, 1800)


def provider_timeout(provider):
    value = provider.get('timeout_seconds') if isinstance(provider, dict) else None
    return value if type(value) is int and PROVIDER_TIMEOUT_RANGE[0] <= value <= PROVIDER_TIMEOUT_RANGE[1] else DEFAULT_PROVIDER_TIMEOUT


_CONFIGURING = ContextVar('configuring_agents', default=frozenset())
# Set for agent runs only: people, approvals and the MCP export always ask CloudStack itself.
SHARE_DOMAIN_READS = ContextVar('share_domain_reads', default=False)
DOMAIN_READ_SECONDS = 5
GPU_STATUS_SECONDS = 15  # for the Resources card; a GPU operation itself may take minutes
READ_COMMANDS = ('list', 'get')  # not queryAsyncJobResult: it can report that a domain change is done
DEFAULT_SUMMARY_PROMPT = 'Summarize the user request into a concise 3-6 word conversation title. Return only the title text without quotes or punctuation.'
DEFAULT_INSTRUCTIONS = '''\
## Role & Method
- Only the human owner assigns work. Parents configure children (settings, prompts, tools) but never assign them tasks.
- You manage your CloudStack domain and account directly with your own identity; never delegate tasks to other agents.
- Inspect live state and check `get_skill` for relevant procedures before acting.
- Take the smallest verified step, reuse results you already have, and fold queued mid-run owner messages into your remaining work.
- After context compaction, re-list live IDs before mutating; after interruption or a lost response, call `execution_state` and inspect live state first.

## CloudStack Footguns
- `zoneid` is required (`listZones` or context `cloudstack.zones`); omit `networkids` in Basic zones.
- `listTemplates` uses `templatefilter='executable'`; `createTags` uses `tags[0].key`/`tags[0].value` and boolean `listall`.
- Root disk must fit the template; fixed offerings ignore `rootdisksize`.
- Respect the 85% allocation threshold (`listCapacity`); stopped VMs count toward capacity for `capacity.skipcounting.hours` (default 3600 s).
- Call `platform_status` on placement, capacity, or host errors before retrying.

## Guests, Escalations & Retries
- Verify the VM is Running and enrolled before `run_vm_command`.
- Batch dependent commands with `&&`; `run_vm_command` caps at 600 s, so background longer jobs (`nohup ... > log 2>&1 &`) with an exit marker and poll.
- On an actual denial, check open escalations in `execution_state`, file `request_escalation` with exact params, keep working on unblocked tasks, and call `pause_work` only if blocked.
- Stop retrying after 2 identical failures without new evidence (excluding bounded readiness polling).

## Safety, Verification & Reporting
- Confirm destructive or irreversible actions unless explicitly requested; never touch resources you did not create unprompted.
- Cite exact live IDs and verification checks (never fabricate list output).
- Answer read-only questions directly with no boilerplate.
- Only when you mutated resources or an outcome is uncertain, end with Changed, Verified, Open/Uncertain, and Owner Questions (with recommendations).
'''
GLOBAL_ADMIN_INSTRUCTIONS = 'Manage CloudStack globally using your own native root administrator identity.\n\n' + DEFAULT_INSTRUCTIONS


def first(response, key):
    value = response.get(key)
    if isinstance(value, list):
        value = value[0] if value else None
    if not value:
        raise CloudError(f'CloudStack did not return {key}')
    return value


def is_workspace(cs_vm):
    """A CloudStack VM is an agent workspace when tagged `dirigentenstab-workspace` or run by the External hypervisor."""
    return cs_vm.get('hypervisor') == 'External' or any(t.get('key') == 'dirigentenstab-workspace' for t in cs_vm.get('tags') or [])


def merge_activity(events, audits, limit, redact=lambda value: value):
    rows = []
    for event in events:
        try:
            when = datetime.strptime(event['created'], '%Y-%m-%dT%H:%M:%S%z').timestamp()
        except (KeyError, TypeError, ValueError):
            when = 0
        rows.append({'time': when, 'source': 'CloudStack', 'level': event.get('level', ''),
                     'text': redact(' · '.join(str(event[key]) for key in ('type', 'username', 'description', 'state')
                                               if event.get(key)))})
    for row in audits:
        rows.append({'time': row['created'], 'source': 'Hub', 'level': row['status'],
                     'text': redact(f"{row['operation']} {row['actor']} -> {row['target']}" if row['target']
                                    else f"{row['operation']} {row['actor']}")})
    rows.sort(key=lambda row: row['time'], reverse=True)
    return rows[:limit], len(rows) > limit


async def require_key_pairs(call):
    """Ask CloudStack for the native key-pair API itself (new in 4.23) instead of guessing from a version number."""
    missing = {'registerUserKeys', 'listUserKeys', 'deleteUserKeys'} - {
        api.get('name') for api in (await call('listApis')).get('api', [])}
    if missing:
        raise RuntimeError('CloudStack lacks the native key-pair API (CloudStack 4.23 or later) or this account may not '
                           'use it: missing ' + ', '.join(sorted(missing)) + '; no identities were created')


class Service:
    def __init__(self, store, settings):
        self.store, self.settings = store, settings
        self._clients = {}
        self._human_http = None
        self._provision_lock = asyncio.Lock()
        self._deploy_locks = {}
        self._inflight_deploys = set()
        self._shell_locks = {}
        self.shell_tunnel = ShellTunnel(self)
        self._secrets = set()
        self._terminal_sessions = {}
        self._visible_domains = {}
        self._domain_reads = {}
        self._escalation_lists = {}
        self.push_wake = asyncio.Event()
        self.gpu_local = False
        self.memory_admitted = []  # (time, MB) of VM operations admitted by check_host_memory
        self.gpu_deployment_id = None
        for row in store.all('SELECT credentials FROM agents UNION ALL SELECT credentials FROM legacy_agent_credentials'):
            self._remember(store.open(row['credentials']))
        for row in store.all('SELECT previous,replacement FROM credential_rotations'):
            for field in ('previous', 'replacement'):
                if row[field]:
                    for pair in self._pairs(store.open(row[field])):
                        self._remember(pair)
        for row in store.all('SELECT api_key FROM providers'):
            self._remember(store.open(row['api_key']))
        for row in store.all('SELECT token FROM mcp_servers'):
            token = store.open(row['token'])
            self._remember(token)
            if token:
                self._remember('Bearer ' + token)
        for row in store.all('SELECT value FROM secrets'):
            self._remember_secret(store.open(row['value']))
        for row in store.all('SELECT sealed FROM mcp_export_keys WHERE sealed IS NOT NULL'):
            self._remember_secret(store.open(row['sealed']))
        if hasattr(store, 'one') and store.one('SELECT 1 FROM agents WHERE id=?', (APP_ROOT_AGENT,)):
            self.sync_builtin_skills()

    def _remember_secret(self, value):
        """Scrub a named secret and its base64 and URL-encoded forms from everything shown to models."""
        raw = value.encode()
        for form in (value, base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode(),
                     base64.b64encode(raw).decode().rstrip('='), base64.urlsafe_b64encode(raw).decode().rstrip('='),
                     quote(value, safe=''), quote_plus(value)):
            self._remember(form)

    def _remember(self, value):
        if isinstance(value, str):
            self._secrets.add(value)
        elif isinstance(value, dict):
            for key, item in value.items():
                if key in {'apikey', 'secretkey', 'private_key'}:
                    self._remember(item)

    def redact(self, value):
        return redact(value, tuple(self._secrets))

    @staticmethod
    def _client_key(credentials):
        return hashlib.sha256(json.dumps(credentials, sort_keys=True).encode()).hexdigest()

    def client(self, credentials):
        self._remember(credentials)
        cache_key = self._client_key(credentials)
        if cache_key not in self._clients:
            self._clients[cache_key] = Cloud(self.settings, credentials)
        return self._clients[cache_key]

    async def agent(self, agent_id):
        row = self.store.one('SELECT * FROM agents WHERE id=? AND enabled=1', (agent_id,))
        if not row:
            raise PermissionError('Agent is unavailable')
        return row

    async def cloud_client(self, agent):
        return self.client(self.store.open(agent['credentials']))

    async def domain_tree(self, cloud):
        """Every domain this client's credentials can see, by ID. A run shares one answer for a few seconds.

        CloudStack stays the authority: an answer is only reused for the credentials that asked, errors are never
        kept, and every change starts with forget_domains(), so its checks see the current tree.
        """
        async def read():
            return {d['id']: d for d in (await cloud.raw('listDomains', {'listall': True})).get('domain', []) if d.get('id')}

        if not SHARE_DOMAIN_READS.get():
            return await read()
        now = time.monotonic()
        # Age counts from the question, not the answer. Service.client keeps one client per credential pair.
        self._domain_reads = {c: kept for c, kept in self._domain_reads.items() if now - kept[0] < DOMAIN_READ_SECONDS}
        if cloud not in self._domain_reads:
            task = asyncio.create_task(read())
            self._domain_reads[cloud] = kept = (now, task)

            def finished(done):
                if done.cancelled() or done.exception():
                    if self._domain_reads.get(cloud) is kept:
                        del self._domain_reads[cloud]
            task.add_done_callback(finished)
        # One run that is stopped must not cancel the answer other runs wait for.
        return await asyncio.shield(self._domain_reads[cloud][1])

    async def visible_domain(self, cloud, domain_id):
        """The domain as this client's credentials see it, or None."""
        if SHARE_DOMAIN_READS.get() and (found := (await self.domain_tree(cloud)).get(domain_id)):
            return found
        # Also for a domain missing from the tree: it may be new or beyond CloudStack's page limit.
        result = await cloud.raw('listDomains', {'id': domain_id, 'listall': True})
        return next((d for d in result.get('domain', []) if d.get('id') == domain_id), None)

    def forget_domains(self):
        """Call before the checks of a change and after a change; answers still under way are not reused either."""
        self._domain_reads = {}

    def human_http(self):
        """One client for the calls of all signed-in people. Every request names its own session's cookies; the
        client itself never keeps a cookie, or CloudStack would take one person's request for another's."""
        if self._human_http is None:
            # Idle connections close well before CloudStack drops them (30 s), or a change could be sent into a dead one.
            self._human_http = httpx.AsyncClient(
                timeout=20, follow_redirects=False, cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
                limits=httpx.Limits(keepalive_expiry=5))
        return self._human_http

    async def close(self):
        client, self._human_http = self._human_http, None
        if client:
            await client.aclose()
        await self._close_clients(list(self._clients))

    async def _close_clients(self, keys):
        """Close what these key pairs have open. The clients stay known, so what a late call opens is closed at shutdown."""
        for key in keys:
            if key in self._clients:
                await self._clients[key].close()

    async def human_call(self, identity, command, params=None):
        session = self.store.one('SELECT identity FROM sessions WHERE token_hash=? AND expires>?',
                                 (identity['_session'], time.time()))
        if not session:
            raise PermissionError('Session expired')
        private = self.store.open(session['identity'])
        try:
            response = await self.human_http().post(
                self.settings.cloudstack_url, cookies=private['cookies'],
                data={'command': command, 'response': 'json', 'sessionkey': private['sessionkey'], **(params or {})})
        finally:
            if not command.startswith(READ_COMMANDS):
                self.forget_domains()
        try:
            data = response.json()
            value = next(iter(data.values()))
            if 'errorcode' in value:
                code = int(value['errorcode'])
                if code in {401, 403}:
                    raise PermissionError('CloudStack session no longer authorized')
                detail = self.redact(error_detail(value.get('errortext', ''), params or {},
                                                  [private['sessionkey'], *private['cookies'].values()]))
                raise CloudError(f'CloudStack error {code}: {detail}',
                                 rejected=code in {400, 431, 435, 436, 531, 535}, public_detail=detail)
            if response.status_code >= 500:
                response.raise_for_status()  # outage without a CloudStack error body: transient, not a revocation
            if response.is_error:
                raise PermissionError('CloudStack session no longer authorized')
            return value
        except (ValueError, StopIteration, TypeError):
            if response.status_code >= 500:
                response.raise_for_status()
            raise PermissionError('CloudStack session validation failed') from None

    async def visible_agents(self, identity, *, domains=None):
        """Return enabled agents visible to a signed-in CloudStack administrator."""
        if identity.get('_agent_id') or identity.get('type') not in {1, 2}:
            raise PermissionError('A CloudStack administrator account is required')
        if domains is None:
            domains = (await self.human_call(identity, 'listDomains', {'listall': 'true'})).get('domain', [])
        visible = {domain['id'] for domain in domains}
        agents = self.store.all('SELECT id,name,domain_id,account_id,user_id,provider_id,model,instructions,'
                                'enabled FROM agents')
        main = self.store.one('SELECT id FROM provisioning WHERE id=? AND phase=?', (APP_ROOT_AGENT, 'complete'))
        return [
            a | {'is_main': bool(main and a['id'] == main['id']), 'is_global': a['id'] == GLOBAL_ADMIN_AGENT}
            for a in agents if a['domain_id'] in visible and a['enabled']
            and (a['id'] != GLOBAL_ADMIN_AGENT or identity['type'] == 1)
        ]

    async def revoked_agents(self, identity, *, domains=None):
        """Revoked agents whose conversations this human can still read, with the same owner and domain
        checks as before the revocation. Names only: nothing here touches the agent's credentials."""
        if identity.get('_agent_id') or identity.get('type') not in {1, 2}:
            raise PermissionError('A CloudStack administrator account is required')
        rows = self.store.all('SELECT id,name,domain_id FROM agents WHERE enabled=0 AND EXISTS('
                              'SELECT 1 FROM conversations WHERE agent_id=agents.id AND human_id=?) ORDER BY name,id',
                              (identity['userid'],))
        if not rows:
            return []
        if domains is None:
            domains = (await self.human_call(identity, 'listDomains', {'listall': 'true'})).get('domain', [])
        visible = {domain['id'] for domain in domains}
        return [row for row in rows if row['domain_id'] in visible
                and (row['id'] != GLOBAL_ADMIN_AGENT or identity['type'] == 1)]

    async def hierarchy(self, identity):
        if identity['type'] not in {1, 2}:
            raise PermissionError('A CloudStack administrator account is required')
        domains = (await self.human_call(identity, 'listDomains', {'listall': 'true'})).get('domain', [])
        visible = {domain['id'] for domain in domains}
        agents = await self.visible_agents(identity, domains=domains)
        users = (await self.human_call(identity, 'listUsers', {'listall': 'true'})).get('user', [])
        visible_agents = {a['id'] for a in agents}
        pending = [op for op in self.store.all(
            "SELECT id,parent_id,name,phase FROM provisioning WHERE phase<>'complete'")
            if op['parent_id'] in visible_agents]
        managed_vms = self.store.all(
            'SELECT va.vm_id AS id, va.owner_agent, COALESCE(vd.name, va.vm_id) AS name '
            'FROM vm_access va LEFT JOIN vm_deployments vd ON vd.vm_id = va.vm_id '
            'WHERE va.vm_id NOT LIKE "pending-%"'
        )
        cs_names = {}
        cs_displays = {}
        cs_workspaces = set()
        cs_states = {}
        listed = False
        try:
            cs_vms = (await self.human_call(identity, 'listVirtualMachines', {'listall': 'true'})).get('virtualmachine', [])
            cs_names = {vm['id']: vm.get('name') or vm.get('displayname') for vm in cs_vms if 'id' in vm}
            cs_displays = {vm['id']: vm['displayname'] for vm in cs_vms if 'id' in vm and vm.get('displayname')}
            cs_states = {vm['id']: vm.get('state') for vm in cs_vms if 'id' in vm}
            cs_workspaces = {vm['id'] for vm in cs_vms if 'id' in vm and is_workspace(vm)}
            listed = True
        except Exception:
            pass
        vms = [{'id': row['id'], 'owner_agent': row['owner_agent'],
                'name': cs_names.get(row['id']) or row['name'],
                'displayname': cs_displays.get(row['id']), 'state': cs_states.get(row['id']), 'workspace': row['id'] in cs_workspaces}
               for row in managed_vms if row['owner_agent'] in visible_agents and (not listed or row['id'] in cs_names)]
        return {'domains': domains, 'agents': agents, 'pending_provisioning': pending,
                'revoked': await self.revoked_agents(identity, domains=domains),
                'users': [{k: user.get(k) for k in ('id', 'username', 'domainid', 'account', 'state', 'accounttype')}
                          for user in users if user.get('domainid') in visible],
                'vms': vms,
                'skills': await self.list_skills(identity),
                'status': 'CloudStack connected'}

    async def can_add_agent(self, identity):
        """CloudStack decides: the human's own API catalogue must offer the provisioning calls."""
        try:
            apis = {api['name'] for api in (await self.human_call(identity, 'listApis')).get('api', [])}
        except Exception:
            return False
        return {'createAccount', 'registerUserKeys'} <= apis

    async def add_domain_agent(self, identity, domain_id, name):
        """Provision an admin agent inside an existing, agent-less visible domain with the human's own session.

        Like Global Admin, the human's native authority creates the account; CloudStack refuses what that human
        may not do. The nearest ancestor agent this human can see is the parent whose settings the new agent inherits,
        except Global Admin, whose settings are not copied although it stays an ancestor.
        """
        if identity['type'] not in {1, 2} or identity.get('_agent_id'):
            raise PermissionError('A human CloudStack administrator account is required')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 _-]{0,63}', name):
            raise ValueError('Use a short agent name with letters, numbers, spaces, underscores or dashes')
        domains = {d['id']: d for d in (await self.human_call(identity, 'listDomains', {'listall': 'true'})).get('domain', [])}
        if domain_id not in domains:
            raise PermissionError('Domain unavailable')
        service = self

        class HumanCloud:
            async def raw(self, command, params=None):
                return await service.human_call(identity, command, params)
        async with self._provision_lock:
            op = self.store.one("SELECT * FROM provisioning WHERE domain_id=? AND phase<>'complete'", (domain_id,))
            if not op and self.store.one('SELECT id FROM agents WHERE domain_id=?', (domain_id,)):
                raise ValueError('This domain already has an agent')
            # Refuses here, before anything is created, where the new agent's ancestors could not be verified.
            ancestors = await self.agent_chain({'id': None, 'domain_id': domain_id})
            if not op:
                parent = ancestors[-1] if ancestors[-1]['id'] != GLOBAL_ADMIN_AGENT and ancestors[-1]['domain_id'] in domains else None
                allowed = set.intersection(*(self.selected_providers(member) for member in ancestors))
                provider = next((row for row in self.store.all('SELECT id,default_model FROM providers ORDER BY id')
                                 if row['id'] in allowed), None)
                op_id = uuid.uuid4().hex
                self.store.execute('INSERT INTO provisioning(id,parent_id,name,domain_id,provider_id,model,instructions,updated,'
                                   'existing_domain) VALUES(?,?,?,?,?,?,?,?,1)',
                                   (op_id, parent['id'] if parent else None, name, domain_id,
                                    (parent['provider_id'] if parent else provider['id'] if provider else None),
                                    (parent['model'] if parent else provider['default_model'] if provider else ''),
                                    parent['instructions'] if parent else DEFAULT_INSTRUCTIONS, time.time()))
                op = self.store.one('SELECT * FROM provisioning WHERE id=?', (op_id,))
            result = await self._provision(op, HumanCloud(), domain_id)
            self.store.audit(identity['userid'], 'add-domain-agent', result['id'])
            return result

    async def authorize(self, identity, agent_id, *, include_disabled=False):
        agent = (self.store.one('SELECT * FROM agents WHERE id=?', (agent_id,)) if include_disabled
                 else await self.agent(agent_id))
        if not agent:
            raise PermissionError('Agent is unavailable')
        if agent_id == GLOBAL_ADMIN_AGENT and (identity.get('_agent_id') not in {None, GLOBAL_ADMIN_AGENT}
                                               or not identity.get('_agent_id') and identity.get('type') != 1):
            raise PermissionError('Global Admin requires a root administrator')
        if identity.get('_agent_id'):
            actor = await self.agent(identity['_agent_id'])
            visible = await self.visible_domain(await self.cloud_client(actor), agent['domain_id'])
        else:
            if identity['type'] not in {1, 2}:
                raise PermissionError('A CloudStack administrator account is required')
            result = await self.human_call(identity, 'listDomains', {'id': agent['domain_id'], 'listall': 'true'})
            visible = any(d['id'] == agent['domain_id'] for d in result.get('domain', []))
        if not visible:
            raise PermissionError('Agent outside your CloudStack domain')
        return agent

    async def context(self, agent):
        cloud = await self.cloud_client(agent)
        try:
            domains = list((await self.domain_tree(cloud)).values())
        except CloudError:
            domains = []
        domain = next((d for d in domains if d['id'] == agent['domain_id']), {'id': agent['domain_id']})
        try:
            catalogue = await cloud.catalogue(refresh=True) if hasattr(cloud, 'catalogue') else {}
        except CloudError:
            catalogue = {}
        try:
            raw_zones = (await cloud.raw('listZones', {})).get('zone', [])
            zones = [{'id': z['id'], 'name': z.get('name'), 'networktype': z.get('networktype')}
                     for z in raw_zones if isinstance(z, dict) and z.get('id')]
        except Exception:
            zones = []
        quotas = {}
        for key in ('vm', 'cpu', 'memory', 'primarystorage'):
            if domain.get(key + 'limit') not in (None, ''):
                quotas[key] = {'limit': domain[key + 'limit']}
        agent_model = agent.get('model') or ''
        if not agent_model and agent.get('provider_id') and hasattr(self.store, 'one'):
            provider = self.store.one('SELECT default_model FROM providers WHERE id=?', (agent['provider_id'],))
            agent_model = provider['default_model'] if provider else ''
        agent_info = {
            'id': agent['id'],
            'name': agent['name'],
            'role': 'CloudStack account',
            'provider_id': agent.get('provider_id'),
            'model': agent_model,
        }
        if agent.get('context_window') is not None:
            agent_info['context_window'] = agent['context_window']
        cloudstack_info = {
            'domain_id': domain['id'],
            'domain_name': domain.get('name'),
            'domain_path': domain.get('path', domain.get('name')),
            'account_id': agent.get('account_id'),
            'zones': zones,
        }
        if quotas:
            cloudstack_info['quotas'] = quotas
        owner_key = None
        if hasattr(self.store, 'one') and agent.get('owner_ssh_key_enabled', 1):
            try:
                if (await self.owner_ssh_key_access(agent))['enabled']:
                    row = self.store.one("SELECT value FROM platform_settings WHERE name='owner_ssh_public_key'")
                    owner_key = row['value'] if row and row['value'] else None
            except Exception:
                owner_key = None
        return {
            'date_utc': time.strftime('%Y-%m-%d', time.gmtime()),
            'app_version': APP_VERSION,
            'agent': agent_info,
            'managed_agents': [{key: member[key] for key in ('id', 'name', 'domain_id')}
                               for member in self.store.all('SELECT id,name,domain_id FROM agents WHERE enabled=1')
                               if member['domain_id'] in {domain['id'] for domain in domains}],
            'cloudstack': cloudstack_info,
            'hierarchy': {'parent': domain.get('parentdomainid'),
                          'children': [{'id': d['id'], 'path': d.get('path', d['name'])}
                                       for d in domains if d.get('parentdomainid') == domain['id']]},
            'available_api_count': len(catalogue),
            'approved_guest_assets': await self.guest_assets(agent['id']),
            'skills': await self.list_skills({'_agent_id': agent['id']}),
            'secret_names': sorted(await self.effective_secrets(agent)),
            'owner_ssh_public_key': owner_key,
            'boundaries': 'CloudStack account, domain and role permissions authorize every API request.',
        }

    async def guest_assets(self, agent_id):
        from .guest import Guest
        return await Guest(self).approved_assets(agent_id)

    def dashboard_url(self, identity):
        if identity.get('type') != 1:
            return ''
        row = self.store.one("SELECT value FROM platform_settings WHERE name='cloudstack_ui_url'")
        value = row['value'] if row else self.settings.cloudstack_ui_url
        return dashboard_endpoint(value) if value else ''

    def save_dashboard_url(self, identity, url):
        if identity.get('type') != 1:
            raise PermissionError('Platform settings require platform administrator')
        value = dashboard_endpoint(url.strip()) if url.strip() else ''
        self.store.execute("INSERT INTO platform_settings VALUES('cloudstack_ui_url',?) "
                           'ON CONFLICT(name) DO UPDATE SET value=excluded.value', (value,))
        self.store.audit(identity['userid'], 'configure-cloudstack-dashboard')

    def summary_settings(self, identity=None):
        if identity is not None and (identity.get('_agent_id') or identity.get('type') != 1):
            raise PermissionError('Platform administrator required')
        rows = {r['name']: r['value'] for r in self.store.all(
            "SELECT name,value FROM platform_settings WHERE name IN ('summary_provider_id','summary_model','summary_prompt')"
        )}
        return {
            'provider_id': rows.get('summary_provider_id') or None,
            'model': rows.get('summary_model', ''),
            'prompt': rows.get('summary_prompt') or DEFAULT_SUMMARY_PROMPT,
        }

    def save_summary_settings(self, identity, provider_id, model, prompt):
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Platform administrator required')
        provider_id = (provider_id or '').strip()
        if provider_id and not self.store.one('SELECT id FROM providers WHERE id=?', (provider_id,)):
            raise ValueError('Provider missing')
        if not isinstance(model, str) or len(model) > 300:
            raise ValueError('Invalid model name')
        if not isinstance(prompt, str) or len(prompt) > 16000:
            raise ValueError('Invalid prompt')
        model = (model or '').strip() if provider_id else ''
        prompt = (prompt or '').strip() or DEFAULT_SUMMARY_PROMPT
        for name, value in (('summary_provider_id', provider_id),
                            ('summary_model', model),
                            ('summary_prompt', prompt)):
            self.store.execute('INSERT INTO platform_settings VALUES(?,?) '
                               'ON CONFLICT(name) DO UPDATE SET value=excluded.value', (name, value))
        self.store.audit(identity['userid'], 'configure-summary-model')

    async def gpu_admin(self, identity, action='status', **payload):
        if identity.get('type') != 1:
            raise PermissionError('GPU policy administration requires a human platform administrator')
        return await helper_call(self.settings, action, session=identity['_session'], **payload)

    async def gpu_overview(self, identity):
        """GPUs, slices and unfinished operations for any signed-in administrator, without names they may not see."""
        if identity.get('_agent_id') or identity.get('type') not in {1, 2}:
            raise PermissionError('A CloudStack administrator account is required')
        async def whole_gpus():  # Whole cards need no helper; only a platform administrator sees their state in CloudStack.
            if identity['type'] != 1:
                raise PermissionError('GPU status without the GPU helper requires a platform administrator')
            devices = (await self.human_call(identity, 'listGpuDevices', {})).get('gpudevice', [])
            return {'gpus': [], 'cards': whole_cards(devices), 'devices': [], 'pools': [], 'profiles': [], 'operations': []}
        async with asyncio.timeout(GPU_STATUS_SECONDS):
            data, agents, vms = await asyncio.gather(
                helper_call(self.settings, 'status', session=identity['_session']) if self.settings.gpu_helper_socket
                else whole_gpus(), self.visible_agents(identity),
                self.human_call(identity, 'listVirtualMachines', {'listall': 'true'}))
        return overview(data, {vm['id']: vm.get('name') or vm.get('displayname') for vm in vms.get('virtualmachine', [])},
                        {agent['id']: agent for agent in agents},
                        {row['vm_id']: row['owner_agent'] for row in self.store.all('SELECT vm_id,owner_agent FROM vm_access')})

    async def _gpu_view(self, identity, agent_id):
        agent = await self.authorize(identity, agent_id)
        data = await self.gpu_admin(identity)
        chain = Controller.chain(data['domains'], agent['domain_id'])
        names = {row['domain_id']: row['name'] for row in self.store.all('SELECT domain_id,name FROM agents WHERE enabled=1')}
        data['label'] = lambda domain: names.get(domain['id'], domain.get('path', domain['name']))
        data['names'] = {p['id']: p['name'] for p in data['profiles']}
        return agent, data, chain

    @staticmethod
    def _gpu_current(data, domain):
        return data['policies'].get(domain['id']) or {
            'profiles': [], 'max_allocations': -1 if int(domain['level']) == 0 else 0, **{flag: False for flag in FLAGS}}

    async def gpu_agent_settings(self, identity, agent_id):
        """Policy, parent allowance, owned pools and free devices for one agent's own domain."""
        agent, data, chain = await self._gpu_view(identity, agent_id)
        parent = None
        if len(chain) > 1:
            allowed = effective_policy(chain[:-1], data['policies'])
            parent = {'name': data['label'](chain[-2]), 'max_allocations': allowed['max_allocations'],
                      'profiles': sorted(data['names'].get(p, p) for p in allowed['profiles'])}
        owners = {pool['uuid'] for pool in data['pools']}
        # Slices of GPUs that the helper does not manage cannot be assigned.
        other = {s['uuid'] for gpu in data.get('gpus', []) if not gpu['managed'] for s in gpu['slices']}
        return {'profiles': data['names'], 'policy': self._gpu_current(data, chain[-1]), 'parent': parent,
                'owned': [pool for pool in data['pools'] if pool['domain_id'] == agent['domain_id']],
                'free': {d['busaddress']: d.get('vgpuprofilename', '') + ' · ' + d['busaddress']
                         for d in data['devices'] if d.get('state') == 'Free' and d['busaddress'] not in owners | other}}

    async def gpu_policy_plan(self, identity, agent_id, policy):
        """Ancestor policies (top-down) that must widen before `policy` can be saved for this agent's domain."""
        _, data, chain = await self._gpu_view(identity, agent_id)
        policies, names = data['policies'], data['names']
        validate_policy(policy, names)
        if (policy['max_allocations'] == -1) != (len(chain) == 1):
            raise ValueError('ROOT has an unlimited quota (-1); managed domains need an explicit quota of 0 or more')
        hypothetical, changes = dict(policies), []
        for domain in chain[:-1]:
            old = self._gpu_current(data, domain)
            maximum = old['max_allocations']
            new = {'profiles': old['profiles'] + [p for p in policy['profiles'] if p not in old['profiles']],
                   'max_allocations': maximum if maximum < 0 or maximum >= policy['max_allocations'] else policy['max_allocations'],
                   **{flag: old[flag] or policy[flag] for flag in FLAGS}}
            gain = policy_gain(old, new, names)
            if gain['profiles'] or gain['max'] or gain['flags']:
                changes.append({'domain_id': domain['id'], 'name': data['label'](domain), 'policy': new, **gain})
                hypothetical[domain['id']] = new
        widened = {change['domain_id'] for change in changes}
        activated, lineage = [], {d['id'] for d in chain}
        for domain in data['domains']:
            if domain['id'] not in policies or domain['id'] in lineage:
                continue
            try:
                below = Controller.chain(data['domains'], domain['id'])
            except PermissionError:
                continue
            if chain[-1]['id'] in {d['id'] for d in below} or not widened & {d['id'] for d in below[:-1]}:
                continue
            gain = policy_gain(effective_policy(below, policies), effective_policy(below, hypothetical), names)
            if gain['profiles'] or gain['max'] or gain['flags']:
                activated.append({'domain_id': domain['id'], 'name': data['label'](domain), **gain})
        target = {'domain_id': chain[-1]['id'], 'name': data['label'](chain[-1]), 'policy': policy,
                  **policy_gain(self._gpu_current(data, chain[-1]), policy, names)}
        return {'changes': changes, 'activated': activated, 'target': target}

    async def gpu_apply_policy(self, identity, plan):
        applied = []
        try:
            for change in [*plan['changes'], plan['target']]:
                await self.gpu_admin(identity, 'set_policy', domain_id=change['domain_id'], policy=change['policy'])
                applied.append(change)
        except Exception as exc:
            raise RuntimeError('GPU policy change stopped after saving: ' + (', '.join(c['name'] for c in applied) or 'nothing')
                               + f'. {exc}') from exc
        return applied

    async def _gpu_grant_params(self, run_id, profiles, maximum):
        if not self.settings.gpu_helper_socket:
            raise PermissionError('The GPU controller is not configured')
        if (not isinstance(profiles, list) or not 1 <= len(profiles) <= 16 or not all(isinstance(p, str) for p in profiles)
                or maximum is not None and (type(maximum) is not int or maximum < 0)):
            raise ValueError('Name 1-16 host vGPU profiles and an optional nonnegative maximum')
        host = {p['id']: p for p in await helper_call(self.settings, 'profiles', run_id=run_id)}
        by_name = {p['name']: p for p in host.values()}
        chosen = {}
        for item in profiles:
            profile = host.get(item) or by_name.get(item)
            if not profile:
                raise ValueError('Unknown host vGPU profile: ' + item[:80])
            chosen[profile['id']] = {'id': profile['id'], 'name': profile['name']}
        return {'profiles': [chosen[key] for key in sorted(chosen)], 'max_allocations': maximum}

    async def request_gpu_profiles(self, agent_id, profiles, reason, max_allocations=None, **context):
        params = await self._gpu_grant_params(context['run_id'], profiles, max_allocations)
        description = 'Allow vGPU profiles: ' + ', '.join(p['name'] for p in params['profiles'])
        if max_allocations is not None:
            description += f' (max {max_allocations})'
        return await self.request_escalation(agent_id, description, reason, 'grantGpuPolicy', params, **context)

    async def request_gpu_devices(self, agent_id, uuids, reason, **context):
        if not self.settings.gpu_helper_socket:
            raise PermissionError('The GPU controller is not configured')
        if not isinstance(uuids, list) or not 1 <= len(uuids) <= 16 or not all(isinstance(u, str) for u in uuids):
            raise ValueError('Name 1-16 host GPU device UUIDs')
        params = {'uuids': sorted({str(uuid.UUID(u)) for u in uuids})}
        return await self.request_escalation(agent_id, 'Assign GPU devices to this agent: ' + ', '.join(params['uuids']),
                                             reason, 'assignGpuDevices', params, **context)

    async def _shell_target(self, actor_id, target_id):
        """The target agent when the actor is it, Global Admin or one of its ancestors (same rule as configure_agent)."""
        target = await self.authorize(await self.execution_identity(actor_id, actor_id), target_id)
        if actor_id != target_id and actor_id != GLOBAL_ADMIN_AGENT:
            if actor_id not in {member['id'] for member in (await self.agent_chain(target))[:-1]}:
                raise PermissionError('Only the agent itself or an ancestor may manage a shell image')
        return target

    async def shell_image_view(self, agent):
        """Effective spec (own, else nearest ancestor's, else empty), where it comes from, and pending approval requests."""
        own = None
        for member in reversed(await self.agent_chain(agent)):  # nearest first
            raw = self.store.one('SELECT shell_image FROM agents WHERE id=?', (member['id'],))['shell_image']
            if raw:
                own = (member, json.loads(raw))
                break
        source = ('default' if not own else 'own' if own[0]['id'] == agent['id'] else 'inherited')
        pending = []
        for row in self.store.all("SELECT id,agent_id,description,params,created FROM escalation_requests "
                                  "WHERE command='setShellImage' AND status='pending'"):
            params = self.store.open(row['params'])
            if params['agent_id'] == agent['id']:
                pending.append({'request_id': row['id'], 'requested_by': row['agent_id'], 'description': row['description'],
                                'additions': params['additions'], 'rendered': params['rendered']})
        return {'spec': own[1] if own else {}, 'source': source, 'from': {'id': own[0]['id'], 'name': own[0]['name']} if own else None,
                'pending': pending}

    async def shell_spec(self, agent):
        return (await self.shell_image_view(agent))['spec']

    def _write_shell_spec(self, agent_id, spec):
        self.store.execute('UPDATE agents SET shell_image=? WHERE id=?', (json.dumps(spec, sort_keys=True) if spec else None, agent_id))

    async def get_shell_image(self, actor_id, target_id=None):
        return await self.shell_image_view(await self._shell_target(actor_id, target_id or actor_id))

    async def set_shell_image(self, actor_id, target_id, changes, reason='', **context):
        """Apply approval-free changes now; queue one escalation for new apt_repos/npm/pip/urls entries.

        `changes` maps fields to their desired final lists. Removals and harness/apt edits apply immediately.
        """
        target = await self._shell_target(actor_id, target_id or actor_id)
        wanted = shell_image.normalize(changes)
        if not changes:
            raise ValueError('Supply at least one of: ' + ', '.join(shell_image.FIELDS))
        view = await self.shell_image_view(target)
        base = view['spec']
        additions = shell_image.missing(wanted, base)
        if additions and not (isinstance(reason, str) and reason.strip()):
            raise ValueError('Supply a reason: apt_repos, npm, pip and urls additions need owner approval')
        new = dict(base)
        for field in changes:
            new.pop(field, None)
            added = additions.get(field, [])
            kept = [i for i in wanted.get(field, []) if i not in added]
            if field in {'apt_repos', 'urls'} and added:
                added_names = {i['name'] for i in added}
                kept.extend(i for i in base.get(field, []) if i['name'] in added_names)
                kept.sort(key=lambda i: i['name'])
            if kept:
                new[field] = kept
        if new != base:
            self._write_shell_spec(target['id'], new)
            self.store.audit(actor_id, 'set-shell-image', target['id'])
        request = None
        if additions:
            row = await self.request_escalation(
                actor_id, ('Shell image of ' + target['name'] + ' - add ' + shell_image.describe(additions))[:500], reason, 'setShellImage',
                {'agent_id': target['id'], 'additions': additions, 'rendered': shell_image.steps(additions, False)}, **context)
            request = {'request_id': row['id'], 'status': row['status']}
        return {'spec': new, 'applied': new != base, 'request': request}

    def save_shell_image(self, identity, agent_id, spec):
        """Owner edit: no approval. A spec with no entries clears the agent's own spec so it inherits again."""
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Only the platform administrator edits a shell image directly')
        if not self.store.one('SELECT 1 FROM agents WHERE id=? AND enabled=1', (agent_id,)):
            raise PermissionError('Agent is unavailable')
        self._write_shell_spec(agent_id, shell_image.normalize(spec))
        self.store.audit(identity['userid'], 'save-shell-image', agent_id)

    async def gpu_assign_devices(self, identity, agent, uuids):
        owners = {p['uuid']: p['domain_id'] for p in (await self.gpu_admin(identity))['pools']}
        changed = False
        try:
            for item in uuids:
                if item in owners and owners[item] != agent['domain_id']:
                    await self.gpu_admin(identity, 'release', uuid=item)
                    changed = True
                if owners.get(item) != agent['domain_id']:
                    await self.gpu_admin(identity, 'claim', domain_id=agent['domain_id'], uuid=item)
                    changed = True
        except Exception as exc:
            if changed:
                raise RuntimeError(f'GPU device assignment stopped partway: {exc}') from exc
            raise
        return {'assigned': uuids}

    async def gpu_grant_plan(self, identity, request_id):
        """The widening plan that approving this request would apply right now."""
        row = self.store.one("SELECT * FROM escalation_requests WHERE id=? AND command='grantGpuPolicy'", (request_id,))
        if not row or row['human_id'] != identity['userid']:
            raise PermissionError('Escalation request is unavailable to this owner')
        params = self.store.open(row['params'])
        policy = (await self.gpu_agent_settings(identity, row['agent_id']))['policy']
        policy = {**policy, 'profiles': policy['profiles'] + [p['id'] for p in params['profiles'] if p['id'] not in policy['profiles']]}
        if policy['max_allocations'] >= 0:  # an approved grant never leaves the agent at zero allocations
            policy['max_allocations'] = max(policy['max_allocations'], params['max_allocations'] or 1)
        if row['agent_id'] not in {APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT}:  # the controller requires it on the agent's own chain
            policy['subgroup_requests'] = True
        return await self.gpu_policy_plan(identity, row['agent_id'], policy)

    async def search_api(self, agent_id, query):
        agent = await self.agent(agent_id)
        catalogue = await (await self.cloud_client(agent)).catalogue(refresh=True)
        terms = query.lower().split()[:10]
        matches = [a for name, a in catalogue.items()
                   if all(term in (name + ' ' + a.get('description', '')).lower() for term in terms)]
        return [{'name': a['name'], 'description': a.get('description', '')[:300]} for a in matches[:30]]

    async def describe_api(self, agent_id, command):
        agent = await self.agent(agent_id)
        api = (await (await self.cloud_client(agent)).catalogue(refresh=True)).get(command)
        if not api:
            raise ValueError('API metadata unavailable; native execution remains available')
        return {**api, 'policy': 'CloudStack account, domain and role permissions determine whether the request is allowed.'}

    async def execute(self, agent_id, command, params, *, managed=False):
        agent = await self.agent(agent_id)
        cloud = await self.cloud_client(agent)
        try:
            if not self.gpu_local:  # the GPU helper only dispatches what the hub has already checked
                await check_host_memory(self, lambda name, args: cloud.raw(name, args), command, params)
            gpu_request = None
            if managed and command not in GPU_COMMANDS | {'createTemplate'}:
                raise ValueError('Managed enrollment supports VM deployment, private template creation and GPU lifecycle operations')
            if managed and command in GPU_COMMANDS and not self.gpu_local:
                validate(None, params)
                vm = None
                if command != 'deployVirtualMachine':
                    vm = next((v for v in (await cloud.raw('listVirtualMachines', {'id': params.get('id'), 'listall': True})).get(
                        'virtualmachine', []) if v['id'] == params.get('id')), None)
                    if not vm:
                        raise PermissionError('VM is unavailable to this agent')
                offering_ids = {value for value in (params.get('serviceofferingid'), (vm or {}).get('serviceofferingid')) if value}
                gpu, whole = False, set()
                for offering_id in offering_ids:
                    offering = next((o for o in (await cloud.raw('listServiceOfferings', {'id': offering_id})).get(
                        'serviceoffering', []) if o['id'] == offering_id), None)
                    if not offering:
                        raise PermissionError('Compute offering is unavailable to this agent')
                    if is_passthrough(offering):
                        whole.add(offering_id)
                    else:
                        gpu |= gpu_count(offering) > 0
                if gpu:
                    if command in {'deployVirtualMachine', 'startVirtualMachine'}:
                        self.preflight()
                    context = GPU_CONTEXT.get() or {}
                    if not all(isinstance(context.get(field), str) and context[field] for field in ('run_id', 'call_id')):
                        raise PermissionError('Managed GPU operations require an authenticated durable agent execution')
                    gpu_request = {'agent_id': agent_id, 'command': command, 'params': params,
                                   'session': context.get('session'),
                                   'context': {field: context[field] for field in ('run_id', 'call_id')}}
                elif whole:  # CloudStack hands over whole GPUs by itself: its normal path, with the policies checked first.
                    target = params.get('serviceofferingid') or vm['serviceofferingid']
                    await self._check_passthrough(agent, command, params, target in whole)
                elif command != 'deployVirtualMachine':
                    raise ValueError('Managed enrollment supports VM deployment, private template creation and GPU lifecycle operations')
            if gpu_request:
                result = await helper_call(self.settings, 'execute', **gpu_request)
            elif managed and command == 'createTemplate':
                result = await self._create_private_template(agent, cloud, params)
            elif managed and command == 'deployVirtualMachine':
                async with self._deploy_locks.setdefault(agent_id, asyncio.Lock()):
                    result = await self._deploy_managed(agent, cloud, params)
            else:
                # Native APIs never enter the privileged host helper; this account signs its own request.
                result = await cloud.execute(command, params)
            self.store.audit(agent_id, command, status='ok')
            safe = self.redact(result)
            if len(json.dumps(safe)) > self.settings.max_output:
                return {'truncated': True, 'preview': json.dumps(safe)[:self.settings.max_output],
                        'hint': 'Narrow the query with explicit IDs or pagination'}
            return safe
        except BaseException:
            self.store.audit(agent_id, command if isinstance(command, str) and len(command) < 100 else 'invalid-api',
                             status='failed')
            raise
        finally:
            if not isinstance(command, str) or not command.startswith(READ_COMMANDS):
                self.forget_domains()

    async def _check_passthrough(self, agent, command, params, takes_gpu):
        """Hold a managed operation on a whole-GPU VM to the same quotas and policies as one on a vGPU VM."""
        if command not in VM_POLICY_COMMANDS:
            return  # Stopping or destroying a VM takes no GPU.
        if command == 'startVirtualMachine':
            self.preflight()
        if command != 'deployVirtualMachine':  # _deploy_managed checks this itself.
            await check_vm_policy(self, agent, params, command=command)
        if not takes_gpu or not self.settings.gpu_helper_socket:
            return
        context = GPU_CONTEXT.get() or {}
        if not all(isinstance(context.get(field), str) and context[field] for field in ('run_id', 'call_id')):
            raise PermissionError('Managed GPU operations require an authenticated durable agent execution')
        try:
            await helper_call(self.settings, 'authorize', agent_id=agent['id'], command=command, params=params,
                              session=context.get('session'),
                              context={field: context[field] for field in ('run_id', 'call_id')})
        except PermissionError as exc:
            if 'does not reference an actual mediated profile' in str(exc):  # Only a helper of an older release says so here.
                raise PermissionError('The installed GPU helper is older than the app and cannot check the policy for whole GPUs. '
                                      'Update the helper, then retry.') from exc
            raise

    def platform_status(self):
        return platform_status.read(getattr(self.settings, 'platform_status', ''))

    def preflight(self):
        # Refuse before any DB row or CloudStack call while the host is known down; stale/missing status never blocks.
        if message := platform_status.refusal(self.platform_status()):
            raise CloudError(message, rejected=True)

    async def _deploy_managed(self, agent, cloud, params, *, workspace_disk=False):
        from .guest import Guest
        self.preflight()

        pending_query = "SELECT id FROM vm_deployments WHERE agent_id=? AND phase IN ('prepared','dispatched','failed')"
        if self.store.one(pending_query, (agent['id'],)):
            await self.reconcile_deployments(agent['id'])
        pending = self.store.one(pending_query, (agent['id'],))
        if pending:
            raise CloudError(f"Deployment {pending['id']} needs recovery before another managed VM is created", operation_id=pending['id'])
        metadata = (await cloud.catalogue()).get('deployVirtualMachine')
        if not metadata:
            raise PermissionError('VM deployment unavailable to this identity')
        validate(metadata, params)
        await check_vm_policy(self, agent, params, command='deployVirtualMachine')
        if workspace_disk and not params.get('diskofferingid'):
            raise ValueError('Workspace initialization requires a newly provisioned CloudStack data disk')
        if 'userdata' in params or 'userdataid' in params:
            raise ValueError('Managed templates receive trusted SSH cloud-init; custom userdata is unavailable in v0.1')
        op_id = self.gpu_deployment_id or uuid.uuid4().hex
        guest = Guest(self)
        cloud_init, access = await guest.prepare_vm_config(agent['id'], workspace_disk=workspace_disk)
        name = params.get('name') or 'ds-vm-' + op_id[:20]
        if params.get('name') and any(vm.get('name') == name and vm.get('state') not in {'Expunging', 'Expunged'} for vm in
                                      (await cloud.raw('listVirtualMachines', {'name': name})).get('virtualmachine', [])):
            raise ValueError(f'A VM named {name} already exists in this account; choose another name')
        request = {**params, 'name': name, 'userdata': base64.b64encode(cloud_init.encode()).decode()}
        self._inflight_deploys.add(op_id)
        self.store.execute('INSERT INTO inflight_deploys VALUES(?,?) ON CONFLICT(id) DO UPDATE SET expires=excluded.expires',
                           (op_id, time.time() + 120))

        async def keep_lease():
            while True:
                await asyncio.sleep(30)
                try:
                    self.store.execute('UPDATE inflight_deploys SET expires=? WHERE id=?', (time.time() + 120, op_id))
                except Exception as exc:
                    logging.getLogger(__name__).warning('Failed to renew deploy lease for %s: %s', op_id, exc)

        lease = asyncio.create_task(keep_lease())
        try:
            with self.store.connect() as conn:
                conn.execute('INSERT INTO vm_deployments VALUES(?,?,?,?,NULL,?,?)',
                             (op_id, agent['id'], name, self.store.seal(request), 'prepared', time.time()))
                conn.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key,host_key,port) '
                             'VALUES(?,?,?,?,?,?)',
                             ('pending-' + op_id, agent['id'], access['username'], access['private_key'],
                              access['host_key'], access['port']))
            self.store.execute("UPDATE vm_deployments SET phase='dispatched',updated=? WHERE id=?", (time.time(), op_id))
            # Keep a returned job ID durable: never redeploy after an ambiguous timeout or crash.
            try:
                result = await cloud.raw('deployVirtualMachine', request)
            except CloudError as exc:
                if exc.rejected:
                    self.store.execute("UPDATE vm_deployments SET phase='rejected',updated=? WHERE id=?",
                                       (time.time(), op_id))
                    raise
                raise CloudError(f'Managed deployment {op_id} has an uncertain outcome; recover before retrying', operation_id=op_id) from None
            except (TimeoutError, OSError):
                raise CloudError(f'Managed deployment {op_id} has an uncertain outcome; recover before retrying', operation_id=op_id) from None
            self.store.execute('UPDATE vm_deployments SET params=?,updated=? WHERE id=?',
                               (self.store.seal({'request': request, 'result': result}), time.time(), op_id))
            if result.get('jobid'):
                deadline = time.monotonic() + 600
                while time.monotonic() < deadline:
                    status = await job_status(cloud.raw, result['jobid'], deadline)
                    if status.get('jobstatus') == 2:
                        # Failed deployment jobs can retain a Stopped VM and its already-injected SSH identity.
                        self.store.execute("UPDATE vm_deployments SET phase='failed',updated=? "
                                           "WHERE id=? AND phase NOT IN ('bound','complete','rejected')",
                                           (time.time(), op_id))
                        failure = status.get('jobresult')
                        detail = cloud._error_detail(failure.get('errortext', 'Native operation failed')
                                                     if isinstance(failure, dict) else 'Native operation failed', request)
                        raise CloudError(f'Managed deployment {op_id} failed; recover before retrying',
                                         operation_id=op_id, public_detail=detail)
                    if status.get('jobstatus') == 1:
                        result = status['jobresult']
                        break
                    await asyncio.sleep(2)
                else:
                    raise CloudError(f'Managed deployment {op_id} pending; do not retry until recovered', operation_id=op_id)
            vm = first(result, 'virtualmachine')
            self._bind_vm(op_id, vm['id'])
            return result
        finally:
            lease.cancel()
            self._inflight_deploys.discard(op_id)
            try:
                self.store.execute('DELETE FROM inflight_deploys WHERE id=?', (op_id,))
            except Exception as exc:
                logging.getLogger(__name__).warning('Failed to delete deploy lease for %s: %s', op_id, exc)
            with suppress(asyncio.CancelledError, Exception):
                await lease

    async def _create_private_template(self, agent, cloud, params):
        metadata = (await cloud.catalogue()).get('createTemplate')
        if not metadata:
            raise PermissionError('Private template creation is not enabled for this agent')
        validate(metadata, params)
        allowed = {'name', 'displaytext', 'ostypeid', 'volumeid', 'bits', 'isdynamicallyscalable', 'ispublic', 'isfeatured'}
        if set(params) - allowed or params.get('ispublic') or params.get('isfeatured') or not params.get('volumeid'):
            raise PermissionError('Only private templates from an owned managed root volume are permitted')
        volume = next((v for v in (await cloud.raw('listVolumes', {'id': params.get('volumeid')})).get('volume', [])
                       if v['id'] == params.get('volumeid') and v.get('type') == 'ROOT'), None)
        access = self.store.one('SELECT owner_agent FROM vm_access WHERE vm_id=?',
                                ((volume or {}).get('virtualmachineid'),))
        if not volume or not access or access['owner_agent'] != agent['id']:
            raise PermissionError('Template source must be this agent’s managed root volume')
        vm = next((v for v in (await cloud.raw('listVirtualMachines', {'id': volume['virtualmachineid']})).get(
            'virtualmachine', []) if v['id'] == volume['virtualmachineid']), None)
        source = self.store.one('SELECT * FROM managed_templates WHERE id=?', ((vm or {}).get('templateid'),))
        if not vm or vm.get('state') != 'Stopped':
            raise PermissionError('Stop the managed VM and prepare its cloud-init identity before creating a template')
        op_id = hashlib.sha256(json.dumps([agent['id'], params], sort_keys=True).encode()).hexdigest()[:32]
        name = 'ds-template-' + op_id[:20]
        request = {**params, 'name': name, 'displaytext': params.get('displaytext', params['name']),
                   'ispublic': False, 'isfeatured': False}
        op = self.store.one('SELECT * FROM template_creations WHERE id=?', (op_id,))
        if op and op['phase'] == 'complete':
            return {'template': await self._bind_private_template(op)}
        if op:
            raise CloudError('Private template operation needs recovery; do not repeat creation', operation_id=op_id)
        self.store.execute('INSERT INTO template_creations VALUES(?,?,?,?,?,NULL,?,?,?)',
                           (op_id, agent['id'], volume['id'], name, self.store.seal({'request': request}),
                            'dispatched', bool(source and source['guest_admin']), time.time()))
        deadline = time.monotonic() + 600
        try:
            result = await cloud.raw('createTemplate', request)
            self.store.execute('UPDATE template_creations SET params=? WHERE id=?',
                               (self.store.seal({'request': request, 'result': result}), op_id))
            if result.get('jobid'):
                while time.monotonic() < deadline:
                    job = await job_status(cloud.raw, result['jobid'], deadline)
                    if job.get('jobstatus') == 1:
                        break
                    if job.get('jobstatus') == 2:
                        failure = job.get('jobresult')
                        detail = cloud._error_detail(failure.get('errortext', 'Native operation failed')
                                                     if isinstance(failure, dict) else 'Native operation failed', request)
                        raise CloudError('Private template job failed; inspect the saved operation',
                                         operation_id=op_id, public_detail=detail)
                    await asyncio.sleep(2)
                else:
                    raise CloudError('Private template job pending; recover before continuing', operation_id=op_id)
            op = self.store.one('SELECT * FROM template_creations WHERE id=?', (op_id,))
            while time.monotonic() < deadline:
                try:
                    return {'template': await self._bind_private_template(op)}
                except CloudError:
                    await asyncio.sleep(2)
            raise CloudError('Private template is still preparing; recover before continuing', operation_id=op_id)
        except CloudError as exc:
            if exc.rejected:
                self.store.execute("UPDATE template_creations SET phase='rejected' WHERE id=?", (op_id,))
            raise CloudError(str(exc), rejected=exc.rejected, operation_id=op_id,
                             public_detail=exc.public_detail) from None

    async def _bind_private_template(self, op):
        agent = await self.agent(op['agent_id'])
        cloud = await self.cloud_client(agent)
        accounts = (await cloud.raw('listAccounts', {'id': agent['account_id'], 'listall': True})).get('account', [])
        owner = next((a for a in accounts if a['id'] == agent['account_id'] and
                      a.get('domainid') == agent['domain_id']), None)
        if not owner:
            raise CloudError('Private template account ownership could not be verified', operation_id=op['id'])
        values = (await cloud.raw('listTemplates', {'templatefilter': 'self', 'name': op['name'],
                                                  'listall': True})).get('template', [])
        template = next((v for v in values if v.get('name') == op['name'] and v.get('account') == owner['name']
                         and v.get('accountid') in {None, agent['account_id']}
                         and v.get('domainid') == agent['domain_id'] and not v.get('ispublic') and v.get('isready')), None)
        if not template:
            raise CloudError('Private template not ready or ownership not verified; recover before continuing', operation_id=op['id'])
        with self.store.connect() as conn:
            conn.execute('INSERT INTO managed_templates(id,name,guest_admin) VALUES(?,?,?) ON CONFLICT(id) DO NOTHING',
                         (template['id'], template.get('displaytext', template['name']), op['guest_admin']))
            conn.execute("UPDATE template_creations SET template_id=?,phase='complete',updated=? WHERE id=?",
                         (template['id'], time.time(), op['id']))
        return template

    async def recover_templates(self):
        for op in self.store.all("SELECT * FROM template_creations WHERE phase='dispatched'"):
            try:
                await self._bind_private_template(op)
            except CloudError:
                self.store.audit(op['agent_id'], 'template-recovery-needs-review', op['id'], 'pending')

    def _bind_vm(self, op_id, vm_id):
        if not isinstance(vm_id, str) or not vm_id:
            raise CloudError('Recovered VM has no valid identity')
        with self.store.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            op = conn.execute('SELECT agent_id,vm_id FROM vm_deployments WHERE id=?', (op_id,)).fetchone()
            if not op or op['vm_id'] not in {None, vm_id}:
                raise CloudError('Deployment is missing or already bound to another VM')
            pending = conn.execute('SELECT owner_agent FROM vm_access WHERE vm_id=?',
                                   ('pending-' + op_id,)).fetchone()
            existing = conn.execute('SELECT owner_agent FROM vm_access WHERE vm_id=?', (vm_id,)).fetchone()
            if pending:
                if pending['owner_agent'] != op['agent_id'] or existing:
                    raise CloudError('Prepared SSH identity ownership conflicts with VM recovery')
                conn.execute('UPDATE vm_access SET vm_id=? WHERE vm_id=?', (vm_id, 'pending-' + op_id))
            elif op['vm_id'] != vm_id or not existing or existing['owner_agent'] != op['agent_id']:
                raise CloudError('Prepared SSH identity is missing; deployment needs administrator review')
            conn.execute("UPDATE vm_deployments SET vm_id=?,phase='complete',updated=? WHERE id=?",
                         (vm_id, time.time(), op_id))

    async def _owned_matches(self, op):
        agent = await self.agent(op['agent_id'])
        cloud = await self.cloud_client(agent)
        accounts = (await cloud.raw('listAccounts', {'id': agent['account_id'], 'listall': True})).get('account', [])
        account = next((value for value in accounts if value.get('id') == agent['account_id']
                        and value.get('domainid') == agent['domain_id'] and value.get('name')), None)
        if not account:
            raise CloudError(f"Cannot verify the owning CloudStack account for deployment {op['id']}")
        response = await cloud.raw('listVirtualMachines', {'name': op['name'], 'listall': True})
        return [vm for vm in response.get('virtualmachine', []) if vm.get('name') == op['name']
                and vm.get('account') == account['name'] and vm.get('domainid') == account['domainid']]

    async def _bind_usable_vm(self, op):
        matches = await self._owned_matches(op)
        if len(matches) == 1 and matches[0].get('state') in {'Running', 'Stopped'}:
            self._bind_vm(op['id'], matches[0]['id'])
            return True
        return False

    async def recover_deployments(self, operation_id=None):
        query = "SELECT * FROM vm_deployments WHERE phase IN ('prepared','dispatched','failed')"
        for op in self.store.all(query + (' AND id=?' if operation_id else ''), (operation_id,) if operation_id else ()):
            if _deploy_inflight(self, op['id']):
                continue
            if not await self._bind_usable_vm(op):
                self.store.audit(op['agent_id'], 'deployment-recovery-needs-review', op['id'], 'pending')
        # Absence is not proof that dispatch never reached CloudStack. Never create a second VM here.

    async def _close_deployment(self, op, actor, audit_operation, prepared_grace=None):
        """Close an unresolved deployment as rejected when CloudStack shows nothing can still produce its VM.

        Returns None once closed, otherwise the reason it stays open. Only reads CloudStack. With prepared_grace
        (automatic reconciliation) a deployment without a saved job is closed only if it is still `prepared` and
        older than that many seconds."""
        if _deploy_inflight(self, op['id']):
            return 'Deployment is actively in flight; wait before abandoning'
        saved = self.store.open(op['params'])
        jobid = (saved.get('result') or {}).get('jobid') if isinstance(saved, dict) else None
        if jobid:
            cloud = await self.cloud_client(await self.agent(op['agent_id']))
            try:
                running = (await cloud.raw('queryAsyncJobResult', {'jobid': jobid})).get('jobstatus') == 0
            except CloudError as exc:
                # CloudStack purges old async jobs; a missing job is not running.
                if not (exc.rejected and 'jobid' in str(exc) and 'does not exist' in str(exc)):
                    raise
                running = False
            if running:
                return 'Deployment job still running; wait and recover'
        elif prepared_grace is not None and not (
                op['phase'] == 'prepared' and time.time() - op['updated'] > prepared_grace):
            return 'Deployment without a saved job is too recent to treat as never dispatched'
        live = [vm.get('id') for vm in await self._owned_matches(op)
                if vm.get('state') not in {'Destroyed', 'Expunging', 'Expunged', 'Error'}]
        if live:
            return (f'VM {", ".join(map(str, live))} matches this deployment; inspect and clean it up '
                    'natively before abandoning the operation')
        with self.store.connect() as conn:
            if conn.execute("UPDATE vm_deployments SET phase='rejected',updated=? WHERE id=? "
                            "AND phase IN ('prepared','dispatched','failed')",
                            (time.time(), op['id'])).rowcount != 1:
                raise CloudError('Deployment changed during abandon; re-run recover_operation', operation_id=op['id'])
            conn.execute('DELETE FROM vm_access WHERE vm_id=?', ('pending-' + op['id'],))
            conn.execute('INSERT INTO audit(created,actor,operation,target,status) VALUES(?,?,?,?,?)',
                         (time.time(), actor, audit_operation, op['id'], 'ok'))

    # A deployment still `prepared` with no saved job may have reached CloudStack just before a crash, and the VM can
    # take a while to become listable. Thirty minutes is far beyond the 10-minute deploy wait and any request timeout,
    # so by then an absent VM reliably means the request never landed, yet an agent is not blocked for long.
    PREPARED_GRACE_SECONDS = 30 * 60

    async def reconcile_deployments(self, agent_id=None):
        """Resolve unresolved managed deployments without agent or human action; read-only toward CloudStack.

        Binds a unique usable VM, or closes the row when its job is finished/purged (or a stale never-dispatched
        `prepared` row) and no live owned VM matches. Anything else is left for the agent. One failing row is
        logged and skipped."""
        query = "SELECT * FROM vm_deployments WHERE phase IN ('prepared','dispatched','failed')"
        for op in self.store.all(query + (' AND agent_id=?' if agent_id else ''), (agent_id,) if agent_id else ()):
            if _deploy_inflight(self, op['id']):
                continue
            try:
                if not await self._bind_usable_vm(op):
                    await self._close_deployment(op, op['agent_id'], 'deployment-auto-reconciled',
                                                 self.PREPARED_GRACE_SECONDS)
            except Exception as exc:
                logging.getLogger(__name__).warning('Deployment %s not reconciled: %s', op['id'], exc)

    async def reconcile_periodically(self, interval=300):
        while True:
            try:
                await self.reconcile_deployments()
            except Exception as exc:
                logging.getLogger(__name__).warning('Deployment reconciliation failed: %s', exc)
            await asyncio.sleep(interval)

    async def recover_operation(self, agent_id, operation_id, abandon=False):
        await self.agent(agent_id)
        deployment = self.store.one('SELECT * FROM vm_deployments WHERE id=? AND agent_id=?', (operation_id, agent_id))
        template = self.store.one('SELECT * FROM template_creations WHERE id=? AND agent_id=?', (operation_id, agent_id))
        if abandon and (deployment or template) and not (deployment and deployment['phase'] in {'prepared', 'dispatched', 'failed'}):
            raise ValueError('Only an unresolved managed VM deployment can be abandoned')
        if deployment:
            await self.recover_deployments(operation_id=operation_id)
            current = self.store.one('SELECT phase,vm_id FROM vm_deployments WHERE id=?', (operation_id,))
            if abandon and current['phase'] != 'complete':
                reason = await self._close_deployment(deployment, agent_id, 'deployment-abandoned-by-agent')
                if reason:
                    raise CloudError(reason, operation_id=operation_id)
                current = self.store.one('SELECT phase,vm_id FROM vm_deployments WHERE id=?', (operation_id,))
            return {'operation_id': operation_id, **current, 'request': self.redact(self.store.open(deployment['params']))}
        if template:
            if template['phase'] == 'dispatched':
                await self._bind_private_template(template)
            current = self.store.one('SELECT phase,template_id FROM template_creations WHERE id=?', (operation_id,))
            return {'operation_id': operation_id, **current, 'request': self.redact(self.store.open(template['params']))}
        raise ValueError('No saved managed VM or template operation has this id; recover the deployment_id returned with the original error, not the Reference')

    async def execution_identity(self, agent_id, human_id):
        identity = {'_agent_id': agent_id, 'userid': human_id, 'type': 2}
        await self.authorize(identity, agent_id)
        return identity

    async def subgroup_capability(self, agent_id):
        agent = await self.agent(agent_id)
        catalogue = await (await self.cloud_client(agent)).catalogue(refresh=True)
        return all(name in catalogue for name in ('createDomain', 'createAccount', 'registerUserKeys'))

    async def agent_chain(self, agent):
        from .mcp import MCP
        return await MCP(self)._chain(agent)

    def selected_providers(self, agent):
        return set(json.loads(agent['enabled_providers'])) if agent.get('enabled_providers') is not None else {
            row['id'] for row in self.store.all('SELECT id FROM providers')}

    async def effective_providers(self, agent):
        chain = await self.agent_chain(agent)
        allowed = self.selected_providers(chain[0])
        for member in chain[1:]:
            allowed &= self.selected_providers(member)
        return allowed

    def secret_names(self):
        return sorted(row['name'] for row in self.store.all('SELECT name FROM secrets'))

    def selected_secrets(self, agent):
        # Unlike providers, an unset selection grants nothing: a new secret is never exposed by default.
        return set(json.loads(agent['enabled_secrets'])) if agent.get('enabled_secrets') else set()

    async def effective_secrets(self, agent):
        chain = await self.agent_chain(agent)
        allowed = self.selected_secrets(chain[0])
        for member in chain[1:]:
            allowed &= self.selected_secrets(member)
        return allowed & set(self.secret_names())

    def save_secret(self, identity, name, value):
        if identity.get('_agent_id') or identity['type'] != 1:
            raise PermissionError('Secrets require platform administrator')
        if not isinstance(name, str) or not SECRET_NAME.fullmatch(name):
            raise ValueError('Secret names use letters, digits and underscores, up to 64 characters')
        if not isinstance(value, str) or not 8 <= len(value) <= 65536:
            raise ValueError('Secret values must be 8 to 65536 characters')
        self._remember_secret(value)
        self.store.execute('INSERT INTO secrets(name,value,updated) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE '
                           'SET value=excluded.value,updated=excluded.updated', (name, self.store.seal(value), time.time()))
        self.store.audit(identity['userid'], 'save-secret', name)

    def delete_secret(self, identity, name):
        if identity.get('_agent_id') or identity['type'] != 1:
            raise PermissionError('Secrets require platform administrator')
        self.store.execute('DELETE FROM secrets WHERE name=?', (name,))
        for row in self.store.all('SELECT id,enabled_secrets FROM agents WHERE enabled_secrets IS NOT NULL'):
            self.store.execute('UPDATE agents SET enabled_secrets=? WHERE id=?',
                               (json.dumps([n for n in json.loads(row['enabled_secrets']) if n != name]), row['id']))
        self.store.audit(identity['userid'], 'delete-secret', name)

    async def expand_secrets(self, agent_id, text, vm_id=None):
        """Replace {{secret:NAME}} with granted values and {{mcp_key}}/{{mcp_url}}/{{mcp_hosts}} with this agent's MCP export access
        for the VM at execution time; unknown or ungranted names fail closed."""
        names = set(SECRET_PLACEHOLDER.findall(text))
        mcp = set(MCP_PLACEHOLDER.findall(text))
        if not names and not mcp:
            return text
        values = {}
        if names:
            granted = await self.effective_secrets(await self.agent(agent_id))
            for name in names:
                row = self.store.one('SELECT value FROM secrets WHERE name=?', (name,)) if name in granted else None
                if not row:
                    raise PermissionError(f'Secret {name} is unknown or not granted to this agent')
                values[name] = self.store.open(row['value'])
        text = SECRET_PLACEHOLDER.sub(lambda match: values[match.group(1)], text)
        if mcp:
            from .mcp_export import export_hosts, export_url, vm_key
            values = {'key': vm_key(self, agent_id, vm_id) if 'key' in mcp else '', 'url': export_url(self),
                      'hosts': await asyncio.to_thread(export_hosts, self) if 'hosts' in mcp else ''}
            text = MCP_PLACEHOLDER.sub(lambda m: values[m.group(1)], text)
        return text

    async def providers(self, identity):
        if identity['type'] not in {1, 2}:
            raise PermissionError('Administrator required')
        rows = self.store.all('SELECT id,name,protocol,base_url,default_model,timeout_seconds FROM providers')
        if identity.get('_agent_id'):
            agent = await self.authorize(identity, identity['_agent_id'])
            allowed = await self.effective_providers(agent)
            rows = [row for row in rows if row['id'] in allowed]
        return rows

    async def provider_configuration(self, identity, agent_id):
        agent = await self.authorize(identity, agent_id)
        chain = await self.agent_chain(agent)
        allowed = await self.effective_providers(chain[-2]) if len(chain) > 1 else None
        return {'providers': await self.providers(identity), 'selected': sorted(self.selected_providers(agent)),
                'allowed': sorted(allowed) if allowed is not None else None}

    async def secret_configuration(self, identity, agent):
        chain = await self.agent_chain(agent)
        allowed = await self.effective_secrets(chain[-2]) if len(chain) > 1 else None
        names = self.secret_names()
        if identity.get('_agent_id'):
            names = [name for name in names if name in await self.effective_secrets(await self.agent(identity['_agent_id']))]
        return {'names': names, 'selected': sorted(self.selected_secrets(agent)),
                'allowed': sorted(allowed) if allowed is not None else None}

    async def affected_agents(self, agent_id):
        if not getattr(self, 'runtime', None):
            return [agent_id]
        agent = await self.agent(agent_id)
        domains = (await (await self.cloud_client(agent)).raw('listDomains', {'listall': True})).get('domain', [])
        scope = {agent['domain_id']}
        while children := {domain['id'] for domain in domains if domain.get('parentdomainid') in scope} - scope:
            scope |= children
        return [row['id'] for row in self.store.all('SELECT id,domain_id FROM agents') if row['domain_id'] in scope]

    @asynccontextmanager
    async def configuration_change(self, agent_ids):
        self.forget_domains()
        runtime = getattr(self, 'runtime', None)
        new_ids = set(agent_ids) - _CONFIGURING.get()
        token = None
        paused = False
        try:
            if runtime and new_ids:
                await runtime.pause_agents(new_ids)
                paused = True
            token = _CONFIGURING.set(_CONFIGURING.get() | new_ids)
            yield
        finally:
            self.forget_domains()
            # Resumed tasks must inherit the cleared transition context.
            if token is not None:
                _CONFIGURING.reset(token)
            if paused:
                await runtime.resume_agents(new_ids)

    def _skill_metadata(self, row, can_edit):
        builtin = bool(row.get('builtin'))
        return {key: row[key] for key in ('id', 'creator_agent_id', 'name', 'description', 'revision')} | {
            'builtin': builtin,
            'global_shared': row['global_revision'] == row['revision'],
            'shared_agent_ids': json.loads(row['shared_agent_ids']),
            'can_edit': False if builtin else can_edit}

    async def list_skills(self, identity):
        actor_id = identity.get('_agent_id')
        if actor_id:
            await self.agent(actor_id)
        elif identity.get('type') not in {1, 2}:
            raise PermissionError('A CloudStack administrator account is required')

        async def may_edit(creator_id):
            """Whether this caller may edit the creator's skills; None if the creator is out of reach."""
            try:
                creator = await self.agent(creator_id)
                if actor_id:
                    return actor_id in {a['id'] for a in await self.agent_chain(creator)}
                await self.authorize(identity, creator_id)
                return True
            except PermissionError:
                return None
            except CloudError as exc:
                if not exc.rejected:  # an outage says nothing about access
                    raise
                return None  # for example, the creator's domain was deleted in CloudStack

        # Each check is made once per call, however many skills one agent created. Nothing outlives the call.
        editable, ancestors, result = {}, None, []
        for row in self.store.all('SELECT id,creator_agent_id,name,description,revision,global_revision,shared_agent_ids,builtin FROM skills ORDER BY name,created,id'):
            global_shared, creator_id = row['global_revision'] == row['revision'], row['creator_agent_id']
            if creator_id not in editable:
                editable[creator_id] = await may_edit(creator_id)
            if editable[creator_id] is None and not global_shared:
                continue
            can_edit = bool(editable[creator_id])
            selected = actor_id in json.loads(row['shared_agent_ids'])
            if selected and not can_edit and not global_shared:
                if ancestors is None:
                    ancestors = {a['id'] for a in (await self.agent_chain(await self.agent(actor_id)))[:-1]}
                selected = creator_id in ancestors
            if can_edit or global_shared or selected:
                result.append(self._skill_metadata(row, can_edit))
        return result

    async def get_skill(self, identity, skill_id):
        metadata = next((s for s in await self.list_skills(identity) if s['id'] == skill_id), None)
        if not metadata:
            raise PermissionError('Skill is unavailable')
        row = self.store.one('SELECT * FROM skills WHERE id=?', (skill_id,))
        if not row or self._skill_metadata(row, metadata['can_edit']) != metadata:
            raise PermissionError('Skill changed; reload its current revision')
        shareable = []
        if metadata['can_edit']:
            if identity.get('_agent_id'):
                actor = await self.agent(identity['_agent_id'])
                domains = await self.domain_tree(await self.cloud_client(actor))
            else:
                native = await self.human_call(identity, 'listDomains', {'listall': 'true'})
                domains = {domain['id']: domain for domain in native.get('domain', [])}
            agents = self.store.all('SELECT id,name,domain_id,enabled FROM agents')
            revoked = {agent['domain_id'] for agent in agents if not agent['enabled']}
            ends = {agent['id']: agent['domain_id'] for agent in agents
                    if agent['id'] in {row['creator_agent_id'], APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT}}
            source = ends[row['creator_agent_id']]

            async def read(domain_id):
                return domains.get(domain_id)
            for target in agents:
                try:
                    path = [domain['id'] for domain in await ancestor_domains(
                        read, target['domain_id'], lambda domain: domain['id'] in ends.values())]
                except PermissionError:
                    continue
                if path[-1] == source != target['domain_id'] and not revoked & set(path):
                    shareable.append({'id': target['id'], 'name': target['name']})
        return metadata | {'text': self.store.open(row['text']), 'shareable_agents': shareable}

    async def skill_usage(self, identity, skill_id):
        """Count `get_skill` calls for `skill_id` across visible agents in the newest 2,000 runs."""
        await self.get_skill(identity, skill_id)
        visible_agents = {agent['id']: agent['name'] for agent in await self.visible_agents(identity)}
        scanned_limit = 2000
        if not visible_agents:
            return {'total': 0, 'by_agent': [], 'scanned_limit': scanned_limit, 'truncated': False}

        def scan():
            placeholders = ','.join('?' for _ in visible_agents)
            rows = self.store.all(
                f'SELECT agent_id,updated,created,events FROM chat_runs WHERE agent_id IN ({placeholders}) '
                'ORDER BY updated DESC LIMIT ?',
                (*visible_agents, scanned_limit + 1),
            )
            truncated = len(rows) > scanned_limit
            counts, last_used, total = {}, {}, 0
            for run in rows[:scanned_limit]:
                events = self.store.open(run['events'])
                if not isinstance(events, list):
                    continue
                fallback_ts = float(run['updated'] or run['created'] or 0)
                for event in events:
                    if not isinstance(event, dict) or event.get('type') != 'tool_call' or event.get('name') != 'get_skill':
                        continue
                    content = event.get('content')
                    if isinstance(content, str):
                        try:
                            content = json.loads(content)
                        except ValueError:
                            content = None
                    if not isinstance(content, dict) or content.get('skill_id') != skill_id:
                        continue
                    aid = run['agent_id']
                    total += 1
                    counts[aid] = counts.get(aid, 0) + 1
                    ts = event.get('started')
                    when = float(ts) if isinstance(ts, (int, float)) else fallback_ts
                    last_used[aid] = max(last_used.get(aid, 0.0), when)
            by_agent = sorted(
                [{'agent_id': aid, 'agent_name': visible_agents[aid], 'count': count, 'last_used': last_used[aid]}
                 for aid, count in counts.items()],
                key=lambda item: (-item['count'], -item['last_used'], item['agent_name']),
            )
            return {'total': total, 'by_agent': by_agent, 'scanned_limit': scanned_limit, 'truncated': truncated}

        return await asyncio.to_thread(scan)

    async def save_skill(self, identity, creator_agent_id, name, description, text, skill_id=None):
        if (not isinstance(name, str) or not name.strip() or len(name) > 100 or not name.isprintable()
                or not isinstance(description, str) or not description.strip() or len(description) > 500
                or not isinstance(text, str) or not text.strip() or len(text) > 60000 or '\x00' in text):
            raise ValueError('Supply a name (1–100 characters), short description (1–500), and full text (1–60000)')
        if skill_id:
            current = await self.get_skill(identity, skill_id)
            if current.get('builtin'):
                raise PermissionError(BUILTIN_SKILL_ERROR)
            if not current['can_edit'] or creator_agent_id != current['creator_agent_id']:
                raise PermissionError('Only the creator, its ancestors, or the human owner may edit a skill')
            if (name.strip(), description.strip(), text) == (current['name'], current['description'], current['text']):
                return self._skill_metadata(self.store.one('SELECT * FROM skills WHERE id=?', (skill_id,)), True)
        elif identity.get('_agent_id'):
            if identity['_agent_id'] != creator_agent_id:
                raise PermissionError('Create skills under your own agent identity')
            await self.agent(creator_agent_id)
        else:
            await self.authorize(identity, creator_agent_id)
        now = time.time()
        if skill_id:
            self.store.execute('UPDATE skills SET name=?,description=?,text=?,revision=revision+1,global_revision=NULL,updated=? WHERE id=?',
                               (name.strip(), description.strip(), self.store.seal(text), now, skill_id))
        else:
            skill_id = str(uuid.uuid4())
            self.store.execute('INSERT INTO skills(id,creator_agent_id,name,description,text,created,updated) VALUES(?,?,?,?,?,?,?)',
                               (skill_id, creator_agent_id, name.strip(), description.strip(), self.store.seal(text), now, now))
        self.store.audit(identity.get('_agent_id') or identity['userid'], 'save-skill', skill_id)
        return next(s for s in await self.list_skills(identity) if s['id'] == skill_id)

    async def share_skill(self, identity, skill_id, agent_ids):
        skill = await self.get_skill(identity, skill_id)
        if skill.get('builtin'):
            raise PermissionError(BUILTIN_SKILL_ERROR)
        if not skill['can_edit']:
            raise PermissionError('Only skill editors may change sharing')
        if (not isinstance(agent_ids, list) or any(not isinstance(a, str) for a in agent_ids)
                or not set(agent_ids) <= {a['id'] for a in skill['shareable_agents']}):
            raise PermissionError('Share only with selected descendants of the creator')
        self.store.execute('UPDATE skills SET shared_agent_ids=?,updated=? WHERE id=?',
                           (json.dumps(sorted(set(agent_ids))), time.time(), skill_id))
        self.store.audit(identity.get('_agent_id') or identity['userid'], 'share-skill', skill_id)
        return next(s for s in await self.list_skills(identity) if s['id'] == skill_id)

    async def approve_skill_global(self, identity, skill_id, revision):
        from .auth import Auth
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Global sharing requires explicit approval by the human platform administrator')
        current = await Auth(self).identity_from_session(identity.get('_session'))
        if current['type'] != 1 or current['userid'] != identity['userid']:
            raise PermissionError('A current human platform administrator session is required')
        skill = await self.get_skill(current, skill_id)
        if skill.get('builtin'):
            raise PermissionError(BUILTIN_SKILL_ERROR)
        if type(revision) is not int or skill['revision'] != revision:
            raise ValueError('Skill changed; review and approve its current revision')
        changed = self.store.execute('UPDATE skills SET global_revision=revision WHERE id=? AND revision=?', (skill_id, revision))
        if not changed:
            raise ValueError('Skill changed; review and approve its current revision')
        self.store.audit(current['userid'], 'approve-skill-global', skill_id, str(revision))
        return next(s for s in await self.list_skills(current) if s['id'] == skill_id)

    @staticmethod
    def _delete_skill_row(conn, skill_id, revision):
        if not conn.execute('DELETE FROM skills WHERE id=? AND revision=?', (skill_id, revision)).rowcount:
            raise ValueError('Skill changed; request approval for its current revision')

    async def delete_skill(self, identity, skill_id):
        from .auth import Auth
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Only the human platform administrator may delete a skill')
        current = await Auth(self).identity_from_session(identity.get('_session'))
        if current['type'] != 1 or current['userid'] != identity['userid']:
            raise PermissionError('A current human platform administrator session is required')
        skill = await self.get_skill(current, skill_id)
        if skill.get('builtin'):
            raise PermissionError(BUILTIN_SKILL_ERROR)
        with self.store.connect() as conn:
            self._delete_skill_row(conn, skill_id, skill['revision'])
        self.store.audit(current['userid'], 'delete-skill', skill_id, str(skill['revision']))

    async def request_skill_global(self, agent_id, skill_id, reason, **context):
        skill = await self.get_skill({'_agent_id': agent_id}, skill_id)
        if skill.get('builtin'):
            raise PermissionError(BUILTIN_SKILL_ERROR)
        if not skill['can_edit']:
            raise PermissionError('Only skill editors may request global sharing')
        params = {key: skill[key] for key in ('id', 'revision', 'name', 'description', 'text')}
        return await self.request_escalation(agent_id, 'Share skill globally: ' + skill['name'], reason,
                                             'shareSkillGlobally', params, **context)

    async def remove_skill(self, agent_id, skill_id, reason, **context):
        skill = await self.get_skill({'_agent_id': agent_id}, skill_id)
        if skill.get('builtin'):
            raise PermissionError(BUILTIN_SKILL_ERROR)
        params = {key: skill[key] for key in ('id', 'revision', 'name', 'description', 'text')}
        return await self.request_escalation(agent_id, 'Remove skill: ' + skill['name'], reason,
                                             'removeSkill', params, **context)

    def escalation_request_limit(self):
        row = self.store.one("SELECT value FROM platform_settings WHERE name='escalation_request_limit'")
        return int(row['value']) if row else 3

    def save_escalation_request_limit(self, identity, value):
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Platform administrator required')
        if type(value) is not int or value < 1:
            raise ValueError('Open escalation request limit must be a positive whole number')
        self.store.execute("INSERT INTO platform_settings VALUES('escalation_request_limit',?) "
                           'ON CONFLICT(name) DO UPDATE SET value=excluded.value', (str(value),))
        self.store.audit(identity['userid'], 'configure-escalation-request-limit')

    def run_slots(self):
        return run_slots(self.store)

    def save_run_slots(self, identity, value):
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Platform administrator required')
        if type(value) is not int or not RUN_SLOTS[0] <= value <= RUN_SLOTS[1]:
            raise ValueError(f'Runs at the same time must be a whole number from {RUN_SLOTS[0]} to {RUN_SLOTS[1]}')
        self.store.execute("INSERT INTO platform_settings VALUES('run_slots',?) "
                           'ON CONFLICT(name) DO UPDATE SET value=excluded.value', (str(value),))
        if runtime := getattr(self, 'runtime', None):
            runtime.resize_slots(value)
        self.store.audit(identity['userid'], 'configure-run-slots')

    async def escalation_access(self, agent):
        chain = await self.agent_chain(agent)
        selected = bool(agent['escalation_requests_enabled'])
        allowed = all(member['escalation_requests_enabled'] for member in chain[:-1])
        return {'selected': selected, 'allowed': allowed, 'enabled': selected and allowed}

    def _escalation_request(self, row, owner=False):
        # Agent-facing by default (redacted); the owner's decision view shows the exact params that will run.
        params = self.store.open(row['params'])
        shown = self.redact({**row, 'params': params, 'result': self.store.open(row['result']) if row['result'] else None})
        return {**shown, 'params': params} if owner else shown

    async def request_escalation(self, agent_id, description, reason, command, params, *, conversation_id, run_id, call_id):
        agent = await self.agent(agent_id)
        if not (await self.escalation_access(agent))['enabled']:
            raise PermissionError('Escalation requests are disabled by this agent or an ancestor')
        run = self.store.one('SELECT r.agent_id,r.conversation_id,c.human_id FROM chat_runs r '
                             "JOIN conversations c ON c.id=r.conversation_id WHERE r.id=? AND c.agent_id=? AND r.status='running'",
                             (run_id, agent_id))
        if (not run or run['agent_id'] != agent_id or run['conversation_id'] != conversation_id
                or not isinstance(call_id, str) or not call_id or len(call_id) > 512):
            raise PermissionError('Escalation request must belong to the active conversation')
        if not isinstance(command, str) or not NAME.fullmatch(command):
            raise ValueError('Use the exact native CloudStack command name')
        if (not isinstance(description, str) or not description.strip() or len(description) > 500
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 1000):
            raise ValueError('Supply a description (1–500 characters) and reason (1–1000 characters)')
        if command in {'shareSkillGlobally', 'removeSkill'}:
            if not isinstance(params, dict) or not isinstance(params.get('id'), str):
                raise ValueError('Invalid skill approval request')
            skill = await self.get_skill({'_agent_id': agent_id}, params['id'])
            if skill.get('builtin'):
                raise PermissionError(BUILTIN_SKILL_ERROR)
            if command == 'shareSkillGlobally' and not skill['can_edit']:
                raise PermissionError('Only skill editors may request global sharing')
            if params != {key: skill[key] for key in ('id', 'revision', 'name', 'description', 'text')}:
                raise ValueError('Review the exact current skill revision')
        elif command == 'grantGpuPolicy':
            if (not isinstance(params, dict) or set(params) != {'profiles', 'max_allocations'} or not isinstance(params['profiles'], list)
                    or not all(isinstance(p, dict) and isinstance(p.get('id'), str) for p in params['profiles'])
                    or params != await self._gpu_grant_params(run_id, [p['id'] for p in params['profiles']], params['max_allocations'])):
                raise ValueError('Review the exact host vGPU profiles')
        elif command == 'assignGpuDevices':
            ids = params.get('uuids') if isinstance(params, dict) and set(params) == {'uuids'} else None
            if (not isinstance(ids, list) or not 1 <= len(ids) <= 16 or ids != sorted(set(ids))
                    or not all(isinstance(u, str) and len(u) == 36 and str(uuid.UUID(u)) == u for u in ids)):
                raise ValueError('Name 1-16 unique sorted canonical host GPU device UUIDs')
        elif command == 'setShellImage':
            if not isinstance(params, dict) or set(params) != {'agent_id', 'additions', 'rendered'} or not isinstance(params['agent_id'], str):
                raise ValueError('Invalid shell image request')
            await self._shell_target(agent_id, params['agent_id'])
            additions = shell_image.normalize(params['additions'])
            if not additions or set(additions) - set(shell_image.APPROVAL_FIELDS) or params['rendered'] != shell_image.steps(additions, False):
                raise ValueError('Request only owner-approval fields with their exact rendered steps')
        else:
            validate(None, params)
        if len(json.dumps(params)) > (400000 if command in {'shareSkillGlobally', 'removeSkill'} else 65536):
            raise ValueError('Escalation parameters are too large')
        description, reason = self.redact(description.strip()), self.redact(reason.strip())
        now, request_id = time.time(), str(uuid.uuid4())
        with self.store.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            existing = conn.execute('SELECT * FROM escalation_requests WHERE run_id=? AND call_id=?',
                                    (run_id, call_id)).fetchone()
            if existing:
                row = dict(existing)
            else:
                setting = conn.execute("SELECT value FROM platform_settings WHERE name='escalation_request_limit'").fetchone()
                limit = int(setting['value']) if setting else 3
                count = conn.execute("SELECT COUNT(*) FROM escalation_requests WHERE agent_id=? AND status IN ('pending','applying')",
                                     (agent_id,)).fetchone()[0]
                if count >= limit:
                    raise OperationError('escalation', f'This agent already has {count} open escalation requests (limit {limit}); wait for a decision before requesting another.', run_id)
                conn.execute('INSERT INTO escalation_requests '
                             '(id,agent_id,conversation_id,run_id,call_id,human_id,command,description,reason,params,status,created,updated) '
                             "VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?,?)",
                             (request_id, agent_id, conversation_id, run_id, call_id, run['human_id'], command,
                              description, reason, self.store.seal(params), now, now))
                row = dict(conn.execute('SELECT * FROM escalation_requests WHERE id=?', (request_id,)).fetchone())
                self.push_wake.set()  # the push task runs once this request is committed
        if (row['command'], row['description'], row['reason'], self.store.open(row['params'])) != (command, description, reason, params):
            raise ValueError('Tool call already requested a different escalation')
        return self._escalation_request(row)

    async def list_escalation_requests(self, identity):
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Escalation decisions require the human platform administrator')
        now, session = time.monotonic(), identity.get('_session')
        cached = self._visible_domains.get(session)
        if not cached or cached[0] < now:
            domains = (await self.human_call(identity, 'listDomains', {'listall': 'true'})).get('domain', [])
            self._visible_domains = {key: value for key, value in self._visible_domains.items() if value[0] >= now}
            # Polled every second per tab; keep the TTL equal to the native session re-check interval.
            cached = self._visible_domains[session] = (now + NATIVE_POLL_SECONDS, {domain['id'] for domain in domains})
        visible = cached[1]
        # Every tab asks every second: decrypt the history again only when a row or the visible domains changed.
        key = (self.store.one('SELECT n FROM escalation_version')['n'], frozenset(visible), len(self._secrets))
        known = self._escalation_lists.get(identity['userid'])
        if not known or known[0] != key:
            known = self._escalation_lists[identity['userid']] = (key, [
                self._escalation_request(row, owner=True) for row in self.store.all(
                    'SELECT r.*,a.name AS agent_name,a.domain_id FROM escalation_requests r '
                    'JOIN agents a ON a.id=r.agent_id WHERE r.human_id=? ORDER BY r.created DESC',
                    (identity['userid'],)) if row['domain_id'] in visible])
        return list(known[1])

    async def decide_escalation(self, identity, request_id, approve):
        from .auth import Auth
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Escalation decisions require the human platform administrator')
        if type(approve) is not bool:
            raise ValueError('Approval must be a boolean')
        current = await Auth(self).identity_from_session(identity.get('_session'))
        if current['type'] != 1 or current['userid'] != identity['userid']:
            raise PermissionError('A current human platform administrator session is required')
        row = self.store.one('SELECT * FROM escalation_requests WHERE id=?', (request_id,))
        if not row or row['human_id'] != current['userid']:
            raise PermissionError('Escalation request is unavailable to this owner')
        agent = await self.authorize(current, row['agent_id'])
        if row['status'] != 'pending':
            return self._escalation_request(row)
        command, params = row['command'], self.store.open(row['params'])
        if command in {'grantGpuPolicy', 'assignGpuDevices'}:
            if approve and not (await self.escalation_access(agent))['enabled']:
                raise PermissionError('Escalation requests are disabled by this agent or an ancestor')
            if not self.store.execute("UPDATE escalation_requests SET status=?,updated=? WHERE id=? AND status='pending'",
                                      ('applying' if approve else 'deferred', time.time(), request_id)):
                return self._escalation_request(self.store.one('SELECT * FROM escalation_requests WHERE id=?', (request_id,)))
            status, result = 'deferred', None
            if approve:
                try:
                    result = (await self.gpu_assign_devices(current, agent, params['uuids']) if command == 'assignGpuDevices'
                              else {'applied': await self.gpu_apply_policy(current, await self.gpu_grant_plan(current, request_id))})
                    status = 'approved'
                except BaseException as exc:
                    status = ('failed' if isinstance(exc, (PermissionError, ValueError)) or isinstance(exc, CloudError) and exc.rejected
                              else 'uncertain')
                    result = {'error': self.redact(str(exc)) or 'GPU request interrupted'}
                    self.store.execute('UPDATE escalation_requests SET status=?,result=?,updated=? WHERE id=?',
                                       (status, self.store.seal(self.redact(result)), time.time(), request_id))
                    if not isinstance(exc, Exception):
                        self.store.audit(current['userid'], 'decide-escalation', request_id, status)
                        raise
                else:
                    self.store.execute('UPDATE escalation_requests SET status=?,result=?,updated=? WHERE id=?',
                                       (status, self.store.seal(self.redact(result)), time.time(), request_id))
            else:
                self.store.execute('UPDATE escalation_requests SET status=?,updated=? WHERE id=?', (status, time.time(), request_id))
            self.store.audit(current['userid'], 'decide-escalation', request_id, status)
            return self._escalation_request(self.store.one('SELECT * FROM escalation_requests WHERE id=?', (request_id,)))
        if command == 'setShellImage':
            if not self.store.execute("UPDATE escalation_requests SET status=?,updated=? WHERE id=? AND status='pending'",
                                      ('applying' if approve else 'deferred', time.time(), request_id)):
                return self._escalation_request(self.store.one('SELECT * FROM escalation_requests WHERE id=?', (request_id,)))
            status, result = 'deferred', None
            if approve:
                try:
                    if not (await self.escalation_access(agent))['enabled']:
                        raise PermissionError('Escalation requests are disabled by this agent or an ancestor')
                    target = await self._shell_target(row['agent_id'], params['agent_id'])
                    await self.authorize(current, target['id'])
                    spec = shell_image.merge(await self.shell_spec(target), shell_image.normalize(params['additions']))
                    status, result = 'approved', {'agent_id': target['id'], 'spec': spec}
                    sealed = self.store.seal(self.redact(result))
                    with self.store.connect() as conn:
                        conn.execute('UPDATE agents SET shell_image=? WHERE id=?',
                                     (json.dumps(spec, sort_keys=True) if spec else None, target['id']))
                        conn.execute('UPDATE escalation_requests SET status=?,result=?,updated=? WHERE id=?',
                                     (status, sealed, time.time(), request_id))
                except BaseException as exc:
                    status, result = 'failed', {'error': self.redact(str(exc)) or 'Shell image update interrupted'}
                    self.store.execute('UPDATE escalation_requests SET status=?,result=?,updated=? WHERE id=?',
                                       (status, self.store.seal(self.redact(result)), time.time(), request_id))
                    if not isinstance(exc, Exception):
                        self.store.audit(current['userid'], 'decide-escalation', request_id, status)
                        raise
            else:
                self.store.execute('UPDATE escalation_requests SET status=?,updated=? WHERE id=?', (status, time.time(), request_id))
            self.store.audit(current['userid'], 'decide-escalation', request_id, status)
            return self._escalation_request(self.store.one('SELECT * FROM escalation_requests WHERE id=?', (request_id,)))
        if command in {'shareSkillGlobally', 'removeSkill'}:
            if approve:
                if not (await self.escalation_access(agent))['enabled']:
                    raise PermissionError('Escalation requests are disabled by this agent or an ancestor')
                skill = await self.get_skill({'_agent_id': agent['id']}, params['id'])
                if skill.get('builtin'):
                    raise PermissionError(BUILTIN_SKILL_ERROR)
                if (command == 'shareSkillGlobally' and not skill['can_edit']
                        or params != {key: skill[key] for key in ('id', 'revision', 'name', 'description', 'text')}):
                    raise ValueError('Skill changed; request approval for its current revision')
            changed = False
            with self.store.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                pending = conn.execute("SELECT id FROM escalation_requests WHERE id=? AND status='pending'", (request_id,)).fetchone()
                if pending:
                    if approve:
                        if command == 'removeSkill':
                            self._delete_skill_row(conn, params['id'], params['revision'])
                        elif not conn.execute('UPDATE skills SET global_revision=revision WHERE id=? AND revision=?',
                                              (params['id'], params['revision'])).rowcount:
                            raise ValueError('Skill changed; request approval for its current revision')
                    changed = conn.execute(
                        "UPDATE escalation_requests SET status=?,result=?,updated=? WHERE id=? AND status='pending'",
                        ('approved' if approve else 'deferred',
                         self.store.seal({'skill_id': params['id'], 'revision': params['revision']}),
                         time.time(), request_id)).rowcount == 1
            if changed:
                self.store.audit(current['userid'], 'decide-escalation', request_id, 'approved' if approve else 'deferred')
            return self._escalation_request(self.store.one('SELECT * FROM escalation_requests WHERE id=?', (request_id,)))
        if approve:
            if not (await self.escalation_access(agent))['enabled']:
                raise PermissionError('Escalation requests are disabled by this agent or an ancestor')
            if not isinstance(command, str) or not NAME.fullmatch(command):
                raise ValueError('Use the exact native CloudStack command name')
            validate(None, params)
            apis = (await self.human_call(current, 'listApis', {'name': command})).get('api', [])
            metadata = next((api for api in apis if api.get('name') == command), None)
            if not metadata:
                raise PermissionError('Requested native API is unavailable to the approving administrator')
            validate(metadata, params)
            await check_host_memory(self, lambda name, args: self.human_call(current, name, args), command, params)
        status = 'applying' if approve else 'deferred'
        changed = self.store.execute("UPDATE escalation_requests SET status=?,updated=? WHERE id=? AND status='pending'",
                                     (status, time.time(), request_id))
        if changed and approve:
            result = {}
            try:
                result = await self.human_call(current, command, params)
                if result.get('jobid'):
                    self.store.execute('UPDATE escalation_requests SET result=?,updated=? WHERE id=?',
                                       (self.store.seal(self.redact(result)), time.time(), request_id))
                async def call(native_command, native_params):
                    response = await self.human_call(current, native_command, native_params)
                    if native_command == 'queryAsyncJobResult' and response.get('jobstatus') == 2:
                        failure = self.redact(response.get('jobresult', {}))
                        if isinstance(failure, dict) and 'errortext' in failure:
                            failure['errortext'] = self.redact(error_detail(failure['errortext'], params))
                        result.update(jobstatus=2, jobresult=failure)
                    return response
                result = await wait_for_job(call, result, lambda detail: self.redact(error_detail(detail, params)))
                status = 'approved'
            except BaseException as exc:
                # A lost response may hide an applied mutation; never dispatch this request twice.
                status = 'failed' if result.get('jobstatus') == 2 or isinstance(exc, CloudError) and exc.rejected else 'uncertain'
                result = {**result, 'error': self.redact(error_detail(str(exc), params)) or 'Native request interrupted; inspect state'}
                self.store.execute('UPDATE escalation_requests SET status=?,result=?,updated=? WHERE id=?',
                                   (status, self.store.seal(self.redact(result)), time.time(), request_id))
                if not isinstance(exc, Exception):
                    raise
            else:
                self.store.execute('UPDATE escalation_requests SET status=?,result=?,updated=? WHERE id=?',
                                   (status, self.store.seal(self.redact(result)), time.time(), request_id))
        if changed:
            self.store.audit(current['userid'], 'decide-escalation', request_id, status)
        return self._escalation_request(self.store.one('SELECT * FROM escalation_requests WHERE id=?', (request_id,)))

    async def owner_ssh_key_access(self, agent):
        chain = await self.agent_chain(agent)
        allowed = all(member['owner_ssh_key_enabled'] for member in chain[:-1])
        selected = bool(agent['owner_ssh_key_enabled'])
        return {'selected': selected, 'allowed': allowed, 'enabled': selected and allowed}

    def owner_ssh_key(self, identity):
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Owner SSH configuration requires a human platform administrator')
        row = self.store.one("SELECT value FROM platform_settings WHERE name='owner_ssh_public_key'")
        return row['value'] if row else ''

    async def save_owner_ssh_key(self, identity, public_key):
        import asyncssh
        self.owner_ssh_key(identity)
        if not isinstance(public_key, str) or len(public_key) > 16384 or 'PRIVATE KEY' in public_key:
            raise ValueError('Use an SSH public key')
        try:
            value = asyncssh.import_public_key(public_key.strip()).export_public_key().decode().strip() if public_key.strip() else ''
        except (ValueError, asyncssh.KeyImportError):
            raise ValueError('Use an SSH public key') from None
        self.store.execute("INSERT INTO platform_settings VALUES('owner_ssh_public_key',?) "
                           'ON CONFLICT(name) DO UPDATE SET value=excluded.value', (value,))
        self.store.audit(identity['userid'], 'configure-owner-ssh-key')

    async def activity(self, identity, agent_id, level='', limit=50):
        """Newest-first CloudStack events of the agent's own domain (not subdomains) merged with hub audit rows
        naming the agent as actor or target. CloudStack stays the source of truth: events are read live with the
        human's own session, which authorize() has already shown can see the domain; nothing is copied."""
        agent = await self.authorize(identity, agent_id)
        params = {'domainid': agent['domain_id'], 'isrecursive': 'false', 'listall': 'true',
                  'page': 1, 'pagesize': limit + 1}
        if level:
            params['level'] = level
        events = (await self.human_call(identity, 'listEvents', params)).get('event', [])
        audits = self.store.all('SELECT * FROM audit WHERE actor=? OR target=? ORDER BY created DESC,id DESC LIMIT ?',
                                (agent_id, agent_id, limit + 1))
        return merge_activity(events, audits, limit, self.redact)

    async def vm_overview(self, identity, agent_id):
        agent = await self.authorize(identity, agent_id)
        result = await (await self.cloud_client(agent)).raw('listVirtualMachines', {'listall': True})
        base = self.dashboard_url(identity)
        access = {row['vm_id']: row for row in self.store.all('SELECT vm_id,username,port FROM vm_access')}
        machines = []
        for vm in result.get('virtualmachine', []):
            record = access.get(vm['id'])
            nics = vm.get('nic', [])
            nic = next((item for item in nics if item.get('isdefault')), nics[0] if nics else {})
            machines.append({key: vm.get(key) for key in ('id', 'name', 'displayname', 'state')} | {
                'address': nic.get('ipaddress'), 'username': record['username'] if record else None,
                'port': record['port'] if record else 22,
                'cloudstack_url': base + '#/vm/' + quote(vm['id'], safe='') if base else ''})
        return machines

    def register_terminal_session(self, session):
        self._terminal_sessions[id(session)] = session

    def unregister_terminal_session(self, session):
        self._terminal_sessions.pop(id(session), None)

    def close_user_terminal_sessions(self, user_id):
        for sid, session in list(self._terminal_sessions.items()):
            if getattr(session, 'user_id', None) == user_id:
                try:
                    session.close()
                except Exception:
                    pass
                self._terminal_sessions.pop(sid, None)

    def close_agent_terminal_sessions(self, agent_id, reason, keep=None):
        """End the other hub views of an agent's lasting session (never a VM terminal) and tell each why."""
        for sid, session in list(self._terminal_sessions.items()):
            if session is not keep and getattr(session, 'agent', False) and session.vm_id == agent_id:
                self._terminal_sessions.pop(sid, None)
                session.end(reason)

    def close_all_terminal_sessions(self):
        for sid, session in list(self._terminal_sessions.items()):
            try:
                session.close()
            except Exception:
                pass
            self._terminal_sessions.pop(sid, None)

    async def target_vm(self, identity, vm_id):
        record = self.store.one('SELECT * FROM vm_access WHERE vm_id=?', (vm_id,))
        if not record or not record['host_key']:
            raise ValueError('Managed SSH credentials and a trusted host key are required')
        if record['username'] == 'root':
            raise ValueError('Root SSH identities are forbidden')
        agent = await self.authorize(identity, record['owner_agent'])
        address, vm = await self.vm_address(agent, vm_id)
        return address, record, vm

    async def vm_address(self, agent, vm_id):
        cloud = await self.cloud_client(agent)
        response = await cloud.raw('listVirtualMachines', {'id': vm_id, 'listall': True})
        machines = response.get('virtualmachine', [])
        vm = next((item for item in machines if item.get('id') == vm_id), None)
        if not vm:
            raise PermissionError('VM is not accessible or does not exist')
        state = vm.get('state', '').lower()
        if state != 'running':
            raise ValueError(f"VM is {vm.get('state', 'not running')}; must be Running to connect")
        nics = vm.get('nic', [])
        nic = next((item for item in nics if item.get('isdefault')), nics[0] if nics else {})
        ip_str = nic.get('ipaddress', '')
        try:
            address = ipaddress.ip_address(ip_str)
        except ValueError:
            raise PermissionError('VM has no valid IP address') from None
        networks = [ipaddress.ip_network(value.strip())
                    for value in self.settings.ssh_networks.split(',') if value.strip()]
        if (address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified
                or not any(address in network for network in networks)):
            raise PermissionError('VM address is outside approved guest networks')
        local_routes = Path('/proc/net/fib_trie')
        try:
            local_ips = re.findall(r'\|-- ([0-9.]+)\n\s+/32 host LOCAL',
                                   await asyncio.to_thread(local_routes.read_text))
            if str(address) in local_ips:
                raise PermissionError('Host addresses cannot be guest SSH targets')
        except FileNotFoundError:
            pass
        return str(address), vm

    async def vm_console_url(self, identity, vm_id):
        # CloudStack authorizes the signed-in human for this VM; tickets are short-lived, so fetch per use.
        result = (await self.human_call(identity, 'createConsoleEndpoint', {'virtualmachineid': vm_id})).get('consoleendpoint', {})
        url = result.get('url', '')
        try:
            parsed = urlparse(url) if isinstance(url, str) else None
            valid = (parsed is not None and parsed.scheme in {'https', 'http'} and parsed.hostname
                     and parsed.port != 0 and parsed.username is None and parsed.password is None
                     and not any(c.isspace() or ord(c) < 32 for c in url) and '\\' not in url)
        except ValueError:
            valid = False
        if not result.get('success') or not valid:
            raise ValueError('Console unavailable: ' + str(result.get('details') or 'CloudStack returned no console URL'))
        return url

    async def open_vm_terminal_connection(self, identity, vm_id):
        return await self.open_vm_connection(identity, vm_id, 'open-vm-terminal')

    async def open_vm_connection(self, identity, vm_id, operation=None):
        # Shared by the terminal and file browser: native authorization, managed key, pinned host key.
        address, record, vm = await self.target_vm(identity, vm_id)
        if operation:
            self.store.audit(identity['userid'], operation, vm_id)
        return await self.ssh_connect(address, record), vm

    async def ssh_connect(self, address, record, **options):
        import asyncssh
        return await asyncssh.connect(
            address, port=record['port'], username=record['username'],
            client_keys=[asyncssh.import_private_key(self.store.open(record['private_key']))],
            known_hosts=([asyncssh.import_public_key(record['host_key'])], [], []),
            config=None, agent_path=None, preferred_auth=['publickey'],
            connect_timeout=10, login_timeout=10, **options,
        )

    def agent_shell_hosts(self):
        """Managed, SSH-ready VMs allowed to host agent shells: owned by Global Admin or the root Main Agent."""
        return [row['vm_id'] for row in self.store.all(
            "SELECT vm_id FROM vm_access WHERE host_key IS NOT NULL AND username<>'root' AND vm_id NOT LIKE 'pending-%' "
            'AND owner_agent IN (?,?)', SHELL_HOST_OWNERS)]

    async def tagged_shell_hosts(self):
        """Eligible VMs carrying the CloudStack tag, as seen by the agents allowed to own a host."""
        eligible = set(self.agent_shell_hosts())
        if not eligible:
            return []
        found = set()
        for owner in SHELL_HOST_OWNERS:
            try:
                agent = await self.agent(owner)
                tags = (await (await self.cloud_client(agent)).raw(
                    'listTags', {'key': SHELL_TAG, 'resourcetype': 'UserVm', 'listall': True})).get('tag', [])
            except Exception:
                continue
            found |= {tag.get('resourceid') for tag in tags if tag.get('key') == SHELL_TAG} & eligible
        return sorted(found)

    async def agent_shell_host(self, fresh=False):
        """The Platform setting if still eligible, else the single tagged eligible VM; '' when none, error when ambiguous."""
        row = self.store.one("SELECT value FROM platform_settings WHERE name='agent_shell_host'")
        if row and row['value'] in self.agent_shell_hosts():
            return row['value']
        cached = getattr(self, '_shell_tagged', None)
        if fresh or not cached or time.monotonic() - cached[0] > 30:
            cached = self._shell_tagged = (time.monotonic(), await self.tagged_shell_hosts())
        if len(cached[1]) > 1:
            raise ValueError('Several agent shell hosts tagged; pick one in Platform settings')
        return cached[1][0] if cached[1] else ''

    def save_agent_shell_host(self, identity, vm_id):
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Platform settings require platform administrator')
        if vm_id and vm_id not in self.agent_shell_hosts():
            raise ValueError('Agent shell host must be a managed VM owned by Global Admin or the root Main Agent')
        self.store.execute("INSERT INTO platform_settings VALUES('agent_shell_host',?) "
                           'ON CONFLICT(name) DO UPDATE SET value=excluded.value', (vm_id or '',))
        self.store.audit(identity['userid'], 'configure-agent-shell-host', vm_id or '')

    def shell_share_logins(self):
        row = self.store.one("SELECT value FROM platform_settings WHERE name='shell_share_logins'")
        return not row or row['value'] != '0'

    def shell_home_gib(self):
        row = self.store.one("SELECT value FROM platform_settings WHERE name='shell_home_gib'")
        return int(row['value']) if row else SHELL_HOME_GIB[2]

    def save_agent_shell_storage(self, identity, share_logins, home_gib):
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Platform settings require platform administrator')
        low, high, _ = SHELL_HOME_GIB
        if type(home_gib) is not int or not low <= home_gib <= high:
            raise ValueError(f'Agent shell home size must be a whole number of GiB from {low} to {high}')
        for name, value in (('shell_share_logins', '1' if share_logins else '0'), ('shell_home_gib', str(home_gib))):
            self.store.execute('INSERT INTO platform_settings VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value', (name, value))
        self.store.audit(identity['userid'], 'configure-agent-shell-storage', f'{int(bool(share_logins))} {home_gib}')

    async def shell_secrets(self, agent):
        """Granted secrets as env-file entries plus a salt-free fingerprint of names and update times (never values).

        A secret an env file cannot hold (reserved or colliding name, multi-line value) is skipped and named in `skipped`.
        """
        granted = await self.effective_secrets(agent)
        env, skipped, marks = {}, [], []
        for row in self.store.all('SELECT name,value,updated FROM secrets ORDER BY name'):
            if row['name'] not in granted:
                continue
            value = self.store.open(row['value'])
            if SHELL_RESERVED.fullmatch(row['name']) or any(c in value for c in '\n\r\0'):
                skipped.append(row['name'])
                continue
            env[row['name']] = value
            marks.append([row['name'], row['updated']])
        return env, skipped, marks

    @staticmethod
    def _parse_skill_file(path):
        header, sep, text = path.read_text().partition('\nText:\n')
        if not sep:
            raise ValueError(f'Missing Text section in built-in skill {path.name}')
        fields = {}
        for line in header.splitlines():
            if line.startswith('Name:'):
                fields['name'] = line.partition(':')[2].strip()
            elif line.startswith('Description:'):
                fields['description'] = line.partition(':')[2].strip()
        if not fields.get('name') or not fields.get('description') or not text.strip():
            raise ValueError(f'Incomplete built-in skill {path.name}')
        return fields['name'], fields['description'], text.strip()

    def sync_builtin_skills(self):
        """Upsert shipped read-only global skills under Main Agent, bumping revision only when content changes."""
        if not self.store.one('SELECT 1 FROM agents WHERE id=?', (APP_ROOT_AGENT,)):
            return []
        now = time.time()
        synced = []
        for path in sorted((Path(__file__).parent / 'skills').glob('*.md')):
            name, description, text = self._parse_skill_file(path)
            default_id = f'builtin-{path.stem}'
            existing = self.store.one('SELECT * FROM skills WHERE id=?', (default_id,))
            if not existing and path.stem == 'agent-shell-host':
                existing = self.store.one(
                    'SELECT * FROM skills WHERE creator_agent_id=? AND name=? ORDER BY builtin DESC, created ASC LIMIT 1',
                    (APP_ROOT_AGENT, name),
                )
            if existing:
                skill_id = existing['id']
                if existing['name'] != name or existing['description'] != description or self.store.open(existing['text']) != text:
                    revision = existing['revision'] + 1
                    self.store.execute(
                        "UPDATE skills SET name=?,description=?,text=?,revision=?,global_revision=?,shared_agent_ids='[]',builtin=1,updated=? WHERE id=?",
                        (name, description, self.store.seal(text), revision, revision, now, skill_id))
                elif not existing.get('builtin') or existing['global_revision'] != existing['revision']:
                    self.store.execute('UPDATE skills SET builtin=1,global_revision=revision,updated=? WHERE id=?',
                                       (now, skill_id))
            else:
                skill_id = default_id
                self.store.execute(
                    "INSERT INTO skills(id,creator_agent_id,name,description,text,revision,global_revision,shared_agent_ids,builtin,created,updated) "
                    "VALUES(?,?,?,?,?,1,1,'[]',1,?,?)",
                    (skill_id, APP_ROOT_AGENT, name, description, self.store.seal(text), now, now))
            synced.append(self._skill_metadata(self.store.one('SELECT * FROM skills WHERE id=?', (skill_id,)), False))
        synced_ids = {s['id'] for s in synced}
        for row in self.store.all('SELECT id FROM skills WHERE builtin=1'):
            if row['id'] not in synced_ids:
                self.store.execute('DELETE FROM skills WHERE id=?', (row['id'],))
        return synced

    async def install_agent_shell_skill(self, identity):
        """Sync shipped built-in skills and return the agent-shell-host skill."""
        if identity.get('_agent_id') or identity.get('type') != 1:
            raise PermissionError('Platform settings require platform administrator')
        skills = self.sync_builtin_skills()
        skill = next((s for s in skills if s['name'] == 'agent-shell-host'), None)
        if not skill:
            raise ValueError('Built-in agent-shell-host skill is unavailable')
        return skill

    async def open_agent_shell(self, identity, agent_id, progress=None):
        """Connect to the shell host and ensure the agent's container; returns (connection, fixed exec command).

        The hub's managed key runs fixed docker commands only; the human is authorized for the agent, never the host VM.
        """
        if not isinstance(agent_id, str) or not SHELL_AGENT.fullmatch(agent_id):
            raise ValueError('Invalid agent')
        agent = await self.authorize(identity, agent_id)
        host = await self.agent_shell_host(fresh=True)
        record = host and self.store.one('SELECT * FROM vm_access WHERE vm_id=?', (host,))
        if not record:
            raise ValueError('No agent shell host is configured')
        self.store.audit(identity['userid'], 'open-agent-shell', agent_id)
        address, _ = await self.vm_address(await self.agent(record['owner_agent']), host)
        conn = await self.ssh_connect(address, record, keepalive_interval=15, keepalive_count_max=3)  # notice a dead link
        try:
            await self.ensure_agent_shell(conn, agent, progress=progress, created_by=identity['userid'])
            await self.shell_tunnel.follow(host)
            if reason := await self.shell_tunnel.wait_ready():
                (progress or (lambda text: None))(f'MCP tunnel unavailable: {reason}; re-run the agent-shell-host setup')
        except BaseException:
            conn.close()
            raise
        return conn, (f'sudo -n docker exec -it --detach-keys {shlex.quote(shell_image.DETACH_KEYS)} -u dev -w /home/dev ws-{agent_id} '
                      f'bash -lc {shlex.quote(shell_image.ATTACH)}')

    async def ensure_agent_shell(self, conn, agent, key_id=None, token=None, progress=None, *, created_by=None):
        """Idempotently build the agent's image, create or start its container; the token travels only over SSH stdin.

        One lock per agent so two tabs never build or create twice. A container whose image differs from the expected
        one (spec change, base rebuild) is recreated; the home volume stays.
        """
        from .mcp_export import shell_key
        lock = self._shell_locks.setdefault(agent['id'], asyncio.Lock())
        if lock.locked() and progress:
            progress('Waiting for another build of this agent image…')
        async with lock:
            if key_id is None:
                key_id, token = shell_key(self, agent['id'], created_by or agent['id'])
            await self._ensure_agent_shell(conn, agent, key_id, token, progress or (lambda text: None))

    async def _ensure_agent_shell(self, conn, agent, key_id, token, progress):
        async def docker(*args, run=False, input=None):
            command = 'sudo -n ' + ' '.join(shlex.quote(a) for a in (args if run else ('docker', *args)))
            return await conn.run(command, input=input, check=False)
        base = await docker('image', 'inspect', '-f', '{{.Id}}', SHELL_IMAGE)
        network = await docker('network', 'inspect', '-f', '{{(index .IPAM.Config 0).Gateway}}', SHELL_NETWORK)
        if base.returncode or network.returncode or not network.stdout.strip():
            raise RuntimeError('Agent shell host is not set up: run the agent-shell-host skill')
        url = f"http://{network.stdout.strip()}:{SHELL_TUNNEL_PORT}/mcp/{agent['id']}"  # the hub's reverse SSH forward on the bridge gateway
        dockerfile = shell_image.render(await self.shell_spec(agent))
        image = SHELL_IMAGE
        image_id = base.stdout.strip()
        built = False
        if dockerfile:
            image = shell_image.tag(agent['id'], dockerfile, image_id)
            found = await docker('image', 'inspect', '-f', '{{.Id}}', image)
            if found.returncode:
                progress('Building image…')
                try:
                    async with asyncio.timeout(SHELL_BUILD_SECONDS):
                        result = await docker('timeout', str(SHELL_BUILD_SECONDS), 'docker', 'build', '-t', image, '-', run=True, input=dockerfile)
                except Exception as exc:  # timeout and connection loss
                    raise RuntimeError(f'Image build failed or timed out after {SHELL_BUILD_SECONDS // 60} minutes: {exc}'[:300]) from exc
                if result.returncode:
                    raise RuntimeError('Image build failed: ' + ((result.stderr or result.stdout or '').strip()[-SHELL_ERROR_CHARS:]))
                found = await docker('image', 'inspect', '-f', '{{.Id}}', image)
                built = True
            image_id = found.stdout.strip()
        progress('Starting container…')
        name, env_file = 'ws-' + agent['id'], f"{SHELL_ENV_DIR}/{agent['id']}.env"
        share, gib = self.shell_share_logins(), self.shell_home_gib()
        secrets, skipped, marks = await self.shell_secrets(agent)
        # names and timestamps only; '--init' stands for the run options, so containers created without it are recreated
        config = hashlib.sha256(json.dumps([marks, share, gib, url, '--init']).encode()).hexdigest()[:32]
        inspect_format = '{{.State.Running}} {{index .Config.Labels "dirigentenstab.key"}} {{.Image}} {{index .Config.Labels "dirigentenstab.config"}}'
        found = await docker('inspect', '-f', inspect_format, name)
        state = found.stdout.split() if not found.returncode else None
        if state and state[0] != 'true':  # a stopped container on a legacy home (root bind or plain volume) is recreated so the home gets migrated
            volume = await docker('volume', 'inspect', '-f', '{{index .Options "device"}}', f"ws-home-{agent['id']}")
            if volume.returncode or volume.stdout.strip() != f"{SHELL_HOMES}/{agent['id']}.mnt/{SHELL_HOME_DIR}":
                state = state[:3] + ['']
        if state and state[1:2] == [key_id] and state[2:3] == [image_id] and state[3:4] == [config]:  # revoked key, new image, changed secrets or storage settings recreate
            if state[0] != 'true':  # a host reboot may have dropped the loop mount: remount before Docker binds the home
                await self._mount_shell_image(docker, f"{SHELL_HOMES}/{agent['id']}.img", f"{SHELL_HOMES}/{agent['id']}.mnt", True)
            if state[0] != 'true' and (started := await docker('start', name)).returncode:
                raise RuntimeError('Could not start the agent shell: ' + (started.stderr or '').strip()[:200])
            if built:
                await self._prune_shell_images(docker, agent['id'], image)
            return
        if state:
            if state[0] == 'true':
                progress('New session: the shell image or its settings changed')
            await docker('rm', '-f', name)
        progress('Preparing home…')
        await self._ensure_shell_home(docker, agent['id'], gib, progress)
        written = await docker('install', '-D', '-m', '600', '/dev/stdin', env_file, run=True,
                               input=f'DIRIGENTENSTAB_MCP_URL={url}\nDIRIGENTENSTAB_MCP_KEY={token}\n'
                                     + ''.join(f'{key}={value}\n' for key, value in secrets.items()))
        slug = re.sub(r'[^a-z0-9]+', '-', agent['name'].lower()).strip('-')[:32] or 'agent'
        created = written if written.returncode else await docker(
            'run', '-d', '--init', '--name', name, '--hostname', slug, '--restart', 'unless-stopped', '--network', SHELL_NETWORK,
            '--label', 'dirigentenstab.key=' + key_id, '--label', 'dirigentenstab.config=' + config, '--env-file', env_file,
            '--label', 'dirigentenstab.grants=' + ','.join(shell_image.grants(marks, share)),
            '-v', f"ws-home-{agent['id']}:/home/dev",
            *(['-v', f'{SHELL_LOGINS_VOLUME}:/home/dev/.logins', '-e', 'DIRIGENTENSTAB_SHARED_LOGINS=1'] if share else []),
            image)
        if created.returncode and not written.returncode:  # a concurrent open may have created it first
            again = await docker('inspect', '-f', inspect_format, name)
            state = again.stdout.split() if not again.returncode else None
            if state and state[1:2] == [key_id]:
                created = SimpleNamespace(returncode=0, stderr='')
                if state[0] != 'true':
                    created = await docker('start', name)
        if created.returncode:
            raise RuntimeError('Could not create the agent shell: ' + (created.stderr or '').strip()[:200])
        await self._prune_shell_images(docker, agent['id'], image)
        if skipped:
            progress('Not exported to the shell (reserved name or multi-line value): ' + ', '.join(skipped))

    async def _shell_host(self, docker, *args, what):
        result = await docker(*args, run=True)
        if result.returncode:
            raise RuntimeError(f'{what}: ' + (result.stderr or result.stdout or '').strip()[:200])
        return result

    async def _mount_shell_image(self, docker, path, where, persist):
        """Loop-mount a home image (Docker's local driver cannot) and make sure the home directory exists inside it.

        persist adds an fstab entry. The directory is created once, owned like the filesystem root; a root that still holds
        files (phase-3 first layout, or a copied plain volume) has them moved into it, skipping lost+found, so an interrupted
        move resumes on the next call.
        """
        await self._shell_host(docker, 'install', '-d', where, what='Could not create the home mount point')
        await self._shell_host(docker, 'sh', '-c', 'mountpoint -q "$1" || { '
                               + ('grep -qsF " $1 " /etc/fstab || echo "$0 $1 ext4 loop,nofail 0 0" >> /etc/fstab; mount "$1"; '
                                  if persist else 'mount -o loop "$0" "$1"; ') + '}', path, where, what='Could not mount the home image')
        await self._shell_host(
            docker, 'sh', '-c',
            f'd="$0/{SHELL_HOME_DIR}"; [ -d "$d" ] || {{ mkdir -p "$d.tmp" && chown --reference="$0" "$d.tmp" && '
            f'chmod --reference="$0" "$d.tmp" && find "$0" -mindepth 1 -maxdepth 1 ! -name lost+found ! -name {SHELL_HOME_DIR}.tmp '
            f'-exec mv -t "$d.tmp" {{}} + && mv "$d.tmp" "$d"; }}', where, what='Could not prepare the home directory')

    async def _ensure_shell_home(self, docker, agent_id, gib, progress):
        """Give the agent a fixed-size ext4 home (sparse image, loop-mounted by the hub and exposed as a bind volume). Container must be removed.

        Plain phase-1 volumes are copied into a new image first and replaced only after the copy succeeded; a larger
        setting grows the image offline, never shrinks it.
        """
        volume, img, tmp, size = f'ws-home-{agent_id}', f'{SHELL_HOMES}/{agent_id}.img', f'{SHELL_HOMES}/{agent_id}.img.new', f'{gib}G'

        async def host(*args, what):
            return await self._shell_host(docker, *args, what=what)

        async def remapped(file):  # the container's dev (uid 1000) is base+1000 on the host under userns-remap
            out = await docker('awk', '-F:', '$1=="dockremap"{print $2; exit}', file, run=True)
            return int(out.stdout.strip() if (out.stdout or '').strip().isdigit() else 0) + SHELL_HOME_UID

        async def make(path):
            owner = f'{await remapped("/etc/subuid")}:{await remapped("/etc/subgid")}'
            await host('install', '-d', '-m', '700', SHELL_HOMES, what='Could not create the homes directory')
            await host('rm', '-f', path, f'{path}.resize', what='Could not clear the home image')
            try:
                await host('truncate', '-s', size, path, what='Could not create the home image')
                await host('chmod', '600', path, what='Could not create the home image')
                await host('mkfs.ext4', '-q', '-F', '-E', f'root_owner={owner}', path,
                           what='Could not format the home image (is e2fsprogs installed on the shell host?)')
            except BaseException:
                await docker('rm', '-f', path, run=True)
                raise

        mnt = f'{SHELL_HOMES}/{agent_id}.mnt'
        source = f'{mnt}/{SHELL_HOME_DIR}'

        async def mount(path, where, persist):
            await self._mount_shell_image(docker, path, where, persist)

        async def unmount(where):
            await host('sh', '-c', '! mountpoint -q "$0" || umount "$0"', where, what='Could not unmount the home image')

        async def attach(name):
            await host('docker', 'volume', 'create', '--driver', 'local', '--opt', 'type=none', '--opt', 'o=bind',
                       '--opt', f'device={source}', name, what='Could not create the home volume')

        found = await docker('volume', 'inspect', '-f', '{{index .Options "device"}}', volume)
        device = found.stdout.strip() if not found.returncode else None
        if device is not None and device not in {source, mnt, '', '<no value>', '<nil>'}:
            raise RuntimeError(f'Home volume {volume} uses an unexpected device')
        if device in {source, mnt} or device is None:
            if (await docker('test', '-f', img, run=True)).returncode:
                await make(img)
            marker = f'{img}.resize'
            have = int((await host('stat', '-c', '%s', img, what='Could not inspect the home image')).stdout.strip() or 0)
            resize_pending = (await docker('test', '-f', marker, run=True)).returncode == 0
            if have < gib << 30 or resize_pending:  # grow only, offline
                progress('Growing home…')
                await unmount(mnt)
                await host('touch', marker, what='Could not record home resize state')
                resizing = False
                try:
                    if have < gib << 30:
                        await host('truncate', '-s', size, img, what='Could not grow the home image')
                    if (await docker('e2fsck', '-fy', img, run=True)).returncode > 1:
                        raise RuntimeError('Home filesystem check failed')
                    resizing = True
                    await host('resize2fs', img, what='Could not resize the home filesystem')
                    await host('rm', '-f', marker, what='Could not clear home resize state')
                except BaseException:
                    if not resizing and have < gib << 30:
                        with suppress(Exception):
                            if (await docker('truncate', '-s', str(have), img, run=True)).returncode == 0 and not resize_pending:
                                await docker('rm', '-f', marker, run=True)
                    raise
            await mount(img, mnt, True)  # also after a host reboot that dropped the mount
            if device == mnt:  # first layout bound the filesystem root itself
                await host('docker', 'volume', 'rm', volume, what='Could not replace the home volume')
            if device in {None, mnt}:
                await attach(volume)
            return
        progress('Migrating home to a size-limited volume…')
        staging, scratch = volume + '-new', mnt + '.new'
        await docker('volume', 'rm', staging)
        await make(tmp)
        try:
            await mount(tmp, scratch, False)
            await host('docker', 'volume', 'create', '--driver', 'local', '--opt', 'type=none', '--opt', 'o=bind',
                       '--opt', f'device={scratch}/{SHELL_HOME_DIR}', staging, what='Could not create the home volume')
            await host('docker', 'run', '--rm', '--network', 'none', '--user', '0', '--entrypoint', 'cp',
                       '-v', f'{volume}:/from', '-v', f'{staging}:/to', SHELL_IMAGE, '-a', '/from/.', '/to/',
                       what='Could not copy the old home')
        except BaseException:
            await docker('volume', 'rm', staging)
            await docker('sh', '-c', '! mountpoint -q "$0" || umount "$0"', scratch, run=True)
            await docker('rm', '-f', tmp, run=True)
            raise
        await host('docker', 'volume', 'rm', staging, what='Could not finish the home migration')
        await unmount(scratch)
        await host('rmdir', scratch, what='Could not finish the home migration')
        await host('mv', '-f', tmp, img, what='Could not finish the home migration')
        await host('docker', 'volume', 'rm', volume, what='Could not replace the old home volume')  # only after the copy succeeded
        await mount(img, mnt, True)
        await attach(volume)

    async def _prune_shell_images(self, docker, agent_id, keep):
        """Remove this agent's other derived tags once the container no longer uses them."""
        listed = await docker('image', 'ls', '--format', '{{.Repository}}:{{.Tag}}', f'dirigentenstab-shell-{agent_id.lower()}')
        for old in (listed.stdout or '').split():
            if old != keep and old.startswith(f'dirigentenstab-shell-{agent_id.lower()}:'):
                await docker('image', 'rm', old)

    async def configure_agent(self, actor_id, target_id, settings=None):
        identity = await self.execution_identity(actor_id, actor_id)
        target = await self.authorize(identity, target_id)
        if actor_id != target_id:
            chain = await self.agent_chain(target)
            if actor_id != GLOBAL_ADMIN_AGENT and actor_id not in {member['id'] for member in chain[:-1]}:
                raise PermissionError('Only an ancestor agent may configure descendants')
        if settings is None:
            from .mcp import MCP
            providers = await self.provider_configuration(identity, target_id)
            mcp = await MCP(self).configuration(identity, target_id)
            key_access = await self.owner_ssh_key_access(target)
            owner_key = (self.store.one("SELECT value FROM platform_settings WHERE name='owner_ssh_public_key'")
                         if key_access['enabled'] else None)
            return {'agent': {key: target[key] for key in ('id', 'name', 'provider_id', 'model', 'instructions',
                    'thinking', 'compaction_provider_id', 'compaction_model', 'auto_compact_percent', 'context_window',
                    'max_output_tokens')},
                    'enabled_providers': providers['selected'], 'allowed_providers': providers['allowed'],
                    'providers': providers['providers'], 'mcp_servers': mcp['servers'],
                    'secrets': await self.secret_configuration(identity, target),
                    'escalation_access': await self.escalation_access(target),
                    'owner_ssh_key_access': key_access, 'owner_ssh_public_key': owner_key['value'] if owner_key else None}
        if not isinstance(settings, dict) or not settings:
            raise ValueError('Supply agent settings')
        allowed = {'provider_id', 'model', 'instructions', 'thinking', 'compaction_provider_id',
                   'compaction_model', 'auto_compact_percent', 'context_window', 'max_output_tokens', 'enabled_providers', 'enabled_mcp_servers', 'enabled_secrets', 'mcp_tools', 'owner_ssh_key_enabled', 'escalation_requests_enabled'}
        if set(settings) - allowed:
            raise ValueError('Unsupported agent setting')
        if actor_id == target_id and set(settings) != {'instructions'}:
            raise PermissionError('An agent may only edit its own system prompt')
        updates = dict(settings)
        mcp_tools = updates.pop('mcp_tools', None)
        # Validate tool assignments before changing model or prompt.
        if mcp_tools is not None:
            from .mcp import MCP
            if not isinstance(mcp_tools, dict):
                raise ValueError('MCP tools must map server IDs to selected tool names')
            for server_id, tools in mcp_tools.items():
                await MCP(self).validate_assignment(identity, target_id, server_id, tools)
        inherited_keys = {'enabled_providers', 'enabled_mcp_servers', 'enabled_secrets',
                          'owner_ssh_key_enabled', 'escalation_requests_enabled'}
        scope = await self.affected_agents(target_id) if (mcp_tools is not None or inherited_keys & set(updates)) else [target_id]
        async with self.configuration_change(scope):
            await self.update_agent(identity, target_id, updates.pop('provider_id', target['provider_id']),
                                    updates.pop('model', target['model']), updates.pop('instructions', target['instructions']), **updates)
            if mcp_tools is not None:
                from .mcp import MCP
                for server_id, tools in mcp_tools.items():
                    await MCP(self).assign(identity, target_id, server_id, tools)
        return {'id': target_id, 'configured': True}

    async def get_provider(self, identity, provider_id):
        if identity.get('_agent_id') or identity['type'] != 1:
            raise PermissionError('Provider secrets require platform administrator')
        row = self.store.one('SELECT * FROM providers WHERE id=?', (provider_id,))
        if not row:
            raise ValueError('Provider missing')
        return row

    async def save_provider(self, identity, name, protocol, base_url, key, default_model='', provider_id=None,
                            headers=_UNSET, timeout_seconds=_UNSET):
        if identity.get('_agent_id') or identity['type'] != 1:
            raise PermissionError('Provider configuration requires platform administrator')
        if protocol not in {'chat', 'responses', 'anthropic'} or not name.strip() or len(name) > 100:
            raise ValueError('Invalid provider name or protocol')
        provider_id = provider_id or str(uuid.uuid4())
        base_url = endpoint(base_url)
        self._remember(key)
        existing = self.store.one('SELECT protocol,base_url,api_key,default_model,extra_headers,timeout_seconds '
                                  'FROM providers WHERE id=?', (provider_id,))
        unchanged_key = existing and (not key or self.store.open(existing['api_key']) == key)
        encrypted = existing['api_key'] if unchanged_key else self.store.seal(key)
        extra = existing['extra_headers'] if existing else None
        if timeout_seconds is _UNSET:
            timeout_val = existing['timeout_seconds'] if existing else None
        elif timeout_seconds is None or timeout_seconds == '':
            timeout_val = None
        elif type(timeout_seconds) is not int or not PROVIDER_TIMEOUT_RANGE[0] <= timeout_seconds <= PROVIDER_TIMEOUT_RANGE[1]:
            raise ValueError(f'Provider request timeout must be a whole number of seconds from {PROVIDER_TIMEOUT_RANGE[0]} to {PROVIDER_TIMEOUT_RANGE[1]}')
        else:
            timeout_val = timeout_seconds
        if headers is not _UNSET:
            saved = self.store.open(extra) if extra else {}
            # A blank value keeps the saved secret for that header; the editor never receives it back.
            merged = validate_headers({name: value.strip() or saved.get(name, '') if isinstance(value, str) else value
                                       for name, value in (headers or {}).items()})
            if merged != saved:
                extra = self.store.seal(merged) if merged else None
        # Running agents are only interrupted by what their requests use; the name alone does not.
        unchanged = existing and all(existing[column] == value for column, value in (
            ('protocol', protocol), ('base_url', base_url), ('api_key', encrypted), ('default_model', default_model),
            ('extra_headers', extra), ('timeout_seconds', timeout_val)))
        affected = [] if unchanged else [row['id'] for row in self.store.all(
            'SELECT id FROM agents WHERE provider_id=? OR compaction_provider_id=?', (provider_id, provider_id))]
        async with self.configuration_change(affected):
            self.store.execute(
                'INSERT INTO providers(id,name,protocol,base_url,api_key,default_model,extra_headers,timeout_seconds) VALUES(?,?,?,?,?,?,?,?) '
                'ON CONFLICT(id) DO UPDATE SET name=excluded.name,protocol=excluded.protocol,'
                'base_url=excluded.base_url,api_key=excluded.api_key,default_model=excluded.default_model,'
                'extra_headers=excluded.extra_headers,timeout_seconds=excluded.timeout_seconds',
                (provider_id, name.strip(), protocol, base_url, encrypted, default_model, extra, timeout_val))
        self.store.audit(identity['userid'], 'configure-provider', provider_id)
        return provider_id

    def agent_names(self, agents):
        fixed = {APP_ROOT_AGENT: 'Main Agent', GLOBAL_ADMIN_AGENT: 'Global Admin'}
        return sorted(fixed.get(agent['id'], agent['name']) for agent in agents)

    def _provider_references(self, provider_id):
        agents = self.store.all('SELECT * FROM agents WHERE enabled=1')
        using = [a for a in agents if provider_id in (a['provider_id'], a['compaction_provider_id'])]
        allowed = [a for a in agents if a not in using and a['enabled_providers'] is not None
                   and provider_id in json.loads(a['enabled_providers'])]
        return {'using': self.agent_names(using), 'allowed': self.agent_names(allowed),
                'summary': self.summary_settings()['provider_id'] == provider_id}

    async def provider_references(self, identity, provider_id):
        """Agents that use a provider directly (they block its deletion) or only have it enabled."""
        await self.get_provider(identity, provider_id)
        return self._provider_references(provider_id)

    async def delete_provider(self, identity, provider_id):
        await self.get_provider(identity, provider_id)
        async with self._provision_lock:
            with self.store.connect() as conn:
                conn.execute('PRAGMA secure_delete=ON')  # the sealed key must not linger in free pages
                conn.execute('BEGIN IMMEDIATE')
                references = self._provider_references(provider_id)
                if references['using']:
                    raise ValueError('Model provider is still used by: ' + ', '.join(references['using']))
                # Only revoked agents and provisioning journals can still point here.
                conn.execute('UPDATE agents SET provider_id=NULL WHERE provider_id=?', (provider_id,))
                conn.execute("UPDATE agents SET compaction_provider_id=NULL,compaction_model='' "
                             'WHERE compaction_provider_id=?', (provider_id,))
                conn.execute('UPDATE provisioning SET provider_id=NULL WHERE provider_id=?', (provider_id,))
                for row in conn.execute('SELECT id,enabled_providers FROM agents '
                                        'WHERE enabled_providers IS NOT NULL').fetchall():
                    conn.execute('UPDATE agents SET enabled_providers=? WHERE id=?', (json.dumps(
                        [item for item in json.loads(row['enabled_providers']) if item != provider_id]), row['id']))
                if references['summary']:
                    conn.execute("UPDATE platform_settings SET value='' "
                                 "WHERE name IN ('summary_provider_id','summary_model')")
                conn.execute('DELETE FROM platform_settings WHERE name=?', ('model_catalogue:' + provider_id,))
                conn.execute('DELETE FROM providers WHERE id=?', (provider_id,))
            self.store.all('PRAGMA wal_checkpoint(TRUNCATE)')  # nor in the write-ahead log
        self.store.audit(identity['userid'], 'delete-provider', provider_id)

    async def update_agent(self, identity, agent_id, provider_id, model, instructions,
                           *, thinking=None, compaction_provider_id=_UNSET, compaction_model=_UNSET,
                           auto_compact_percent=_UNSET, context_window=_UNSET, max_output_tokens=_UNSET, enabled_providers=_UNSET, enabled_mcp_servers=_UNSET, enabled_secrets=_UNSET, owner_ssh_key_enabled=_UNSET, escalation_requests_enabled=_UNSET):
        agent = await self.authorize(identity, agent_id)
        if provider_id and not self.store.one('SELECT id FROM providers WHERE id=?', (provider_id,)):
            raise ValueError('Provider missing')
        if not isinstance(model, str) or not isinstance(instructions, str) or len(model) > 300 or len(instructions) > 32000:
            raise ValueError('Agent configuration too large')
        if thinking is not None and (not isinstance(thinking, str)
                                     or not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}', thinking)):
            raise ValueError('Invalid thinking level')
        compaction = {key: agent.get(key) if value is _UNSET else value for key, value in {
            'compaction_provider_id': compaction_provider_id, 'compaction_model': compaction_model,
            'auto_compact_percent': auto_compact_percent, 'context_window': context_window}.items()}
        selected_provider = compaction['compaction_provider_id']
        if selected_provider is not None and (not isinstance(selected_provider, str) or len(selected_provider) > 256):
            raise ValueError('Invalid compaction provider')
        compaction['compaction_provider_id'] = selected_provider or None
        if compaction['compaction_model'] is None:
            compaction['compaction_model'] = ''
        if not isinstance(compaction['compaction_model'], str) or len(compaction['compaction_model']) > 256:
            raise ValueError('Invalid compaction model')
        if compaction['compaction_provider_id']:
            selected = self.store.one('SELECT default_model FROM providers WHERE id=?',
                                      (compaction['compaction_provider_id'],))
            if not selected:
                raise ValueError('Compaction provider missing')
            if compaction['auto_compact_percent'] is not None and not (compaction['compaction_model'].strip() or selected['default_model']):
                raise ValueError('Choose a compaction model')
        else:
            compaction['compaction_model'] = ''
        percentage = compaction['auto_compact_percent']
        if percentage is not None and (type(percentage) is not int or not 1 <= percentage <= 99):
            raise ValueError('Automatic compaction must be a whole percentage from 1 to 99, or disabled')
        window = compaction['context_window']
        if window is not None and (type(window) is not int or not 2 <= window <= 2147483647):
            raise ValueError('Context window must be a whole token count from 2 to 2147483647')
        output = agent.get('max_output_tokens') if max_output_tokens is _UNSET else max_output_tokens
        if output is not None and (type(output) is not int or not 1 <= output <= 2147483647):
            raise ValueError('Response limit must be a whole token count from 1 to 2147483647')
        chain = await self.agent_chain(agent)
        actor_id = identity.get('_agent_id')
        if actor_id == agent_id and (provider_id != agent['provider_id'] or model != agent['model'] or
                thinking is not None or enabled_providers is not _UNSET or enabled_mcp_servers is not _UNSET or enabled_secrets is not _UNSET or owner_ssh_key_enabled is not _UNSET or escalation_requests_enabled is not _UNSET or any(
                    value is not _UNSET for value in (compaction_provider_id, compaction_model, auto_compact_percent, context_window,
                                                      max_output_tokens))):
            raise PermissionError('An agent may only edit its own system prompt')
        if actor_id and actor_id != agent_id and actor_id != GLOBAL_ADMIN_AGENT and actor_id not in {member['id'] for member in chain[:-1]}:
            raise PermissionError('Only an ancestor agent may configure descendants')
        if escalation_requests_enabled is not _UNSET:
            if type(escalation_requests_enabled) is not bool:
                raise ValueError('Escalation request access must be a boolean')
            ancestors = chain[:-1]
            if actor_id and actor_id != agent_id:
                ancestors = [*ancestors, *(await self.agent_chain(await self.agent(actor_id)))]
            if escalation_requests_enabled and not all(member['escalation_requests_enabled'] for member in ancestors):
                raise PermissionError('Escalation request access cannot widen ancestor access')
        if owner_ssh_key_enabled is not _UNSET:
            if type(owner_ssh_key_enabled) is not bool:
                raise ValueError('Owner SSH public key access must be a boolean')
            key_ancestors = chain[:-1]
            if actor_id and actor_id != agent_id:
                key_ancestors = [*key_ancestors, *(await self.agent_chain(await self.agent(actor_id)))]
            if owner_ssh_key_enabled and not all(member['owner_ssh_key_enabled'] for member in key_ancestors):
                raise PermissionError('Owner SSH public key access cannot widen ancestor access')
        selection = self.selected_providers(agent) if enabled_providers is _UNSET else enabled_providers
        if not isinstance(selection, (set, list)) or any(not isinstance(item, str) for item in selection):
            raise ValueError('Enabled providers must be a list of provider IDs')
        selection = set(selection)
        catalog = {row['id'] for row in self.store.all('SELECT id FROM providers')}
        if not selection <= catalog:
            raise ValueError('Provider missing')
        ceiling = await self.effective_providers(chain[-2]) if len(chain) > 1 else catalog
        if actor_id and actor_id != agent_id:
            ceiling &= await self.effective_providers(await self.agent(actor_id))
        if enabled_providers is not _UNSET and not selection - self.selected_providers(agent) <= ceiling:
            raise PermissionError('Provider selections cannot widen ancestor access')
        for chosen, previous, model_changed in ((provider_id, agent['provider_id'], model != agent['model']),
                                 (compaction['compaction_provider_id'], agent.get('compaction_provider_id'),
                                  compaction['compaction_model'] != agent.get('compaction_model', ''))):
            if chosen and (chosen != previous or model_changed) and chosen not in selection & ceiling:
                raise PermissionError('Selected provider is outside inherited access')
        from .mcp import MCP
        policy = MCP(self)
        selected_servers = policy.selected_servers(agent) if enabled_mcp_servers is _UNSET else enabled_mcp_servers
        if not isinstance(selected_servers, (set, list)) or any(not isinstance(item, str) for item in selected_servers):
            raise ValueError('Enabled MCP servers must be a list of server IDs')
        selected_servers = set(selected_servers)
        if not selected_servers <= {row['id'] for row in self.store.all('SELECT id FROM mcp_servers')}:
            raise ValueError('MCP server is unavailable')
        server_ancestors = chain[:-1]
        if actor_id and actor_id != agent_id:
            server_ancestors = [*server_ancestors, *(await self.agent_chain(await self.agent(actor_id)))]
        if any(not policy.server_enabled(server_ancestors, server_id)
               for server_id in selected_servers - policy.selected_servers(agent)):
            raise PermissionError('MCP selections cannot widen ancestor access')
        secrets = self.selected_secrets(agent) if enabled_secrets is _UNSET else enabled_secrets
        if not isinstance(secrets, (set, list)) or any(not isinstance(item, str) for item in secrets):
            raise ValueError('Enabled secrets must be a list of secret names')
        secrets = set(secrets)
        if enabled_secrets is not _UNSET and not secrets <= set(self.secret_names()):
            raise ValueError('Secret is unavailable')
        if enabled_secrets is not _UNSET:
            secret_ceiling = await self.effective_secrets(chain[-2]) if len(chain) > 1 else secrets
            if actor_id and actor_id != agent_id:
                secret_ceiling &= await self.effective_secrets(await self.agent(actor_id))
            if not secrets - self.selected_secrets(agent) <= secret_ceiling:
                raise PermissionError('Secret selections cannot widen ancestor access')
        inherited_changed = (
            enabled_providers is not _UNSET and (agent.get('enabled_providers') is None or selection != self.selected_providers(agent))
            or enabled_mcp_servers is not _UNSET and (agent.get('enabled_mcp_servers') is None or selected_servers != policy.selected_servers(agent))
            or enabled_secrets is not _UNSET and (agent.get('enabled_secrets') is None or secrets != self.selected_secrets(agent))
            or owner_ssh_key_enabled is not _UNSET and bool(owner_ssh_key_enabled) != bool(agent['owner_ssh_key_enabled'])
            or escalation_requests_enabled is not _UNSET and bool(escalation_requests_enabled) != bool(agent['escalation_requests_enabled'])
        )
        affected = await self.affected_agents(agent_id) if inherited_changed else [agent_id]
        async with self.configuration_change(affected):
            self.store.execute('UPDATE agents SET provider_id=?,model=?,instructions=?,thinking=COALESCE(?,thinking),'
                               'compaction_provider_id=?,compaction_model=?,auto_compact_percent=?,context_window=?,max_output_tokens=?,'
                               'enabled_providers=?,enabled_mcp_servers=?,enabled_secrets=?,owner_ssh_key_enabled=?,escalation_requests_enabled=? WHERE id=?',
                               (provider_id or None, model, instructions, thinking, compaction['compaction_provider_id'],
                                compaction['compaction_model'], percentage, window, output,
                                json.dumps(sorted(selection)) if enabled_providers is not _UNSET else agent.get('enabled_providers'),
                                json.dumps(sorted(selected_servers)) if enabled_mcp_servers is not _UNSET else agent.get('enabled_mcp_servers'),
                                json.dumps(sorted(secrets)) if enabled_secrets is not _UNSET else agent.get('enabled_secrets'),
                                agent['owner_ssh_key_enabled'] if owner_ssh_key_enabled is _UNSET else owner_ssh_key_enabled,
                                agent['escalation_requests_enabled'] if escalation_requests_enabled is _UNSET else escalation_requests_enabled, agent_id))
        self.store.audit(identity['userid'], 'configure-agent', agent_id)

    async def _key(self, call, user_id, name):
        value = first(await call('registerUserKeys', {'id': user_id, 'name': name}), 'userkeys')
        return {'id': value['id'], 'apikey': value['apikey'], 'secretkey': value['secretkey']}

    @staticmethod
    def _pairs(value):
        if isinstance(value, dict):
            if all(isinstance(value.get(key), str) and value[key] for key in ('id', 'apikey', 'secretkey')):
                return [{key: value[key] for key in ('id', 'apikey', 'secretkey')}]
            return [pair for item in value.values() for pair in Service._pairs(item)]
        if isinstance(value, list):
            return [pair for item in value for pair in Service._pairs(item)]
        return []

    async def _owned_keys(self, call, agent, *, enabled=True):
        accounts = (await call('listAccounts', {'id': agent['account_id'], 'listall': True})).get('account', [])
        account = next((a for a in accounts if a.get('id') == agent['account_id']
                        and a.get('domainid') == agent['domain_id']), None)
        if not account or not account.get('name') or enabled and account.get('state') != 'enabled':
            raise PermissionError('Cannot verify the managed CloudStack account; previous credentials retained')
        response = await call('listUsers', {'account': account['name'], 'domainid': agent['domain_id'],
                                          'listall': True, 'page': 1, 'pagesize': 500})
        users = response.get('user', [])
        if (len(users) != 1 or int(response.get('count', len(users))) != 1
                or users[0].get('id') != agent['user_id'] or users[0].get('accountid') != agent['account_id']
                or users[0].get('domainid') != agent['domain_id']
                or enabled and users[0].get('state') != 'enabled'):
            raise PermissionError('Managed account must contain exactly its recorded user; review it in CloudStack before retrying')
        response = await call('listUserKeys', {'userid': agent['user_id'], 'page': 1, 'pagesize': 500})
        keys = response.get('userapikey', [])
        if int(response.get('count', len(keys))) != len(keys):
            raise PermissionError('Native key catalogue is incomplete; previous credentials retained')
        for key in keys:
            if (key.get('userid') != agent['user_id'] or key.get('accountid') != agent['account_id']
                    or key.get('domainid') != agent['domain_id'] or not self._pairs(key)):
                raise PermissionError('Native key ownership cannot be verified; previous credentials retained')
        return keys

    async def _credentials(self, call, agent, operation_id):
        name = 'ds-' + operation_id + '-key'
        available = await self._owned_keys(call, agent)
        matches = [key for key in available if key.get('name') == name]
        if len(matches) > 1:
            raise PermissionError('Multiple keys match this credential operation; inspect CloudStack before retrying')
        if matches:
            pair = self._native_pair(available, agent, key_id=matches[0]['id'])
        else:
            pair = await self._key(call, agent['user_id'], name)
        self._remember(pair)
        return pair

    async def _validate_credentials(self, call, agent, credentials):
        available = await self._owned_keys(call, agent)
        pair = self._native_pair(available, agent, key_id=credentials['id'], credentials=credentials)
        self._remember(pair)
        client = self.client(pair)
        if agent.get('id') == GLOBAL_ADMIN_AGENT:
            accounts = (await client.raw('listAccounts', {'id': agent['account_id'], 'listall': True})).get('account', [])
            if not any(a.get('id') == agent['account_id'] and a.get('accounttype') == 1 for a in accounts):
                raise PermissionError('Global Admin must retain native root administrator authority')
        domains = (await client.raw('listDomains', {'id': agent['domain_id']})).get('domain', [])
        if not any(domain.get('id') == agent['domain_id'] for domain in domains):
            raise PermissionError('Replacement credentials failed domain validation; old keys retained')
        users = (await client.raw('listUsers', {'id': agent['user_id']})).get('user', [])
        if not any(user.get('id') == agent['user_id'] and user.get('accountid') == agent['account_id']
                   and user.get('domainid') == agent['domain_id'] and user.get('state') == 'enabled' for user in users):
            raise PermissionError('Replacement credentials failed user validation; old keys retained')
        return pair

    async def _cleanup_credentials(self, call, agent, previous, retained):
        available = await self._owned_keys(call, agent)
        known = {pair['id'] for pair in previous} | {retained['id']}
        if any(key['id'] not in known for key in available):
            raise PermissionError('New keys appeared during credential maintenance; inspect CloudStack before retrying')
        for key in available:
            if key['id'] != retained['id']:
                await call('deleteUserKeys', {'keypairid': key['id']})
        remaining = await self._owned_keys(call, agent)
        if len(remaining) != 1 or remaining[0]['id'] != retained['id']:
            raise PermissionError('Cannot verify a single active key pair; credential cleanup remains pending')

    async def create_subgroup(self, agent_id, name, model=None, instructions=None, *, enabled_providers=None, enabled_mcp_servers=None, mcp_tools=None):
        parent = await self.agent(agent_id)
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 _-]{0,63}', name):
            raise ValueError('Use a short subgroup name with letters, numbers, spaces, underscores or dashes')
        if (model is not None and (not isinstance(model, str) or len(model) > 300) or
                instructions is not None and (not isinstance(instructions, str) or len(instructions) > 32000)):
            raise ValueError('Subgroup configuration too large')
        if enabled_providers is not None:
            if (not isinstance(enabled_providers, list) or any(not isinstance(item, str) for item in enabled_providers)
                    or not set(enabled_providers) <= await self.effective_providers(parent)):
                raise PermissionError('Provider selections cannot widen parent access')
        if enabled_mcp_servers is not None:
            from .mcp import MCP
            policy = MCP(self)
            chain = await self.agent_chain(parent)
            if (not isinstance(enabled_mcp_servers, list)
                    or any(not isinstance(server_id, str) for server_id in enabled_mcp_servers)
                    or not set(enabled_mcp_servers) <= policy.selected_servers(parent)
                    or any(not policy.server_enabled(chain, server_id) for server_id in enabled_mcp_servers)):
                raise PermissionError('MCP selections cannot widen parent access')
        if mcp_tools is not None:
            from .mcp import MCP, TOOL_NAME
            if not isinstance(mcp_tools, dict):
                raise ValueError('MCP tools must map server IDs to selected tool names')
            policy = MCP(self)
            chain = await self.agent_chain(parent)
            for server_id, tools in mcp_tools.items():
                if not self.store.one('SELECT id FROM mcp_servers WHERE id=?', (server_id,)):
                    raise ValueError('MCP server is unavailable')
                if (not isinstance(tools, list) or len(tools) > 100 or
                        any(not isinstance(tool, str) or not TOOL_NAME.fullmatch(tool) for tool in tools)):
                    raise ValueError('Assign at most 100 exact MCP tool names')
                allowed = policy._effective(chain, server_id)
                if '*' not in allowed and not set(tools) <= allowed:
                    raise PermissionError('MCP selections cannot widen parent access')
        async with self._provision_lock:
            op = self.store.one('SELECT * FROM provisioning WHERE parent_id=? AND name=? AND existing_domain=0', (agent_id, name))
            if not op:
                op_id = uuid.uuid4().hex
                self.store.execute('INSERT INTO provisioning(id,parent_id,name,model,instructions,updated,provider_id) '
                                   'VALUES(?,?,?,?,?,?,?)',
                                   (op_id, agent_id, name, model if model is not None else parent['model'],
                                    instructions if instructions is not None else parent['instructions'],
                                    time.time(), parent['provider_id']))
                op = self.store.one('SELECT * FROM provisioning WHERE id=?', (op_id,))
            result = await self._provision(op, await self.cloud_client(parent), parent['domain_id'])
            settings = {}
            if enabled_providers is not None:
                settings['enabled_providers'] = enabled_providers
            if enabled_mcp_servers is not None:
                settings['enabled_mcp_servers'] = enabled_mcp_servers
            if mcp_tools is not None:
                settings['mcp_tools'] = mcp_tools
            if settings:
                await self.configure_agent(agent_id, result['id'], settings)
            return result

    async def _provision(self, op, cloud, parent_domain, fresh=False):
        op_id = op['id']
        resource = 'ds-global-admin' if op_id == GLOBAL_ADMIN_AGENT else 'ds-' + op_id[:20]
        instance = getattr(self.settings, 'instance_name', '')
        if instance and op_id in (APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT):
            resource += '-' + instance
        collision = RuntimeError('Another Dirigentenstab installation appears to use this CloudStack; '
                                 'set INSTANCE_NAME to a unique value and retry')
        account_type = 1 if op_id == GLOBAL_ADMIN_AGENT else 2
        def save(phase, **fields):
            fields = {'phase': phase, 'updated': time.time(), 'error': None, **fields}
            self.store.execute('UPDATE provisioning SET ' + ','.join(key + '=?' for key in fields) + ' WHERE id=?',
                               (*fields.values(), op_id))
            op.update(fields)
        try:
            if op['phase'] == 'complete':
                row = await self.agent(op_id)
                return {k: row[k] for k in ('id', 'name', 'domain_id', 'model')}
            if not op['domain_id']:
                name = op['name'] + '--' + resource
                parents = (await cloud.raw('listDomains', {'id': parent_domain, 'listall': True})).get('domain', [])
                parent = next((d for d in parents if d['id'] == parent_domain), None)
                if not parent:
                    raise PermissionError('Parent domain no longer accessible')
                validate_child(parent, name)
                save('creating-domain')
                domains = (await cloud.raw('listDomains', {'name': name, 'listall': True})).get('domain', [])
                domain = next((d for d in domains if d['name'] == name
                               and d.get('parentdomainid') == parent_domain), None)
                if domain and fresh:
                    raise collision
                domain = domain or first(await cloud.raw('createDomain', {'name': name, 'parentdomainid': parent_domain}),
                                         'domain')
                save('domain', domain_id=domain['id'])
            if not op['account_id']:
                save('creating-account')
                accounts = (await cloud.raw('listAccounts', {'name': resource, 'domainid': op['domain_id'],
                                                              'listall': True})).get('account', [])
                account = next((a for a in accounts if a['name'] == resource and a['domainid'] == op['domain_id']), None)
                if account and fresh:
                    raise collision
                if not account:
                    password = uuid.uuid4().hex + uuid.uuid4().hex
                    account = first(await cloud.raw('createAccount', {
                        'account': resource, 'username': resource, 'password': password, 'accounttype': account_type,
                        'domainid': op['domain_id'], 'firstname': 'Dirigentenstab', 'lastname': op['name'],
                        'email': resource + '@invalid.example'}), 'account')
                user = next((u for u in account.get('user', []) if u['username'] == resource), None)
                if not user:
                    users = (await cloud.raw('listUsers', {'account': resource, 'domainid': op['domain_id'],
                                                          'listall': True})).get('user', [])
                    user = next((u for u in users if u['username'] == resource), None)
                if account.get('accounttype') != account_type or not user:
                    raise PermissionError('Managed account has the wrong native administrator type')
                save('account', account_id=account['id'], user_id=user['id'])
            target = {'id': op_id, 'user_id': op['user_id'], 'account_id': op['account_id'], 'domain_id': op['domain_id']}
            credentials = self.store.open(op['credentials']) if op['credentials'] else None
            if not credentials or 'credential' not in credentials:
                previous = self._pairs(credentials) + self._pairs(await self._owned_keys(cloud.raw, target))
                credentials = {'previous': previous, 'credential': None}
                save('issuing-credentials', credentials=self.store.seal(credentials))
            if not credentials['credential']:
                credentials['credential'] = await self._credentials(cloud.raw, target, op_id)
                save('validating-credentials', credentials=self.store.seal(credentials))
            pair = await self._validate_credentials(cloud.raw, target, credentials['credential'])
            inherited = None
            if op['parent_id']:
                parent = await self.agent(op['parent_id'])
                inherited = (parent['thinking'], parent['compaction_provider_id'], parent['compaction_model'],
                             parent['auto_compact_percent'], parent['context_window'], parent['max_output_tokens'],
                             json.dumps(sorted(await self.effective_providers(parent))), parent.get('enabled_mcp_servers'), op_id)
            with self.store.connect() as conn:
                conn.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,'
                             'provider_id,model,instructions) VALUES(?,?,?,?,?,?,?,?,?) '
                             'ON CONFLICT(id) DO NOTHING',
                             (op_id, op['name'], op['domain_id'], op['account_id'], op['user_id'],
                              self.store.seal(pair), op['provider_id'], op['model'], op['instructions']))
                inserted = conn.execute('SELECT changes()').fetchone()[0]
                if inserted and op_id == GLOBAL_ADMIN_AGENT:
                    conn.execute('UPDATE agents SET (thinking,compaction_provider_id,compaction_model,'
                                 'auto_compact_percent,context_window,max_output_tokens)=(SELECT thinking,compaction_provider_id,'
                                 'compaction_model,auto_compact_percent,context_window,max_output_tokens '
                                 'FROM agents WHERE id=?) '
                                 'WHERE id=? AND EXISTS(SELECT 1 FROM agents WHERE id=?)',
                                 (APP_ROOT_AGENT, op_id, APP_ROOT_AGENT))
                if inherited and inserted:
                    conn.execute('UPDATE agents SET thinking=?,compaction_provider_id=?,compaction_model=?,'
                                 'auto_compact_percent=?,context_window=?,max_output_tokens=?,enabled_providers=?,enabled_mcp_servers=? '
                                 'WHERE id=?',
                                 inherited)
                    conn.execute('INSERT INTO mcp_assignments SELECT ?,server_id,tools FROM mcp_assignments WHERE agent_id=?',
                                 (op_id, parent['id']))
                    if parent['id'] == GLOBAL_ADMIN_AGENT:
                        conn.execute("INSERT OR IGNORE INTO mcp_assignments SELECT ?,id,'[\"*\"]' FROM mcp_servers",
                                     (op_id,))
                conn.execute("UPDATE provisioning SET phase='cleaning-credentials',updated=? WHERE id=?",
                             (time.time(), op_id))
            await self._cleanup_credentials(cloud.raw, target, credentials['previous'], pair)
            with self.store.connect() as conn:
                conn.execute("UPDATE provisioning SET phase='complete',credentials=NULL,error=NULL,updated=? WHERE id=?",
                             (time.time(), op_id))
                conn.execute('DELETE FROM legacy_agent_credentials WHERE agent_id=?', (op_id,))
            if op_id == APP_ROOT_AGENT:
                self.sync_builtin_skills()
            self.store.audit(op['parent_id'] or 'bootstrap', 'create-subgroup', op_id)
            return {'id': op_id, 'name': op['name'], 'domain_id': op['domain_id'], 'model': op['model']}
        except BaseException as error:
            if error is collision:
                self.store.execute('DELETE FROM provisioning WHERE id=?', (op_id,))
                raise
            self.store.execute('UPDATE provisioning SET error=?,updated=? WHERE id=?',
                               ('Provisioning interrupted; retry ' + (
                                   'with "Add agent here" on the same domain' if op['existing_domain'] else
                                   'using the same parent and name'), time.time(), op_id))
            self.store.audit(op['parent_id'] or 'bootstrap', 'create-subgroup', op_id, 'incomplete')
            raise
        finally:
            self.forget_domains()

    async def bootstrap(self, credentials):
        cloud = self.client(credentials)
        await require_key_pairs(cloud.raw)
        root = next(d for d in (await cloud.raw('listDomains', {'listall': True})).get('domain', [])
                    if d.get('level') == 0)
        op_id = APP_ROOT_AGENT
        fresh = not self.store.one('SELECT id FROM provisioning WHERE id=?', (op_id,))
        self.store.execute('INSERT INTO provisioning(id,parent_id,name,model,instructions,updated) '
                           'VALUES(?,NULL,?,?,?,?) ON CONFLICT(id) DO NOTHING',
                           (op_id, 'Agents', '', DEFAULT_INSTRUCTIONS, time.time()))
        op = self.store.one('SELECT * FROM provisioning WHERE id=?', (op_id,))
        result = await self._provision(op, cloud, root['id'], fresh)
        await self.provision_global_admin(cloud=cloud, root=root)
        return result

    async def provision_global_admin(self, identity=None, *, cloud=None, root=None):
        """Create the dedicated ROOT account without modifying existing agent identities."""
        if cloud is None:
            if not identity or identity.get('_agent_id') or identity.get('type') != 1:
                raise PermissionError('Global Admin provisioning requires a human root administrator')
            service = self
            class HumanCloud:
                async def raw(self, command, params=None):
                    return await service.human_call(identity, command, params)
            cloud = HumanCloud()
        # Fresh keys alone would not be enough: enabling it would also revive its MCP export keys and grants.
        if self.store.one('SELECT 1 FROM agents WHERE id=? AND enabled=0', (GLOBAL_ADMIN_AGENT,)):
            raise PermissionError('Global Admin was revoked, which is final: it cannot be set up again')
        await require_key_pairs(cloud.raw)
        if root is None:
            root = next((d for d in (await cloud.raw('listDomains', {'listall': True})).get('domain', [])
                         if d.get('level') == 0), None)
        if not root or root.get('level') != 0:
            raise PermissionError('Native ROOT domain could not be verified')
        async with self._provision_lock:
            main = self.store.one('SELECT * FROM agents WHERE id=?', (APP_ROOT_AGENT,))
            provider = self.store.one('SELECT id,default_model FROM providers ORDER BY id LIMIT 1')
            fresh = not self.store.one('SELECT id FROM provisioning WHERE id=?', (GLOBAL_ADMIN_AGENT,))
            self.store.execute('INSERT INTO provisioning(id,parent_id,name,domain_id,provider_id,model,instructions,updated) '
                               'VALUES(?,NULL,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING',
                               (GLOBAL_ADMIN_AGENT, 'Global Admin', root['id'],
                                main['provider_id'] if main and main['provider_id'] else provider['id'] if provider else None,
                                main['model'] if main and main['provider_id'] else provider['default_model'] if provider else '',
                                GLOBAL_ADMIN_INSTRUCTIONS, time.time()))
            op = self.store.one('SELECT * FROM provisioning WHERE id=?', (GLOBAL_ADMIN_AGENT,))
            return await self._provision(op, cloud, root['id'], fresh)

    @staticmethod
    def _native_pair(available, agent, *, key_id=None, credentials=None):
        matches = [key for key in available if
                   (key.get('id') == key_id if key_id else key.get('apikey') == (credentials or {}).get('apikey'))]
        if len(matches) != 1:
            raise PermissionError('The exact native key pair could not be found; previous credentials retained')
        key = matches[0]
        if (key.get('userid') != agent['user_id'] or key.get('accountid') != agent['account_id']
                or key.get('domainid') != agent['domain_id'] or str(key.get('state', '')).lower() != 'enabled'
                or credentials and any(key.get(field) != credentials.get(field) for field in ('apikey', 'secretkey'))
                or not all(isinstance(key.get(name), str) and key[name] for name in ('id', 'apikey', 'secretkey'))):
            raise PermissionError('Native key pair must be enabled and belong to this exact agent user/account/domain')
        return {name: key[name] for name in ('id', 'apikey', 'secretkey')}

    async def rotate_credentials(self, identity, agent_id, *, native_key_id=None):
        agent = await self.authorize(identity, agent_id)
        async with self._provision_lock:
            async def call(command, params):
                return await self.human_call(identity, command, params)

            available = await self._owned_keys(call, agent)
            rotation = self.store.one('SELECT * FROM credential_rotations WHERE agent_id=?', (agent_id,))
            legacy = self.store.one('SELECT credentials FROM legacy_agent_credentials WHERE agent_id=?', (agent_id,))
            # Old paired journals remain encrypted until all their superseded keys have been removed.
            if (not rotation or not isinstance(self.store.open(rotation['previous']), list)
                    or rotation['replacement'] and 'apikey' not in self.store.open(rotation['replacement'])):
                tracked = self._pairs(self.store.open(agent['credentials']))
                if legacy:
                    tracked += self._pairs(self.store.open(legacy['credentials']))
                if rotation:
                    tracked += self._pairs(self.store.open(rotation['previous']))
                    if rotation['replacement']:
                        tracked += self._pairs(self.store.open(rotation['replacement']))
                tracked += self._pairs(available)
                previous = list({pair['id']: pair for pair in tracked}.values())
                operation_id = rotation['operation_id'] if rotation else uuid.uuid4().hex
                self.store.execute('INSERT INTO credential_rotations VALUES(?,?,?,NULL,?,?) '
                                   'ON CONFLICT(agent_id) DO UPDATE SET previous=excluded.previous,replacement=NULL,'
                                   'phase=excluded.phase,updated=excluded.updated',
                                   (agent_id, operation_id, self.store.seal(previous), 'issuing', time.time()))
                rotation = self.store.one('SELECT * FROM credential_rotations WHERE agent_id=?', (agent_id,))
            previous = self._pairs(self.store.open(rotation['previous']))
            if rotation['replacement']:
                pair = self.store.open(rotation['replacement'])
                if native_key_id and pair['id'] != native_key_id:
                    raise PermissionError('A different credential reconciliation is already pending')
            else:
                if native_key_id:
                    pair = self._native_pair(available, agent, key_id=native_key_id)
                else:
                    pair = await self._credentials(call, agent, rotation['operation_id'])
                self.store.execute("UPDATE credential_rotations SET replacement=?,phase='validating',updated=? WHERE agent_id=?",
                                   (self.store.seal(pair), time.time(), agent_id))
            pair = await self._validate_credentials(call, agent, pair)
            with self.store.connect() as conn:
                conn.execute('UPDATE agents SET credentials=? WHERE id=?', (self.store.seal(pair), agent_id))
                conn.execute("UPDATE credential_rotations SET phase='revoking',updated=? WHERE agent_id=?",
                             (time.time(), agent_id))
            await self._cleanup_credentials(call, agent, previous, pair)
            with self.store.connect() as conn:
                conn.execute('DELETE FROM credential_rotations WHERE agent_id=?', (agent_id,))
                conn.execute('DELETE FROM legacy_agent_credentials WHERE agent_id=?', (agent_id,))
            self.store.audit(identity['userid'], 'adopt-native-key' if native_key_id else 'rotate-credentials', agent_id)
            await self._close_clients([self._client_key(old) for old in previous if old['id'] != pair['id']])

    async def revoke_agent(self, identity, agent_id):
        agent = await self.authorize(identity, agent_id, include_disabled=True)
        self.store.execute('UPDATE agents SET enabled=0 WHERE id=?', (agent_id,))

        async def call(command, params):
            return await self.human_call(identity, command, params)

        # Human authority remains available after the agent's last authentication key is deleted.
        for key in await self._owned_keys(call, agent, enabled=False):
            await call('deleteUserKeys', {'keypairid': key['id']})
        if await self._owned_keys(call, agent, enabled=False):
            raise PermissionError('Agent key revocation remains pending; inspect CloudStack before retrying')
        with self.store.connect() as conn:
            conn.execute('DELETE FROM credential_rotations WHERE agent_id=?', (agent_id,))
            conn.execute('DELETE FROM legacy_agent_credentials WHERE agent_id=?', (agent_id,))
        self.store.audit(identity['userid'], 'revoke-agent', agent_id)
        await self._close_clients([self._client_key(self.store.open(agent['credentials']))])

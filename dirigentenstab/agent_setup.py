"""Shareable agent setups: one JSON file with an agent's prompt, skills, tool switches and usual VM size.

The file is built from the fields named here, never by stripping a stored row, and read back with the same strict
rules. Text from a file is untrusted: it only fills in the form for a new agent, and creation runs through the ordinary
service functions with the permissions of the person who imports it."""

import json
import math
import re
from collections import Counter
from urllib.parse import urlsplit

from .cloud import redact
from .diagnostics import diagnose
from .mcp import MCP, TOOL_NAME
from .thinking import LEVEL

FORMAT, VERSION = 'dirigentenstab-agent-setup', 1
MAX_BYTES = 1024 * 1024
MAX_SKILLS = 50
SWITCHES = {'request_escalation': 'Request permission escalation', 'owner_ssh_public_key': 'Access owner SSH public key'}
VM_LIMITS = {'cpu': 1024, 'memory_mib': 16 * 1024 * 1024, 'disk_gib': 1024 * 1024}
# Control characters, direction overrides and invisible tag characters could make text read differently from what it is.
HIDDEN = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff\U000e0000-\U000e007f]')
SSH_KEY = re.compile(r'(?:(?:ssh|ecdsa|sk)-[\w@.-]{1,60}\s+)?AAAA[A-Z][\w+/]{40,}={0,2}(?:[ \t]+\S+@\S+)?')
EXPORT_TOKEN = re.compile(r'dsk_[0-9a-f]{16}_[\w-]{20,}')
LOCAL_HOSTS = {'localhost', '127.0.0.1', '::1'}


def _fields(value, where, required, optional=()):
    # An unknown field is refused, not dropped: the reader would otherwise believe everything in the file was used.
    if not isinstance(value, dict):
        raise ValueError(f'{where} must be a JSON object')
    if unknown := sorted(set(value) - set(required) - set(optional)):
        raise ValueError(f'{where} has an unknown field: {ascii(unknown[0])[:80]}')
    if missing := [key for key in required if key not in value]:
        raise ValueError(f'{where} lacks the field {missing[0]}')


def _text(value, where, limit, *, line=False):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f'{where} must be text of at most {limit} characters')
    if HIDDEN.search(value) or line and not value.isprintable():
        raise ValueError(f'{where} contains control or invisible characters')
    if line and not value.strip():
        raise ValueError(f'{where} is empty')
    return value


def _list(value, where, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f'{where} must be a list of at most {limit} entries')
    return value


def _unique(names, where):
    seen = {name.strip().casefold() for name in names}
    if len(seen) != len(names):
        raise ValueError(f'{where} contains a name twice')


def check_skill(skill):
    """The limits of Service.save_skill, checked before anything is created."""
    _fields(skill, 'A skill', ('name', 'description', 'text'))
    name = _text(skill['name'], 'A skill name', 100, line=True)
    for key, limit in (('description', 500), ('text', 60000)):
        if not _text(skill[key], f'The {key} of skill "{name}"', limit).strip():
            raise ValueError(f'The {key} of skill "{name}" is empty')


def validate(setup):
    """Return the setup unchanged or raise ValueError with a sentence for the person who chose the file."""
    if not isinstance(setup, dict) or setup.get('format') != FORMAT:
        raise ValueError('This is not a Dirigentenstab agent setup file')
    version = setup.get('version')
    if type(version) is not int or version < 1:
        raise ValueError('The agent setup file has no valid format version')
    if version > VERSION:
        raise ValueError(f'This file uses format version {version}, but this installation reads only version {VERSION}. '
                         'Update Dirigentenstab, then import it again.')
    _fields(setup, 'The file', ('format', 'version', 'name'),
            ('prompt', 'skills', 'builtin_skills', 'tools', 'model', 'vm_size'))
    _text(setup['name'], 'The agent name', 64, line=True)
    _text(setup.get('prompt', ''), 'The prompt', 32000)
    skills = _list(setup.get('skills', []), 'The skills', MAX_SKILLS)
    for skill in skills:
        check_skill(skill)
    _unique([skill['name'] for skill in skills], 'The skills')
    for name in _list(setup.get('builtin_skills', []), 'The built-in skills', 100):
        _text(name, 'A built-in skill name', 100, line=True)
    tools = setup.get('tools', {})
    _fields(tools, 'The tools', (), (*SWITCHES, 'mcp_servers'))
    for key in SWITCHES:
        if type(tools.get(key, True)) is not bool:
            raise ValueError(f'The tool switch {key} must be true or false')
    servers = _list(tools.get('mcp_servers', []), 'The MCP servers', 100)
    for server in servers:
        _fields(server, 'An MCP server', ('name', 'tools'))
        name = _text(server['name'], 'An MCP server name', 100, line=True)
        if server['tools'] != 'all':
            for tool in _list(server['tools'], f'The tools of MCP server "{name}"', 100):
                if not isinstance(tool, str) or not TOOL_NAME.fullmatch(tool):
                    raise ValueError(f'MCP server "{name}" lists an invalid tool name')
    _unique([server['name'] for server in servers], 'The MCP servers')
    model = setup.get('model', {})
    _fields(model, 'The model', (), ('name', 'thinking'))
    if 'name' in model:
        _text(model['name'], 'The model name', 300, line=True)
    if 'thinking' in model and (not isinstance(model['thinking'], str) or not LEVEL.fullmatch(model['thinking'])):
        raise ValueError('The thinking level is invalid')
    size = setup.get('vm_size')
    if size is not None:
        _fields(size, 'The VM size', ('cpu', 'memory_mib'), ('disk_gib',))
        for key, value in size.items():
            if type(value) is not int or not 1 <= value <= VM_LIMITS[key]:
                raise ValueError(f'The VM size field {key} must be a whole number from 1 to {VM_LIMITS[key]}')
    return setup


def parse(data):
    if len(data) > MAX_BYTES:
        raise ValueError(f'The agent setup file is larger than {MAX_BYTES // 1024} KiB')

    def pairs(items):
        if len(dict(items)) != len(items):
            raise ValueError('duplicate field')
        return dict(items)

    def constant(name):
        raise ValueError('not a JSON number')
    try:
        setup = json.loads(data.decode('utf-8-sig'), object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError):
        raise ValueError('This is not a readable JSON file') from None
    return validate(setup)


def dump(setup):
    data = (json.dumps(validate(setup), ensure_ascii=False, indent=2) + '\n').encode()
    if len(data) > MAX_BYTES:
        raise ValueError(f'This agent setup is larger than {MAX_BYTES // 1024} KiB and cannot be exported')
    return data


def free_name(name, taken):
    """`name`, or "name (2)" and so on when it is taken; `taken` holds casefolded names."""
    candidate, number = name, 2
    while candidate.strip().casefold() in taken:
        suffix = f' ({number})'
        candidate, number = name[:100 - len(suffix)].rstrip() + suffix, number + 1
    return candidate


def size_text(size):
    return (f"{size['cpu']} CPU, {size['memory_mib']} MiB memory"
            + (f", {size['disk_gib']} GiB root disk" if 'disk_gib' in size else ''))


def _owner(identity):
    if identity.get('_agent_id') or identity.get('type') not in {1, 2}:
        raise PermissionError('Agent setups are exported and imported only by a person in the web interface')


def _private_values(service, identity):
    """Values the redaction of secrets does not know: addresses, extra headers and identities of this installation."""
    store, settings = service.store, service.settings
    addresses = [row['base_url'] for row in store.all('SELECT base_url FROM providers')]
    addresses += [row['url'] for row in store.all('SELECT url FROM mcp_servers')]
    addresses += [getattr(settings, name, '') for name in ('cloudstack_url', 'origin', 'cloudstack_ui_url')]
    addresses += [row['value'] for row in store.all("SELECT value FROM platform_settings WHERE name='cloudstack_ui_url'")]
    values = set()
    for address in filter(None, addresses):
        parsed = urlsplit(address)
        if parsed.hostname not in LOCAL_HOSTS:
            values.add(parsed.hostname if '.' in (parsed.hostname or '') else parsed.netloc)
        values.add(address.rstrip('/'))
    for row in store.all('SELECT extra_headers FROM providers WHERE extra_headers IS NOT NULL'):
        values.update(value for value in store.open(row['extra_headers']).values() if '{{' not in value)
    for query in ('SELECT id,domain_id,account_id,user_id FROM agents', 'SELECT id FROM providers',
                  'SELECT id FROM mcp_servers', 'SELECT vm_id FROM vm_access'):
        # Shorter ones are ordinary words of old or test installations, not generated ids.
        values.update(value for row in store.all(query) for value in row.values() if value and len(value) >= 16)
    return values


async def _usual_vm_size(service, agent):
    """The most common size among the VMs in the agent's own domain; an agent has no stored size."""
    cloud = await service.cloud_client(agent)
    machines = [vm for vm in (await cloud.raw('listVirtualMachines', {'listall': True})).get('virtualmachine', [])
                if vm.get('domainid') == agent['domain_id'] and vm.get('cpunumber') and vm.get('memory')]
    if not machines:
        return None
    volumes = (await cloud.raw('listVolumes', {'type': 'ROOT', 'listall': True})).get('volume', [])
    disks = {volume.get('virtualmachineid'): volume.get('size') for volume in volumes}
    cpu, memory, disk = Counter((int(vm['cpunumber']), int(vm['memory']), math.ceil((disks.get(vm['id']) or 0) / 2**30))
                                for vm in machines).most_common(1)[0][0]
    return {'cpu': cpu, 'memory_mib': memory} | ({'disk_gib': disk} if disk else {})


async def export_setup(service, identity, agent_id):
    """The agent's setup and notes for the person about anything left out or replaced."""
    _owner(identity)
    agent = await service.authorize(identity, agent_id)
    private, notes, replaced = tuple(_private_values(service, identity) | service._secrets), [], 0

    def clean(text):
        nonlocal replaced
        result = EXPORT_TOKEN.sub('[redacted]', SSH_KEY.sub('[redacted]', redact(text, private)))
        replaced += result != text
        return result

    readable = {skill['id'] for skill in await service.list_skills(identity)}
    skills, builtin, hidden, names = [], [], 0, set()
    for item in await service.list_skills({'_agent_id': agent_id}):
        if item['builtin']:
            builtin.append(item['name'])
        elif item['creator_agent_id'] == agent_id or item['global_shared'] or agent_id in item['shared_agent_ids']:
            row = service.store.one('SELECT text,revision FROM skills WHERE id=?', (item['id'],))
            if item['id'] not in readable or not row or row['revision'] != item['revision']:
                hidden += 1
                continue
            name = free_name(clean(item['name']), names)
            names.add(name.strip().casefold())
            skills.append({'name': name, 'description': clean(item['description']),
                           'text': clean(service.store.open(row['text']))})
    if hidden:
        notes.append(f'Left out because you may not read them: {hidden} of the agent’s skills.')

    policy, servers, names = MCP(service), [], set()
    selected = policy.selected_servers(agent)
    for row in service.store.all('SELECT id,name FROM mcp_servers ORDER BY name,id'):
        tools = policy._tools(agent_id, row['id'])
        if row['id'] in selected and tools:
            name = free_name(clean(row['name']), names)
            names.add(name.strip().casefold())
            servers.append({'name': name, 'tools': 'all' if '*' in tools else sorted(tools)})

    provider = service.store.one('SELECT default_model FROM providers WHERE id=?', (agent['provider_id'],))
    model = agent['model'] or (provider or {}).get('default_model') or ''
    setup = {'format': FORMAT, 'version': VERSION, 'name': clean(agent['name']), 'prompt': clean(agent['instructions']),
             'skills': skills, 'builtin_skills': builtin,
             'tools': {'request_escalation': bool(agent['escalation_requests_enabled']),
                       'owner_ssh_public_key': bool(agent['owner_ssh_key_enabled']), 'mcp_servers': servers},
             'model': ({'name': clean(model)} if model else {}) | {'thinking': agent['thinking']}}
    try:
        size = await _usual_vm_size(service, agent)
    except Exception:
        size = None
        notes.append('The usual VM size is left out because CloudStack did not answer.')
    if size:
        setup['vm_size'] = size
    if replaced:
        notes.append('Known keys, private addresses or ids in the texts were replaced by [redacted].')
    return validate(setup), notes


async def _named_skills(service, identity):
    """Skills the person can see, by casefolded name."""
    named = {}
    for item in await service.list_skills(identity):
        named.setdefault(item['name'].strip().casefold(), []).append(item)
    return named


def _same_skill(service, item, skill):
    row = service.store.one('SELECT text FROM skills WHERE id=?', (item['id'],))
    return bool(row) and (item['description'], service.store.open(row['text'])) == (skill['description'].strip(), skill['text'])


async def review(service, runtime, identity, parent_id, setup):
    """What this installation can take over from the file under `parent_id`, and notes about the rest. Changes nothing."""
    _owner(identity)
    parent = await service.authorize(identity, parent_id)
    notes, tools = [], setup.get('tools', {})

    provider = service.store.one('SELECT id,default_model FROM providers WHERE id=?', (parent['provider_id'],))
    inherited = parent['model'] or (provider or {}).get('default_model') or ''
    wanted, level, model, thinking = setup.get('model', {}).get('name'), setup.get('model', {}).get('thinking'), '', None
    if wanted:
        try:
            offered = {inherited, *(await runtime.models(identity, provider['id']) if provider else ())}
        except Exception:
            offered = {inherited}
        if wanted in offered:
            model = wanted
        else:
            notes.append(f'Model "{wanted}" is not offered by the parent’s provider: the parent’s model is used.')
    options = {}
    if level and (model or not wanted) and provider:
        try:
            options = (await runtime.thinking_capabilities(identity, provider['id'], model or inherited))['options']
        except Exception:
            options = {}
        thinking = level if level in options else None
    if level and level != 'default' and not thinking:
        notes.append(f'Thinking level "{level}" is not available here: the parent’s level is used.')

    allowed = {'request_escalation': (await service.escalation_access(parent))['enabled'],
               'owner_ssh_public_key': (await service.owner_ssh_key_access(parent))['enabled']}
    switches = {key: {'value': tools.get(key, True) and allowed[key], 'allowed': allowed[key]} for key in SWITCHES}
    notes += [f'"{SWITCHES[key]}" is not allowed for the parent and stays off.' for key in SWITCHES
              if tools.get(key) and not allowed[key]]

    policy, chain, servers = MCP(service), await service.agent_chain(parent), []
    local = service.store.all('SELECT id,name FROM mcp_servers WHERE enabled=1 ORDER BY name,id')
    for server in tools.get('mcp_servers', []):
        matches = [row for row in local if row['name'] == server['name']]
        effective = policy._effective(chain, matches[0]['id']) if len(matches) == 1 else set()
        if not effective:
            notes.append(f'MCP server "{server["name"]}" is ' + (
                'not set up here.' if not matches else 'not allowed for the parent.' if len(matches) == 1
                else 'set up here more than once: choose its tools after creation.'))
            continue
        chosen = None
        if server['tools'] != 'all':
            chosen = [tool for tool in server['tools'] if '*' in effective or tool in effective]
            if missing := sorted(set(server['tools']) - set(chosen)):
                notes.append(f'MCP server "{server["name"]}": not allowed for the parent: {", ".join(missing)}.')
        servers.append({'id': matches[0]['id'], 'name': server['name'], 'tools': chosen, 'enabled': chosen != []})
    named = {server['id'] for server in servers}
    if others := [row['name'] for row in local if row['id'] not in named and policy._effective(chain, row['id'])]:
        notes.append('Not in the file, but inherited from the parent as for every new subgroup: MCP server '
                     + ', '.join(others) + '.')

    existing = await _named_skills(service, identity)
    taken = set(existing) | {skill['name'].strip().casefold() for skill in setup.get('skills', [])}
    skills = []
    for skill in setup.get('skills', []):
        same_name = existing.get(skill['name'].strip().casefold(), [])
        same = [_same_skill(service, item, skill) for item in same_name]
        if any(equal and item['global_shared'] for equal, item in zip(same, same_name, strict=True)):
            notes.append(f'Skill "{skill["name"]}" is already shared with every agent here.')
            continue
        name = skill['name']
        if not all(same):
            name = free_name(name, taken)
            taken.add(name.casefold())
            notes.append(f'A different skill "{skill["name"]}" already exists here and stays unchanged: '
                         f'the one from the file is offered as "{name}".')
        skills.append({'name': name, 'description': skill['description'], 'text': skill['text']})
    builtin = {item['name'] for items in existing.values() for item in items if item['builtin']}
    notes += [f'Built-in skill "{name}" does not exist in this version.'
              for name in setup.get('builtin_skills', []) if name not in builtin]

    size, offering = setup.get('vm_size'), None
    if size:
        try:
            offerings = (await (await service.cloud_client(parent)).raw('listServiceOfferings', {})).get('serviceoffering', [])
        except Exception:
            offerings = []
        offering = next((o.get('name') or 'unnamed' for o in offerings if (o.get('cpunumber'), o.get('memory')) == (
            size['cpu'], size['memory_mib'])), None)
        if not offering:
            notes.append(f'No compute offering found here for the usual VM size ({size_text(size)}).')
    if not setup.get('prompt', '').strip():
        notes.append('The file contains no prompt: the parent’s prompt is used unless you enter one.')
    return {'name': setup['name'], 'prompt': setup.get('prompt', ''), 'model': model, 'thinking': thinking,
            'thinking_options': options, 'switches': switches, 'servers': servers, 'skills': skills,
            'vm_size': size, 'offering': offering, 'notes': notes}


async def create(service, identity, parent_id, name, model=None, instructions=None, *, thinking=None, switches=None,
                 servers=(), skills=()):
    """Create the subgroup, then apply the rest as the person. Returns the agent and what could not be applied."""
    _owner(identity)
    parent = await service.authorize(identity, parent_id)
    for skill in skills:
        check_skill(skill)
    _unique([skill['name'] for skill in skills], 'The skills')
    existing = await _named_skills(service, identity)
    for skill in skills:
        if not all(_same_skill(service, item, skill) for item in existing.get(skill['name'].strip().casefold(), [])):
            raise ValueError(f'A different skill named "{skill["name"]}" already exists here. Choose another name.')
    # create_subgroup answers a finished name with the existing agent; an import must never change that one.
    if service.store.one("SELECT 1 FROM provisioning WHERE parent_id=? AND name=? AND existing_domain=0 AND phase='complete'",
                         (parent_id, name)):
        raise ValueError(f'"{name}" already exists under {parent["name"]}. Choose another name.')
    policy, selected = MCP(service), None
    if off := {server['id'] for server in servers if not server['enabled']}:
        chain = await service.agent_chain(parent)
        selected = sorted(key for key in policy.selected_servers(parent) - off if policy.server_enabled(chain, key))
    child = await service.create_subgroup(
        parent_id, name, model, instructions, enabled_mcp_servers=selected,
        mcp_tools={server['id']: server['tools'] for server in servers if server['enabled'] and server['tools'] is not None} or None)
    problems = []
    columns = {'request_escalation': 'escalation_requests_enabled', 'owner_ssh_public_key': 'owner_ssh_key_enabled'}
    options = {columns[key]: value for key, value in (switches or {}).items()}
    if thinking:
        options['thinking'] = thinking
    row = await service.agent(child['id'])
    # A creation resumed after an interruption still carries the texts of its first attempt.
    texts = (row['model'] if model is None else model, row['instructions'] if instructions is None else instructions)
    if options or texts != (row['model'], row['instructions']):
        try:
            await service.update_agent(identity, child['id'], row['provider_id'], *texts, **options)
        except Exception as exc:
            problems.append(f'Prompt, tool switches and thinking level: {diagnose(exc)}')
    for skill in skills:
        try:
            await service.save_skill(identity, child['id'], skill['name'], skill['description'], skill['text'])
        except Exception as exc:
            problems.append(f'Skill "{skill["name"]}": {diagnose(exc)}')
    service.store.audit(identity['userid'], 'import-agent-setup', child['id'])
    return child, problems

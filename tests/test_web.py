import asyncio
import re
import time
from contextlib import asynccontextmanager

import pytest
from nicegui import ui
from nicegui.testing.user_simulation import user_simulation as nicegui_user_simulation

from dirigentenstab import web_chat
from dirigentenstab.web import build_ui, hierarchy_nodes, history_parts


@asynccontextmanager
async def user_simulation():
    async with nicegui_user_simulation() as user:
        user.javascript_rules[re.compile(r'dsDraft\.open\(')] = lambda _: ''  # no stored draft in the simulated browser
        # Nothing stored for the reads made on page load: unanswered, each times out after 1 s and notifies, so a slow run fails.
        user.javascript_rules[re.compile(r'try \{ return localStorage\.getItem\("dirigentenstab\.(theme|sidebar|notifications)')] = (
            lambda _: None)
        yield user


class AgentCapabilities:
    platform_status = staticmethod(lambda: None)
    dashboard_url = staticmethod(lambda identity: '')

    class store:
        @staticmethod
        def one(*args):
            return None

        @staticmethod
        def execute(*args):
            pass

        @staticmethod
        def all(*args):
            return []

    def register_terminal_session(self, session):
        pass

    def unregister_terminal_session(self, session):
        pass

    async def vm_overview(self, identity, agent_id):
        return []

    async def subgroup_capability(self, agent_id):
        return True

    def escalation_request_limit(self):
        return 3

    def run_slots(self):
        return 4

    async def agent_shell_host(self, fresh=False):
        return ''

    def agent_shell_hosts(self):
        return []

    async def list_escalation_requests(self, identity):
        return []

    async def escalation_access(self, agent):
        return {'selected': True, 'allowed': True, 'enabled': True}

    async def owner_ssh_key_access(self, agent):
        return {'selected': bool(agent.get('owner_ssh_key_enabled', True)),
                'allowed': True}

    async def provider_configuration(self, identity, agent_id):
        providers = await self.providers(identity)
        return {'providers': providers, 'selected': [row['id'] for row in providers], 'allowed': None}

    def secret_names(self):
        return []

    async def secret_configuration(self, identity, agent):
        return {'names': [], 'selected': [], 'allowed': None}


def test_tree_uses_cloudstack_parents_and_only_safe_agent_labels():
    data = {
        'domains': [{'id': 'root', 'name': 'ROOT'},
                    {'id': 'research', 'parentdomainid': 'root', 'name': 'Research'},
                    {'id': 'training', 'parentdomainid': 'research', 'name': 'Training'}],
        'agents': [{'id': 'local', 'domain_id': 'training', 'name': 'Trainer', 'model': 'local-model',
                    'runtime': 'DO-NOT-EXPOSE'}],
        'users': [{'id': 'human', 'domainid': 'research', 'username': 'alice'}],
    }
    nodes = hierarchy_nodes(data)
    research = nodes[0]
    training = research['children'][0]
    assert training == {'id': 'agent:local', 'label': 'Trainer', 'icon': 'smart_toy', 'children': []}
    assert 'Administrator: alice' not in str(nodes)
    assert 'DO-NOT-EXPOSE' not in str(nodes)


def test_tree_preserves_scoped_root_without_inventing_missing_parent():
    nodes = hierarchy_nodes({'domains': [{'id': 'research', 'name': 'Research', 'parentdomainid': 'hidden'}]},
                            show_all_domains=True)
    assert nodes == [{'id': 'domain:research', 'label': 'Research', 'icon': 'folder', 'children': []}]


def test_global_admin_is_separate_above_preserved_domain_tree():
    nodes = hierarchy_nodes({
        'domains': [{'id': 'native', 'name': 'ROOT', 'level': 0},
                    {'id': 'main-domain', 'name': 'Agents', 'parentdomainid': 'native'},
                    {'id': 'child-domain', 'name': 'Research', 'parentdomainid': 'main-domain'}],
        'agents': [{'id': 'main', 'name': 'Agents', 'domain_id': 'main-domain', 'is_main': True},
                   {'id': 'global', 'name': 'Custom global name', 'domain_id': 'native', 'is_global': True},
                   {'id': 'child', 'name': 'Research', 'domain_id': 'child-domain'}],
    })
    assert nodes[0] == {'id': 'agent:global', 'label': 'Global Admin',
                        'icon': 'admin_panel_settings', 'children': []}
    assert nodes[1]['id'] == 'agent:main' and nodes[1]['label'] == 'Main Agent'
    assert nodes[1]['children'] == [{'id': 'agent:child', 'label': 'Research',
                                     'icon': 'smart_toy', 'children': []}]


def test_hierarchy_nodes_modes_and_alias_display():
    data = {
        'domains': [{'id': 'native', 'name': 'ROOT', 'level': 0},
                    {'id': 'eng-domain', 'name': 'Engineering', 'parentdomainid': 'native'}],
        'agents': [{'id': 'eng-agent', 'name': 'Eng Admin', 'domain_id': 'eng-domain'}],
        'vms': [
            {'id': 'vm-1', 'name': 'ds-vm-1111', 'displayname': 'my-custom-vm', 'owner_agent': 'eng-agent'},
            {'id': 'vm-2', 'name': 'ds-vm-2222', 'displayname': 'ds-vm-2222', 'owner_agent': 'eng-agent'},
            {'id': 'vm-3', 'name': 'ds-vm-3333', 'owner_agent': 'eng-agent'},
        ],
    }
    nodes = hierarchy_nodes(data, mode=['Agents'])
    assert 'ds-vm-1111' not in str(nodes)
    assert 'my-custom-vm' not in str(nodes)

    nodes = hierarchy_nodes(data, mode=['Agents', 'VMs'])
    labels = [c['label'] for c in nodes[0]['children']]
    assert labels == ['ds-vm-1111', 'ds-vm-2222', 'ds-vm-3333']

    nodes = hierarchy_nodes(data, mode=['Agents', 'VMs'], show_aliases=True)
    labels = [c['label'] for c in nodes[0]['children']]
    assert labels == ['ds-vm-2222', 'ds-vm-3333', 'my-custom-vm']

    nodes = hierarchy_nodes(data, mode=['VMs'], show_aliases=True)
    assert len(nodes) == 1
    assert nodes[0]['selectable'] is False
    assert [c['label'] for c in nodes[0]['children']] == ['ds-vm-2222', 'ds-vm-3333', 'my-custom-vm']


def test_history_excludes_system_instructions_and_keeps_tool_activity():
    history = {'messages': [
        {'kind': 'request', 'parts': [{'part_kind': 'system-prompt', 'content': 'internal instructions'},
                                     {'part_kind': 'user-prompt', 'content': '<script>alert(1)</script>'}]},
        {'kind': 'response', 'parts': [{'part_kind': 'tool-call', 'tool_name': 'list_vms', 'args': {'id': 'vm'}}]},
        {'kind': 'request', 'parts': [{'part_kind': 'tool-return', 'tool_name': 'list_vms', 'content': {'ok': True}}]},
        {'kind': 'response', 'parts': [{'part_kind': 'text', 'content': 'Ready'}]},
    ]}
    parts = list(history_parts(history))
    assert parts[0] == ('human', '<script>alert(1)</script>')
    assert parts[-1] == ('agent', 'Ready')
    assert len(parts) == 4
    assert 'internal instructions' not in str(parts)


@pytest.mark.asyncio
async def test_real_ui_direct_chat_and_callback_reauthentication(monkeypatch, caplog):
    agent = {'id': 'agent', 'name': 'Research agent', 'domain_id': 'domain',
             'account_id': 'cloud-account', 'model': 'local-model',
             'instructions': 'Original prompt'}

    class Auth:
        calls = 0
        enabled = True

        async def identity(self, token, renew=True):
            assert token == 'session'
            self.calls += 1
            if not self.enabled:
                raise PermissionError('Disabled CloudStack account')
            return {'userid': 'human', 'username': 'alice', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}

    class Service(AgentCapabilities):
        rotations = []
        updates = []

        async def hierarchy(self, identity):
            return {'domains': [{'id': 'domain', 'name': 'Research', 'path': '/ROOT/Research'}],
                    'agents': [agent], 'users': []}

        async def authorize(self, identity, agent_id):
            assert identity['userid'] == 'human' and agent_id == 'agent'
            return agent

        async def providers(self, identity):
            return []

        async def rotate_credentials(self, identity, agent_id):
            self.rotations.append((identity['userid'], agent_id))

        async def update_agent(self, identity, agent_id, provider_id, model, instructions, *, thinking='default', **compaction):
            self.updates.append((identity['userid'], agent_id, instructions))
            agent['instructions'] = instructions
            agent['thinking'] = thinking
            if 'owner_ssh_key_enabled' in compaction:
                agent['owner_ssh_key_enabled'] = compaction['owner_ssh_key_enabled']

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()
        async def start(self):
            pass

        sent = []
        release = asyncio.Event()
        finished = asyncio.Event()
        fail = False
        status = 'running'
        rows = {}
        restored = []

        async def conversations(self, identity, agent_id):
            return [{'id': key, 'title': value['title'], 'pinned': 0, 'activity': 1} for key, value in self.rows.items()]

        async def restore(self, identity, conversation_id):
            self.restored.append(conversation_id)
            return self.rows[conversation_id]

        async def submit(self, identity, agent_id, conversation_id, prompt, images=()):
            self.sent.append((identity['userid'], agent_id, prompt))
            conversation_id = conversation_id or f'conversation-{len(self.rows)}'
            row = {'id': conversation_id, 'agent_id': agent_id, 'title': prompt, 'messages': [],
                   'runs': [{'id': conversation_id, 'status': 'running', 'events': []}]}
            self.rows[conversation_id] = row
            async def finish():
                await self.release.wait()
                row['messages'] = [{'parts': [{'part_kind': 'text', 'content': 'Hello'}]}]
                row['runs'][-1]['status'] = 'failed' if self.fail else 'completed'
                self.finished.set()
            asyncio.create_task(finish())
            return {'conversation_id': conversation_id, 'operation_id': conversation_id, 'status': 'running'}

    auth, runtime, service = Auth(), Runtime(), Service()
    from types import SimpleNamespace
    service.store = SimpleNamespace(one=lambda *args: None, execute=lambda *args: None, all=lambda *args: [dict(id=key, agent_id='agent', title=value['title'],
        operation_id=key, status=value['runs'][-1]['status'], updated=1 if value['runs'][-1]['status'] == 'running' else 2)
        for key, value in runtime.rows.items()])
    async with user_simulation() as user:
        build_ui(service, auth, runtime)
        login = await user.http_client.get('/login')
        assert login.status_code == 200
        assert 'action="/auth/login"' in login.text and '/_nicegui_ws' not in login.text
        assert 'href="/signet.svg"' in login.text
        signet = await user.http_client.get('/signet.svg')
        assert signet.status_code == 200 and signet.headers['content-type'].startswith('image/svg+xml')
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        await user.should_see('Virtual machines')  # initial agent render finished
        await user.should_not_see('Select an agent to begin')
        await user.should_not_see('Chat directly with an agent')
        toggle = next(iter(user.find('hierarchy_toggle').elements))
        heading = next(iter(user.find('agent_details_toggle').elements))
        assert isinstance(toggle.parent_slot.parent, ui.header)
        assert isinstance(heading.parent_slot.parent, ui.header)
        assert heading.props['aria-label'] == 'Agent details'
        assert not any('Sign out' in getattr(child, 'content', '') or getattr(child, 'text', '') == 'Sign out'
                       for child in toggle.parent_slot.parent.descendants())
        await user.should_not_see('hub_activity')
        settings_button = next(iter(user.find('settings_button').elements))
        assert settings_button.text == 'Settings'
        await user.should_not_see('agent_selector')
        assert toggle.props['aria-label'] == 'Open agent hierarchy'
        assert auth.calls >= 2, user.notify.messages
        assert not user.notify.messages, user.notify.messages
        await user.should_see('Administrator account: cloud-account')
        details = next(iter(user.find('agent_details').elements))
        assert heading.text == 'Research agent' and heading.enabled
        menu = next(element for element in details.ancestors() if isinstance(element, ui.menu))
        assert menu.value is False
        labels = list(details.default_slot.children[0].descendants())
        assert {element.text for element in labels if isinstance(element, (ui.label, ui.badge))} == {
            'Research agent', 'Domain administrator'}
        actions = list(details.default_slot.children[1].descendants())
        assert {element.text for element in actions if isinstance(element, ui.button)} == {'Configure', 'Create subgroup'}
        user.find('Message').type('Hello research')
        user.find('Send').click()
        user.find('Send').trigger('click')
        await user.should_see('thinking_indicator')
        runtime.release.set()
        await asyncio.sleep(1.1)
        await user.should_see('Hello')
        await user.should_not_see('thinking_indicator')
        restored_count = len(runtime.restored)
        await asyncio.sleep(1.1)
        assert len(runtime.restored) == restored_count, 'Idle polling must not decrypt unchanged history'
        assert runtime.sent == [('human', 'agent', 'Hello research')]
        user.find('Configure').click()
        await user.should_see('Rotate credentials')
        owner_access = next(iter(user.find(kind=ui.checkbox, content='Access owner SSH public key').elements))
        assert owner_access.value is True and owner_access.enabled
        user.find('Access owner SSH public key').click()
        user.find('System prompt').clear().type('Explain research in German.')
        before_save = auth.calls
        user.find('Save').click()
        await asyncio.sleep(0.1)
        assert service.updates == [('human', 'agent', 'Explain research in German.')]
        assert auth.calls > before_save
        user.find('Configure').click()
        await user.should_see('Explain research in German.')
        assert not next(iter(user.find(kind=ui.checkbox, content='Access owner SSH public key').elements)).value
        user.find('Rotate credentials').click()
        await asyncio.sleep(0.1)
        assert service.rotations == [('human', 'agent')]
        assert auth.calls >= 4
        user.find('Cancel').click()
        user.find('New conversation').click()
        await asyncio.sleep(0.05)
        runtime.fail = True
        runtime.release.clear()
        user.find('Message').type('Exercise failed reply')
        user.find('Send').click()
        await user.should_see('thinking_indicator')
        runtime.release.set()
        await asyncio.sleep(1.1)
        await user.should_see('Failed')
        await user.should_not_see('thinking_indicator')
        redirects = []
        monkeypatch.setattr(user.navigate, 'to', redirects.append)
        auth.enabled = False
        user.find('New conversation').click()
        await asyncio.sleep(0.1)
        assert redirects == ['/login']
        auth.enabled, runtime.fail = True, False
        runtime.release.clear()
        runtime.finished.clear()
        user.find('Message').type('Finish after closing this page')
        user.find('Send').click()
        await user.should_see('thinking_indicator')
        user.client.delete()
        runtime.release.set()
        await asyncio.wait_for(runtime.finished.wait(), 1)
        await asyncio.sleep(0.05)
        assert 'has been deleted' not in caplog.text


def test_main_agent_metadata_and_literal_legacy_names_are_not_guessed():
    nodes = hierarchy_nodes({
        'domains': [{'id': 'native', 'name': 'ROOT', 'path': 'ROOT'},
                    {'id': 'main-domain', 'name': 'Agents--ds-00000000000000000000', 'parentdomainid': 'native'},
                    {'id': 'child-domain', 'name': 'Research--ds-aabbcc', 'parentdomainid': 'main-domain'},
                    {'id': 'legacy', 'name': 'Meaningful--ds-1234', 'parentdomainid': 'child-domain'}],
        'agents': [{'id': 'main', 'name': 'Agents', 'domain_id': 'main-domain', 'is_main': True},
                    {'id': 'child', 'name': 'Research', 'domain_id': 'child-domain'}],
        'users': [{'id': 'human', 'username': 'alice', 'domainid': 'main-domain'}],
    }, show_all_domains=True)
    assert nodes[0]['label'] == 'Main Agent' and nodes[0]['icon'] == 'smart_toy'
    assert nodes[0]['children'][0]['label'] == 'Research'
    assert nodes[0]['children'][0]['children'][0]['label'] == 'Meaningful--ds-1234'
    assert 'alice' not in str(nodes) and 'Agents--ds-' not in str(nodes)


@pytest.mark.parametrize('manage,all_tools', [(True, False), (False, False), (True, True)])
async def test_mcp_ui_separates_server_administration_and_agent_assignments(monkeypatch, manage, all_tools):
    from dirigentenstab import mcp

    agent = {'id': 'agent', 'name': 'Research agent', 'domain_id': 'domain',
             'account_id': 'cloud-account', 'model': 'local-model'}
    identity = {'userid': 'human', 'username': 'alice', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}

    class Auth:
        calls = 0
        enabled = True

        async def identity(self, token, renew=True):
            assert token == 'session'
            self.calls += 1
            if not self.enabled:
                raise PermissionError('Session expired')
            return identity

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'domain', 'name': 'Research'}], 'agents': [agent], 'users': []}

        async def authorize(self, current, agent_id):
            assert current == identity and agent_id == 'agent'
            return agent

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()
        async def start(self):
            pass

        async def conversations(self, current, agent_id):
            return []

    class Integration:
        saved = []
        assigned = []
        discoveries = []
        fail = False
        fail_save = False
        block_once = False
        started = asyncio.Event()
        release = asyncio.Event()

        def __init__(self, service):
            pass

        async def configuration(self, current, agent_id):
            assert current == identity and agent_id == 'agent'
            return {'can_manage_servers': manage, 'servers': [
                {'id': 'search', 'name': 'Search service', 'url': 'https://search.example/mcp',
                 'enabled': True, 'tools': ['*'] if all_tools else [], 'allowed_tools': None if manage else ['web_search']},
                {'id': 'other', 'name': 'Other service', 'url': 'https://other.example/mcp',
                 'enabled': True, 'tools': [], 'allowed_tools': None if manage else ['other_tool']}]}

        async def save_server(self, current, name, url, token=None, server_id=None, enabled=True):
            assert current == identity and manage
            if self.fail_save:
                raise ValueError('Invalid MCP endpoint')
            self.saved.append((name, url, token, server_id, enabled))
            return 'search'

        async def set_enabled(self, current, agent_id, server_id, enabled):
            assert isinstance(enabled, bool)

        async def assign(self, current, agent_id, server_id, tools):
            assert current == identity
            self.assigned.append((agent_id, server_id, tools))

        async def discover(self, current, agent_id, server_id):
            assert current == identity and agent_id == 'agent'
            self.discoveries.append(server_id)
            if self.fail:
                raise RuntimeError('private discovery payload and API credential')
            if server_id == 'search' and self.block_once:
                Integration.block_once = False
                self.started.set()
                await self.release.wait()
                return [{'name': 'stale_tool', 'description': 'This stale result must be ignored'}]
            if server_id == 'other':
                return [{'name': 'other_tool', 'description': 'A tool from the other server'}]
            return [{'name': 'web_search', 'description': 'Search the public web'}] + (
                [{'name': 'web_extract', 'description': 'Read a public web page'}] if manage else [])

    monkeypatch.setattr(mcp, 'MCP', Integration)
    auth = Auth()
    async with user_simulation() as user:
        build_ui(Service(), auth, Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        user.find('hierarchy').trigger('update:selected', 'agent:agent')
        await user.should_see('Configure')
        user.find('Configure').click()
        await user.should_see('System prompt')
        user.find('MCP tools').click()
        await user.should_see('Search the public web')
        assert Integration.discoveries == ['search']
        assert next(iter(user.find(kind=ui.checkbox, content='web_search').elements)).value == all_tools
        if all_tools:
            assert next(iter(user.find(kind=ui.checkbox, content='web_extract').elements)).value
            await user.should_not_see('(unavailable)')
            user.find(kind=ui.checkbox, content='web_extract').click()
            user.find('Save assigned tools').click()
            await user.should_see('Assigned tools saved for this agent.')
            assert Integration.assigned == [('agent', 'search', ['web_search'])]
            return
        if manage:
            await user.should_see('API key / bearer token (blank keeps existing)')
            before_save = auth.calls
            user.find('Save server settings').click()
            await user.should_see('Server saved.')
            assert Integration.saved == [('Search service', 'https://search.example/mcp', None, 'search', True)]
            assert auth.calls > before_save
            user.find('Clear saved bearer token').click()
            user.find('Save server settings').click()
            await asyncio.sleep(0.1)
            assert Integration.saved[-1][2] == ''
        else:
            await user.should_not_see('API key / bearer token (blank keeps existing)')
            await user.should_not_see('Save server settings')
            await user.should_see('Ancestor allows: web_search')
        await user.should_see('Search the public web')
        user.find(kind=ui.checkbox, content='web_search').click()
        before_save = auth.calls
        user.find('Save assigned tools').click()
        await user.should_see('Assigned tools saved for this agent.')
        assert Integration.assigned == [('agent', 'search', ['web_search'])]
        assert auth.calls > before_save
        Integration.fail = True
        user.find(kind=ui.button, content='Refresh tools').click()
        await user.should_see('Your selections are preserved.')
        await user.should_see('private discovery payload')
        assert next(iter(user.find(kind=ui.checkbox, content='web_search').elements)).value
        assert not next(iter(user.find(kind=ui.button, content='Save assigned tools').elements)).enabled
        user.find('Save assigned tools').click()
        assert Integration.assigned == [('agent', 'search', ['web_search'])]
        Integration.fail = False
        user.find(kind=ui.button, content='Refresh tools').click()
        await user.should_see('tools available.')
        assert next(iter(user.find(kind=ui.checkbox, content='web_search').elements)).value
        if manage:
            assert not next(iter(user.find(kind=ui.checkbox, content='web_extract').elements)).value
            Integration.block_once = True
            user.find(kind=ui.button, content='Refresh tools').click()
            await asyncio.wait_for(Integration.started.wait(), timeout=1)
            Integration.fail_save = True
            user.find('Save server settings').click()
            await user.should_see('Server settings were not confirmed.')
            assert next(iter(user.find(kind=ui.button, content='Refresh tools').elements)).enabled
            assert not next(iter(user.find(kind=ui.button, content='Save assigned tools').elements)).enabled
            assert next(iter(user.find(kind=ui.checkbox, content='web_search').elements)).value
            Integration.fail_save = False
            user.find(kind=ui.button, content='Refresh tools').click()
            await user.should_see('2 tools available.')
            Integration.release.set()
            await asyncio.sleep(0.05)
            await user.should_not_see('stale_tool')
            Integration.started.clear()
            Integration.release.clear()
            Integration.block_once = True
            user.find(kind=ui.button, content='Refresh tools').click()
            await asyncio.wait_for(Integration.started.wait(), timeout=1)
            user.find('MCP server').trigger('update:modelValue', {'value': 2})
            await user.should_see('A tool from the other server')
            user.find(kind=ui.checkbox, content='other_tool').click()
            Integration.release.set()
            await asyncio.sleep(0.05)
            await user.should_not_see('stale_tool')
            assert next(iter(user.find(kind=ui.checkbox, content='other_tool').elements)).value
            user.find('MCP server').trigger('update:modelValue', {'value': 1})
            await user.should_see('Search the public web')
            assert next(iter(user.find(kind=ui.checkbox, content='web_search').elements)).value
            user.find('MCP server').trigger('update:modelValue', {'value': 2})
            await user.should_see('A tool from the other server')
            assert next(iter(user.find(kind=ui.checkbox, content='other_tool').elements)).value
            user.find('MCP server').trigger('update:modelValue', {'value': 1})
            await user.should_see('Search the public web')
        redirects = []
        monkeypatch.setattr(user.navigate, 'to', redirects.append)
        auth.enabled = False
        user.find('Save assigned tools').click()
        await asyncio.sleep(0.1)
        assert redirects == ['/login']
        assert Integration.assigned == [('agent', 'search', ['web_search'])]


async def test_thinking_selector_uses_reported_levels_preserves_settings_and_ignores_stale_discovery():
    agent = {'id': 'agent', 'name': 'Research agent', 'domain_id': 'domain', 'account_id': 'account',
             'provider_id': 'reported', 'model': 'model-a', 'thinking': 'high'}
    identity = {'userid': 'human', 'username': 'alice', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}

    class Auth:
        async def identity(self, token, renew=True):
            return identity

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'domain', 'name': 'Research'}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            assert current == identity and agent_id == 'agent'
            return agent

        async def providers(self, current):
            return [{'id': 'reported', 'name': 'Reported'}, {'id': 'local', 'name': 'Local'},
                    {'id': 'unavailable', 'name': 'Unavailable'}]

        async def update_agent(self, current, agent_id, provider_id, model, instructions, *, thinking, **compaction):
            assert current == identity and agent_id == 'agent'
            agent.update(provider_id=provider_id, model=model, instructions=instructions, thinking=thinking)

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()
        async def start(self):
            pass

        block = False
        started = asyncio.Event()
        release = asyncio.Event()

        async def conversations(self, current, agent_id):
            return []

        async def models(self, current, provider_id):
            return ['model-a', 'model-b']

        async def context_limits(self, current, provider_id, model_id, context_window=None, max_output_tokens=None):
            return {'context_window': None, 'response_reserve': 8192, 'usable_tokens': None, 'source': 'No context metadata.'}

        async def thinking_capabilities(self, current, provider_id, model_id):
            assert current == identity
            if provider_id == 'unavailable':
                raise RuntimeError('Private model API failure payload')
            if self.block and provider_id == 'reported' and model_id == 'model-b':
                self.started.set()
                await self.release.wait()
                return {'options': {'default': 'Model default', 'max': 'Max'}, 'source': 'Stale response'}
            if model_id == 'model-b':
                return {'options': {'default': 'Model default', 'off': 'Off', 'on': 'On'},
                        'source': 'Model API reports a thinking toggle'}
            return {'options': {'default': 'Model default', 'low': 'Low', 'high': 'High', 'max': 'Max'},
                    'source': 'Model API effort.supported_levels'}

    runtime = Runtime()
    async with user_simulation() as user:
        build_ui(Service(), Auth(), runtime)
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        user.find('hierarchy').trigger('update:selected', 'agent:agent')
        await user.should_see('Configure')
        user.find('Configure').click()
        await user.should_see('Model API effort.supported_levels')
        selector = next(iter(user.find(kind=ui.select, content='Thinking level').elements))
        assert selector.value == 'high'
        assert list(selector.options) == ['default', 'low', 'high', 'max']
        user.find('Thinking level').trigger('update:modelValue', {'value': 3})
        user.find('Save').click()
        await asyncio.sleep(0.05)
        assert agent['thinking'] == 'max'
        user.find('Configure').click()
        await user.should_see('Model API effort.supported_levels')
        selector = next(iter(user.find(kind=ui.select, content='Thinking level').elements))
        assert selector.value == 'max'
        runtime.block = True
        user.find('Model ID').trigger('update:modelValue', {'value': 1})
        await asyncio.wait_for(runtime.started.wait(), timeout=1)
        user.find('Model provider').trigger('update:modelValue', {'value': 1})
        await user.should_see('Model API reports a thinking toggle')
        assert selector.options == {'default': 'Model default', 'off': 'Off', 'on': 'On'}
        assert selector.value == 'default'
        runtime.release.set()
        await asyncio.sleep(0.05)
        await user.should_not_see('Stale response')
        assert selector.options == {'default': 'Model default', 'off': 'Off', 'on': 'On'}
        user.find('Model provider').trigger('update:modelValue', {'value': 2})
        await user.should_see('Thinking support could not be verified')
        await user.should_see('Private model API failure payload')
        assert selector.options == {'default': 'Model default'} and selector.value == 'default'


@pytest.mark.parametrize('restored,final_status', [(False, 'interrupted'), (False, 'reconciliation'), (True, 'interrupted'), (True, 'running')])
async def test_stop_agent_cancels_owned_run_preserves_partial_reply_and_restores_controls(restored, final_status):
    identity = {'userid': 'human', 'username': 'alice', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}
    agent = {'id': 'agent', 'name': 'Research', 'domain_id': 'domain', 'account_id': 'account'}

    class Auth:
        async def identity(self, token, renew=True):
            return identity

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'domain', 'name': 'Research'}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            assert current == identity and agent_id == 'agent'
            return agent

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()
        async def start(self):
            pass

        status = 'running'
        task = None
        stopped = []

        async def conversations(self, current, agent_id):
            return [{'id': 'conversation', 'title': 'Owned running task', 'pinned': 0, 'activity': 1}]

        async def restore(self, current, conversation_id):
            assert current == identity and conversation_id == 'conversation'
            return {'id': conversation_id, 'agent_id': 'agent', 'messages': [
                {'kind': 'response', 'parts': [{'part_kind': 'text', 'content': 'Partial reply retained'}]}],
                'runs': [{'id': 'operation', 'status': self.status, 'events': [],
                          'budget': {'reason': 'stopped', 'resumable': self.status == 'interrupted'}}]}

        async def submit(self, current, agent_id, conversation_id, prompt, images=()):
            return {'conversation_id': 'conversation', 'operation_id': 'operation', 'status': 'running'}

        async def stop(self, current, operation_id):
            assert current == identity and operation_id == 'operation'
            self.stopped.append(operation_id)
            if self.task:
                self.task.cancel()
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass
            else:
                self.status = final_status
            return {'operation_id': operation_id, 'status': self.status}

    runtime = Runtime()
    async with user_simulation() as user:
        build_ui(Service(), Auth(), runtime)
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        user.find('hierarchy').trigger('update:selected', 'agent:agent')
        await user.should_see('Configure')
        if not restored:
            user.find('New conversation').click()
            await user.should_not_see('Stop conversation')
        if restored:
            user.find('Conversation').trigger('update:modelValue', {'value': 0})
        else:
            user.find('Message').type('Run a task')
            user.find('Send').click()
        await user.should_see('Stop conversation')
        await user.should_not_see('Send')
        user.find('Message').type('interrupt text')
        await user.should_see('Send')
        await user.should_not_see('Stop conversation')
        user.find('Message').clear()
        await user.should_see('Stop conversation')
        await user.should_not_see('Send')
        await user.should_see('Partial reply retained')
        user.find('Stop conversation').click()
        if final_status == 'running':
            await user.should_see('Stop requested')
            await user.should_see('Stopping…')
            await user.should_see('Stop conversation')
            assert next(iter(user.find(kind=ui.textarea, content='Message').elements)).enabled
            return
        await user.should_see('Blocked / paused' if final_status == 'reconciliation' else 'Stopped')
        await user.should_not_see('Stop conversation')
        await user.should_not_see('thinking_indicator')
        await user.should_not_see('Compacting context…')
        await user.should_see('Partial reply retained')
        assert runtime.stopped == ['operation']
        assert next(iter(user.find(kind=ui.textarea, content='Message').elements)).enabled
        user.find('Message').type('Next task')
        assert next(iter(user.find('Send').elements)).enabled


async def test_compaction_configuration_persists_and_context_meter_restores():
    agent = {'id': 'agent', 'name': 'Research', 'domain_id': 'domain', 'account_id': 'account',
             'provider_id': 'main', 'model': 'model-a', 'auto_compact_percent': None}
    identity = {'userid': 'human', 'username': 'alice', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}

    class Auth:
        async def identity(self, token, renew=True):
            return identity

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'domain', 'name': 'Research'}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return [{'id': 'main', 'name': 'Main'}, {'id': 'summary', 'name': 'Summary'}]

        async def update_agent(self, current, agent_id, provider_id, model, instructions, **settings):
            agent.update(provider_id=provider_id, model=model, instructions=instructions, **settings)

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()
        async def start(self):
            pass

        saved_context = {'estimated_tokens': 321, 'context_window': 2000, 'response_reserve': 500,
                         'usable_tokens': 1500, 'percent': 21.4, 'threshold_percent': 75,
                         'source': 'Saved approximate usage'}

        async def conversations(self, current, agent_id):
            return [{'id': 'saved', 'title': 'Saved context', 'pinned': 0, 'activity': 1}]

        async def models(self, current, provider_id):
            return ['summary-small'] if provider_id == 'summary' else ['model-a', 'model-b']

        async def thinking_capabilities(self, current, provider_id, model):
            return {'options': {'default': 'Model default'}, 'source': 'No thinking controls advertised.'}

        async def context_limits(self, current, provider_id, model_id, context_window=None, max_output_tokens=None):
            assert current == identity
            window = context_window or (40000 if model_id == 'model-a' else None)
            reserve = min(8192, max(1, window // 4)) if window else 8192
            return {'context_window': window, 'response_reserve': reserve,
                    'usable_tokens': window - reserve if window else None,
                    'source': 'Manual context window override.' if context_window else
                              'Provider API context_window.' if window else 'API context limit unknown.'}

        async def restore(self, current, conversation_id):
            return {'id': 'saved', 'agent_id': 'agent', 'messages': [], 'runs': [
                {'id': 'run', 'status': 'completed', 'events': [], 'budget': {'context': self.saved_context, 'compactions': 1}}]}

    runtime = Runtime()
    async with user_simulation() as user:
        build_ui(Service(), Auth(), runtime)
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        user.find('hierarchy').trigger('update:selected', 'agent:agent')
        await user.should_see('Configure')
        user.find('Configure').click()
        await user.should_see('Provider API context_window.')
        assert not next(iter(user.find(kind=ui.checkbox, content='Automatically compact context').elements)).value
        assert not next(iter(user.find(kind=ui.number, content='Compact at %').elements)).enabled
        user.find('Compaction provider').trigger('update:modelValue', {'value': 2})
        await user.should_see('Choose a model or enter a custom model ID.')
        user.find('Compaction model').trigger('update:modelValue', {'value': 0})
        user.find('Automatically compact context').click()
        user.find('Context window override').type('20000')
        await user.should_see('Manual context window override.')
        await user.should_see('20,000 − 5,000 response tokens = 15,000 tokens')
        user.find(kind=ui.button, content='Save').click()
        await asyncio.sleep(0.05)
        assert {key: agent[key] for key in ('compaction_provider_id', 'compaction_model', 'auto_compact_percent', 'context_window')} == {
            'compaction_provider_id': 'summary', 'compaction_model': 'summary-small', 'auto_compact_percent': 75, 'context_window': 20000}
        user.find('Configure').click()
        await user.should_see('Manual context window override.')
        assert next(iter(user.find(kind=ui.number, content='Compact at %').elements)).value == 75
        assert next(iter(user.find(kind=ui.select, content='Compaction model').elements)).value == 'summary-small'
        user.find('Model ID').trigger('update:modelValue', {'value': 1})
        user.find('Context window override').clear()
        await user.should_see('API context limit unknown.')
        await user.should_see('Enter a context window override before enabling automatic compaction.')
        user.find('Automatically compact context').click()
        user.find('Compact at %').clear()
        user.find('Compaction provider').trigger('update:modelValue', {'value': 0})
        await user.should_not_see('Compaction model')
        user.find(kind=ui.button, content='Save').click()
        await asyncio.sleep(0.05)
        assert agent['auto_compact_percent'] is None and agent['context_window'] is None
        assert agent['compaction_provider_id'] is None and agent['compaction_model'] == ''
        user.find('Conversation').trigger('update:modelValue', {'value': 0})
        await user.should_see('Completed')
        run_details_menu = next(iter(user.find('run_details_menu').elements))
        assert run_details_menu.value is False
        user.find('run_details_menu').trigger('update:modelValue', True)
        assert run_details_menu.value is True
        await user.should_see('Requests: 0')
        await user.should_see('Context compacted.')
        await user.should_see('Context: ~321 / 1,500 usable tokens (21.4%)')
        await user.should_see('Saved approximate usage')
        runtime.saved_context = runtime.saved_context | {'estimated_tokens': '[redacted]', 'usable_tokens': '[redacted]'}
        user.find('New conversation').click()
        await user.should_not_see('Saved approximate usage')
        user.find('Conversation').trigger('update:modelValue', {'value': 0})
        await user.should_see('Context usage unavailable for this activity.')
        assert not user.notify.messages, user.notify.messages


def test_hub_activity_only_includes_owner_visible_agents_and_latest_run():
    import sqlite3
    from dirigentenstab.web import conversation_activity

    database = sqlite3.connect(':memory:')
    database.row_factory = sqlite3.Row
    database.executescript('CREATE TABLE conversations(id,agent_id,human_id,title);'
                           'CREATE TABLE chat_runs(id,conversation_id,status,created,updated);'
                           'CREATE TABLE conversation_seen(human_id,conversation_id,seen);'
                           "INSERT INTO conversation_seen VALUES('owner','c',2.5);"
                           "INSERT INTO conversations VALUES('c','visible','owner','Owned task'),"
                           "('hidden','hidden','owner','Hidden task'),('other','visible','other','Other owner');"
                           "INSERT INTO chat_runs VALUES('old','c','running',1,1),('new','c','completed',2,3),"
                           "('hidden','hidden','running',2,3),('other','other','running',2,3);")
    class Store:
        def all(self, sql, params):
            return [dict(row) for row in database.execute(sql, params)]
    assert conversation_activity(Store(), 'owner', ['visible']) == [
        {'id': 'c', 'agent_id': 'visible', 'title': 'Owned task', 'operation_id': 'new', 'status': 'completed', 'updated': 3, 'seen': 2.5}]
    assert conversation_activity(Store(), 'owner', []) == []


def test_activity_marker_tracks_seen_state_and_queue():
    from dirigentenstab.web_chat import activity_marker

    run = {'operation_id': 'run', 'updated': 5, 'seen': 4}
    assert activity_marker(run | {'status': 'running'}) == 'running'
    assert activity_marker(run | {'status': 'running'}, {'run'}) == 'queued'
    assert activity_marker(run | {'status': 'completed'}) == 'unread'
    assert activity_marker(run | {'status': 'completed', 'seen': None}) == 'unread'
    assert activity_marker(run | {'status': 'completed', 'seen': 5}) is None
    assert activity_marker(run | {'status': 'interrupted'}) == 'blocked'
    assert activity_marker(run | {'status': 'reconciliation', 'seen': 6}) is None
    assert activity_marker({'status': None}) is None


def test_mark_attention_sets_agent_and_ancestor_nodes_in_place_and_reports_changes():
    from dirigentenstab.web_sidebar import mark_attention

    nodes = [{'id': 'agent:p', 'children': [{'id': 'agent:a', 'children': []}, {'id': 'agent:b', 'children': []}]}]
    assert mark_attention(nodes, {'a': 'unread'})
    assert [nodes[0]['attention'], nodes[0]['children'][0]['attention'], nodes[0]['children'][1].get('attention')] == [
        'unread', 'unread', None]
    assert not mark_attention(nodes, {'a': 'unread'})
    assert mark_attention(nodes, {'a': 'unread', 'b': 'blocked'}) and nodes[0]['attention'] == 'blocked'
    assert mark_attention(nodes, {}) and nodes[0]['attention'] is None


async def test_polling_preserves_conversation_option_values_when_activity_reorders_rows():
    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}
    agent = {'id': 'agent', 'name': 'Research', 'domain_id': 'domain', 'account_id': 'account'}

    class Auth:
        async def identity(self, token, renew=True):
            return identity

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'domain', 'name': 'Research'}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()
        rows = [{'id': 'second', 'title': 'Second task', 'pinned': 0, 'activity': 1}, {'id': 'first', 'title': 'First task', 'pinned': 0, 'activity': 1}]
        restored = []

        async def conversations(self, current, agent_id):
            return self.rows

        async def restore(self, current, conversation_id):
            self.restored.append(conversation_id)
            return {'id': conversation_id, 'agent_id': 'agent', 'messages': [], 'runs': []}

    runtime = Runtime()
    async with user_simulation() as user:
        build_ui(Service(), Auth(), runtime)
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        user.find('hierarchy').trigger('update:selected', 'agent:agent')
        await user.should_see('Configure')
        selector = next(iter(user.find(kind=ui.select, content='Conversation').elements))
        assert list(selector.options) == ['second', 'first']
        poll = next(element for element in user.client.elements.values()
                    if isinstance(element, ui.timer) and element.callback.__name__ == 'poll_activity')
        poll.deactivate()
        # Stopping the first task moves it ahead in the runtime's activity-sorted query.
        runtime.rows = list(reversed(runtime.rows))
        await poll.callback()
        assert list(selector.options) == ['second', 'first']
        user.find('Conversation').trigger('update:modelValue', {'value': 0})
        await user.should_see('Send')
        assert next(iter(user.find('Send').elements)).visible
        await asyncio.sleep(0)
        assert runtime.restored == ['second']


async def test_poll_tick_never_renews_session():
    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}
    agent = {'id': 'agent', 'name': 'Research', 'domain_id': 'domain', 'account_id': 'account'}
    renewals = []

    class Auth:
        async def identity(self, token, renew=True):
            renewals.append(renew)
            return identity

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'domain', 'name': 'Research'}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()

        async def conversations(self, current, agent_id):
            return [{'id': 'first', 'title': 'First task', 'pinned': 0, 'activity': 1}]

        async def restore(self, current, conversation_id):
            return {'id': conversation_id, 'agent_id': 'agent', 'messages': [], 'runs': []}

    async with user_simulation() as user:
        build_ui(Service(), Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        user.find('hierarchy').trigger('update:selected', 'agent:agent')
        await user.should_see('Configure')
        poll = next(element for element in user.client.elements.values()
                    if isinstance(element, ui.timer) and element.callback.__name__ == 'poll_activity')
        poll.deactivate()
        renewals.clear()
        await poll.callback()  # includes the histories() refresh
        assert renewals and not any(renewals)


async def test_polling_updates_text_and_tool_status_without_replacing_history(monkeypatch):
    from types import SimpleNamespace

    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}
    agent = {'id': 'agent', 'name': 'Research', 'domain_id': 'domain', 'account_id': 'account', 'is_main': True}
    call = {'type': 'tool_call', 'name': 'execute_api', 'call_id': 'call', 'operation_id': 'run',
            'content': {'command': 'listVirtualMachines'}}
    result = call | {'type': 'tool_result', 'content': {'virtualmachine': []}}

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'domain', 'name': 'Research'}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()
        version = 0
        async def conversations(self, current, agent_id):
            return [{'id': 'conversation', 'title': 'Task', 'pinned': 0, 'activity': 1}]

        async def restore(self, current, conversation_id):
            return {'id': conversation_id, 'agent_id': 'agent', 'messages': [
                {'parts': [{'part_kind': 'user-prompt', 'content': 'Inspect'}]},
                {'parts': [{'part_kind': 'text', 'content': 'Partial' if not self.version else 'Partial complete'},
                           {'part_kind': 'tool-call', 'tool_call_id': 'call', 'tool_name': 'execute_api'}]},
            ], 'runs': [{'id': 'run', 'status': 'running', 'events': [call] + ([result] if self.version else [])}]}

    runtime = Runtime()
    async def current(token, renew=True):
        return identity

    monkeypatch.setattr(web_chat, 'conversation_activity', lambda *args: [
        {'id': 'conversation', 'agent_id': 'agent', 'title': 'Task', 'operation_id': 'run',
         'status': 'running', 'updated': runtime.version}])
    async with user_simulation() as user:
        build_ui(Service(), SimpleNamespace(identity=current), runtime)
        await user.open('/')
        poll = next(element for element in user.client.elements.values()
                    if isinstance(element, ui.timer) and element.callback.__name__ == 'poll_activity')
        poll.deactivate()
        selector = next(iter(user.find(kind=ui.select, content='Conversation').elements))
        selector.set_value('conversation')
        await user.should_see('Partial')
        text = next(iter(user.find(kind=ui.markdown, content='Partial').elements))
        card = next(iter(user.find(kind=ui.expansion, content='execute_api').elements))
        assert not card.default_slot.children  # a closed card sends no content
        card.set_value(True)
        assert 'listVirtualMachines' in card.default_slot.children[0].text
        runtime.version = 1
        await poll.callback()
        assert not text.is_deleted and text.content == 'Partial complete'
        assert not card.is_deleted and 'Completed' in card.text
        shown = card.default_slot.children[0].text  # the open card follows the run, request and result together
        assert '"request"' in shown and '"result"' in shown and 'listVirtualMachines' in shown
        await poll.callback()
        assert not text.is_deleted and not card.is_deleted


async def test_polling_asks_only_when_something_changed_and_a_hidden_tab_skips_progress(monkeypatch):
    from types import SimpleNamespace

    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}
    agent = {'id': 'agent', 'name': 'Research', 'domain_id': 'domain', 'account_id': 'account', 'is_main': True}
    shown = {'id': 'shown', 'agent_id': 'agent', 'title': 'Shown', 'operation_id': 'run', 'status': 'running', 'updated': 3000}
    other = {'id': 'other', 'agent_id': 'agent', 'title': 'Other', 'operation_id': 'run2', 'status': 'running', 'updated': 3000}
    titles, asked, scripts, denied = [{'id': 'shown', 'title': 'Shown', 'pinned': 0}], [], [], []

    class Service(AgentCapabilities):
        class store(AgentCapabilities.store):
            @staticmethod
            def all(sql, *args):
                return [dict(row) for row in titles] if sql.startswith('SELECT id,title,pinned') else []

        async def hierarchy(self, current):
            return {'domains': [{'id': 'domain', 'name': 'Research'}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()

        async def conversations(self, current, agent_id):
            asked.append('list')
            if denied:
                raise PermissionError('Agent outside your CloudStack domain')
            return [{**row, 'activity': row['updated'], 'pinned': 0} for row in (shown, other)]

        async def pin_conversation(self, current, conversation_id, pinned):
            pass

        async def restore(self, current, conversation_id):
            asked.append('history')
            return {'id': conversation_id, 'agent_id': 'agent', 'messages': [],
                    'runs': [{'id': 'run', 'status': shown['status'], 'events': []}]}

    async def current(token, renew=True):
        return identity

    monkeypatch.setattr(web_chat, 'conversation_activity', lambda *args: [dict(shown), dict(other)])
    async with user_simulation() as user:
        build_ui(Service(), SimpleNamespace(identity=current), Runtime())
        await user.open('/')
        poll = next(element for element in user.client.elements.values()
                    if isinstance(element, ui.timer) and element.callback.__name__ == 'poll_activity')
        poll.deactivate()
        next(iter(user.find(kind=ui.select, content='Conversation').elements)).set_value('shown')
        await user.should_see('Thinking')
        run_javascript = ui.run_javascript
        monkeypatch.setattr(ui, 'run_javascript', lambda code, **options: scripts.append(code) or run_javascript(code, **options))

        async def polled(times=1):
            asked.clear()
            scripts.clear()
            with user.client:
                for _ in range(times):
                    await poll.callback()
            return list(asked)

        def hide(value):
            listener = next(item for item in user.client.layout._event_listeners.values() if item.type == 'tab_hidden')
            user.client.layout._handle_event({'listener_id': listener.id, 'args': value})
        await polled()
        assert await polled(5) == []
        shown['updated'] += 1  # progress of the run on screen: its history, not the list
        assert await polled(5) == ['history']
        titles[0]['pinned'] = 1  # from another browser
        assert await polled(5) == ['list']
        asked.clear()
        # An action lists too. What it showed can be over before the next poll, which would then notice no change.
        user.find('pin_conversation').click()
        for _ in range(500):
            if asked:
                break
            await asyncio.sleep(0.01)
        assert asked == ['list'] and await polled(5) == ['list']
        clock = time.monotonic
        monkeypatch.setattr(web_chat.time, 'monotonic', lambda: clock() + web_chat.LIST_SECONDS)  # relative times go on
        assert await polled(5) == ['list']

        hide(True)
        await polled()
        for _ in range(5):
            shown['updated'] += 1
            assert await polled() == []
        shown['updated'] += web_chat.LIST_SECONDS
        assert await polled() == ['history']
        other['status'] = 'completed'  # marks and notifications do not wait
        assert await polled() == ['list'] and any('run:run2:completed' in code for code in scripts)
        shown['updated'] += 1
        hide(False)
        assert await polled() == ['history']  # the first poll after the tab is visible again
        hide(True)
        await polled()
        shown['status'] = 'completed'
        assert await polled() == ['history', 'list'] and any('run:run:completed' in code for code in scripts)

        # Without permission nothing new is shown or notified, and every poll tries again.
        denied.append(True)
        other.update(status='failed')
        assert await polled(3) == ['list'] * 3 and not scripts
        denied.clear()
        assert await polled() == ['list'] and any('run:run2:failed' in code for code in scripts)


def test_history_displays_only_labeled_offering_system_notifications():
    history = {'messages': [{'parts': [
        {'part_kind': 'system-prompt', 'content': 'private instructions'},
        {'part_kind': 'system-prompt', 'dynamic_ref': 'compute_offering_decision', 'content': 'Offering approved'},
    ]}]}
    assert list(history_parts(history)) == [('notice', 'Compute offering approved and now available.')]


def test_history_hides_provider_converted_offering_notification_instructions():
    history = {'messages': [{'metadata': {'system_notification': 'compute_offering_decision'}, 'parts': [
        {'part_kind': 'user-prompt', 'content': '<system>[System notification: compute offering decision] internal approval instructions</system>'},
    ]}]}
    assert list(history_parts(history)) == [('notice', 'Compute offering approved and now available.')]


def test_history_preserves_real_user_beside_merged_offering_notification():
    history = {'messages': [{'parts': [
        {'part_kind': 'user-prompt', 'content': 'Continue with my VM'},
        {'part_kind': 'user-prompt', 'content': '<system>[System notification: compute offering decision] private data</system>'},
    ]}]}
    assert list(history_parts(history)) == [
        ('human', 'Continue with my VM'), ('notice', 'Compute offering approved and now available.')]


def test_history_displays_generic_escalation_notice_without_machine_instructions():
    history = {'messages': [{'parts': [
        {'part_kind': 'system-prompt', 'dynamic_ref': 'escalation_decision', 'content': 'private result'},
        {'part_kind': 'user-prompt', 'content': '<system>[System notification: escalation decision] private result</system>'},
    ]}]}
    assert list(history_parts(history)) == [('notice', 'Escalation result available.')] * 2


@pytest.mark.parametrize('mode', [
    ['Agents'], ['VMs'], ['Skills'], ['Agents', 'VMs'], ['Agents', 'Skills'],
    ['VMs', 'Skills'], ['Agents', 'VMs', 'Skills'],
])
def test_sidebar_resources_remain_under_creators_and_keep_only_needed_ancestors(mode):
    data = {
        'domains': [{'id': 'root', 'name': 'ROOT', 'level': 0},
                    {'id': 'parent', 'name': 'Parent', 'parentdomainid': 'root'},
                    {'id': 'child', 'name': 'Child', 'parentdomainid': 'parent'},
                    {'id': 'vm-owner', 'name': 'VM owner', 'parentdomainid': 'parent'},
                    {'id': 'empty', 'name': 'Empty', 'parentdomainid': 'parent'}],
        'agents': [{'id': aid, 'domain_id': aid, 'name': aid} for aid in ('parent', 'child', 'vm-owner', 'empty')],
        'vms': [{'id': 'vm', 'name': 'Worker', 'owner_agent': 'vm-owner'}],
        'skills': [{'id': 'skill', 'creator_agent_id': 'child', 'name': 'GPU setup',
                    'description': 'Prepare GPU capacity', 'text': 'FULL-TEXT-MUST-NOT-BE-IN-SIDEBAR'}],
    }
    nodes = hierarchy_nodes(data, mode=mode)
    parent = nodes[0]
    assert parent['id'] == 'agent:parent'
    expected = ['agent:child', 'agent:empty', 'agent:vm-owner'] if 'Agents' in mode else [
        *(['agent:child'] if 'Skills' in mode else []), *(['agent:vm-owner'] if 'VMs' in mode else [])]
    assert [child['id'] for child in parent['children']] == expected
    children = {child['id']: child for child in parent['children']}
    if 'Skills' in mode:
        assert children['agent:child']['children'] == [
            {'id': 'skill:skill', 'label': 'GPU setup', 'icon': 'description', 'children': []}]
    else:
        assert 'GPU setup' not in str(nodes)
    if 'VMs' in mode:
        assert children['agent:vm-owner']['children'] == [
            {'id': 'vm:vm', 'label': 'Worker', 'icon': 'dns', 'state': '', 'children': []}]
    else:
        assert 'Worker' not in str(nodes)
    for node in [parent, *parent['children']]:
        assert node.get('selectable', True) == ('Agents' in mode)
    assert 'FULL-TEXT-MUST-NOT-BE-IN-SIDEBAR' not in str(nodes)
    assert 'Prepare GPU capacity' not in str(nodes)


@pytest.mark.parametrize('mode', [['Skills'], ['Agents', 'Skills'], ['VMs', 'Skills'], ['Agents', 'VMs', 'Skills']])
def test_skills_preserve_creator_agent_on_native_root_and_separate_global_admin(mode):
    nodes = hierarchy_nodes({
        'domains': [{'id': 'root', 'name': 'ROOT', 'level': 0}],
        'agents': [{'id': 'root-creator', 'domain_id': 'root', 'name': 'Root creator'},
                   {'id': 'global', 'domain_id': 'root', 'name': 'Global', 'is_global': True}],
        'skills': [{'id': 'root-skill', 'name': 'Root skill', 'creator_agent_id': 'root-creator'},
                   {'id': 'global-skill', 'name': 'Global skill', 'creator_agent_id': 'global'}],
    }, mode=mode)
    assert [node['id'] for node in nodes] == ['agent:global', 'agent:root-creator']
    assert nodes[0]['children'] == [
        {'id': 'skill:global-skill', 'label': 'Global skill', 'icon': 'description', 'children': []}]
    assert nodes[1]['children'] == [
        {'id': 'skill:root-skill', 'label': 'Root skill', 'icon': 'description', 'children': []}]


async def test_unknown_main_pane_query_ids_fall_back_to_default_agent():
    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}
    agent = {'id': 'agent', 'name': 'Research', 'domain_id': 'domain', 'account_id': 'account', 'is_main': True}

    class Auth:
        async def identity(self, token, renew=True):
            return identity

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'domain', 'name': 'Research'}], 'agents': [agent], 'vms': [], 'skills': []}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()
        async def conversations(self, current, agent_id):
            return []

    async with user_simulation() as user:
        build_ui(Service(), Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        for query in ('agent=nope', 'vm=nope&mode=console', 'skill=nope'):
            await user.open('/?' + query)
            await user.should_see('Configure')
            await user.should_not_see('Console')


async def test_vm_heading_uses_display_name_and_details_list_name_and_id():
    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}
    agent = {'id': 'agent', 'name': 'Research', 'domain_id': 'domain', 'account_id': 'account', 'is_main': True}
    vm = {'id': 'vm-uuid-1', 'name': 'ds-vm-1111', 'displayname': 'build box', 'owner_agent': 'agent'}

    class Auth:
        async def identity(self, token, renew=True):
            return identity

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'domain', 'name': 'Research'}], 'agents': [agent], 'vms': [vm], 'skills': []}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()
        async def conversations(self, current, agent_id):
            return []

    async with user_simulation() as user:
        build_ui(Service(), Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        heading = next(iter(user.find('agent_details_toggle').elements))
        await user.should_see('Virtual machines')  # initial agent render finished
        user.find('hierarchy').trigger('update:selected', 'vm:vm-uuid-1')
        await asyncio.sleep(0.3)
        assert heading.text == 'VM: build box' and heading.enabled
        details = next(iter(user.find('agent_details').elements))
        texts = {e.text for e in details.descendants() if isinstance(e, ui.label)}
        assert {'Name: ds-vm-1111', 'VM ID: vm-uuid-1', 'Display name: build box'} <= texts
        user.find('hierarchy').trigger('update:selected', 'agent:agent')
        await asyncio.sleep(0.3)
        assert heading.text == 'Main Agent'
        assert 'Domain administrator' in {e.text for e in details.descendants() if isinstance(e, ui.badge)}


async def test_outage_on_page_load_shows_retry_state_not_login():
    from dirigentenstab.cloud import CloudError

    class Auth:
        async def identity(self, token, renew=True):
            return {'userid': 'human', 'username': 'alice', 'domainid': 'domain', 'type': 2, 'csrf': 'csrf'}

    class Service(AgentCapabilities):
        error = CloudError('CloudStack temporarily unreachable')

        async def hierarchy(self, current):
            raise self.error

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        async def start(self):
            pass

    service = Service()
    async with user_simulation() as user:
        build_ui(service, Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        await user.should_see('CloudStack unreachable, retrying')
        service.error = CloudError('bad account', rejected=True)
        await user.open('/')
        await user.should_not_see('CloudStack unreachable')


def _foreign_domains_data():
    return {
        'domains': [{'id': 'native', 'name': 'ROOT', 'level': 0},
                    {'id': 'mine', 'name': 'Mine', 'parentdomainid': 'native'},
                    {'id': 'mine-child', 'name': 'Child', 'parentdomainid': 'mine'},
                    {'id': 'foreign', 'name': 'Agents--ds-x-staging', 'parentdomainid': 'native'},
                    {'id': 'foreign-child', 'name': 'Plain', 'parentdomainid': 'foreign'}],
        'agents': [{'id': 'child', 'name': 'Child', 'domain_id': 'mine-child'}],
    }


def _node_ids(nodes):
    return [n['id'] for node in nodes for n in [node, *_node_ids_children(node)]]


def _node_ids_children(node):
    return [{'id': i} for c in node.get('children', []) for i in _node_ids([c])]


def test_sidebar_hides_foreign_domains_by_default_and_keeps_agent_ancestors():
    ids = _node_ids(hierarchy_nodes(_foreign_domains_data()))
    assert ids == ['domain:mine', 'agent:child']
    assert 'foreign' not in str(hierarchy_nodes(_foreign_domains_data()))


def test_sidebar_shows_all_visible_domains_when_toggled():
    ids = _node_ids(hierarchy_nodes(_foreign_domains_data(), show_all_domains=True))
    assert set(ids) == {'domain:mine', 'agent:child', 'domain:foreign', 'domain:foreign-child'}


def test_sidebar_without_any_agent_shows_nothing_until_toggled():
    data = {**_foreign_domains_data(), 'agents': []}
    assert hierarchy_nodes(data) == []
    assert hierarchy_nodes(data, show_all_domains=True)


def test_workspaces_listed_separately_from_vms():
    data = {
        'domains': [{'id': 'd', 'name': 'D', 'level': 0}],
        'agents': [{'id': 'a', 'domain_id': 'd', 'name': 'a'}],
        'vms': [{'id': 'vm', 'name': 'plain', 'owner_agent': 'a'},
                {'id': 'ws', 'name': 'box', 'displayname': 'Box', 'owner_agent': 'a', 'workspace': True}],
    }
    def kids(mode, **kw):
        return [(c['id'], c['label'], c['icon']) for c in hierarchy_nodes(data, mode=mode, **kw)[0]['children']]
    assert kids(['VMs']) == [('vm:vm', 'plain', 'dns')]
    assert kids(['Workspaces'], show_aliases=True) == [('vm:ws', 'Box', 'terminal')]
    assert kids(['VMs', 'Workspaces']) == [('vm:ws', 'box', 'terminal'), ('vm:vm', 'plain', 'dns')]
    assert kids(['Agents']) == []


def test_is_workspace_rule():
    from dirigentenstab.service import is_workspace
    assert is_workspace({'tags': [{'key': 'dirigentenstab-workspace', 'value': 'codex'}]})
    assert is_workspace({'hypervisor': 'External'})
    assert not is_workspace({'hypervisor': 'KVM', 'tags': [{'key': 'other', 'value': 'x'}]})


def test_hierarchy_nodes_sort_modes_keep_global_admin_on_top():
    data = {
        'domains': [{'id': 'native', 'name': 'ROOT', 'level': 0},
                    {'id': 'a', 'name': 'A', 'parentdomainid': 'native'},
                    {'id': 'b', 'name': 'B', 'parentdomainid': 'native'},
                    {'id': 'c', 'name': 'C', 'parentdomainid': 'native'}],
        'agents': [{'id': 'zed', 'name': 'zed', 'domain_id': 'native', 'is_global': True},
                   {'id': 'a1', 'name': 'Alpha', 'domain_id': 'a'},
                   {'id': 'b1', 'name': 'Bravo', 'domain_id': 'b'},
                   {'id': 'c1', 'name': 'Charlie', 'domain_id': 'c'}],
        'vms': [{'id': 'v1', 'name': 'vm-a', 'owner_agent': 'a1', 'state': 'Stopped'},
                {'id': 'v2', 'name': 'vm-b', 'owner_agent': 'a1', 'state': 'Running'},
                {'id': 'v3', 'name': 'vm-c', 'owner_agent': 'a1'}],
    }
    activity = {'a1': {'updated': 5, 'attention': None}, 'b1': {'updated': 9, 'attention': 'unread'},
                'c1': {'updated': 1, 'attention': 'blocked'}}

    def labels(**kwargs):
        return [node['label'] for node in hierarchy_nodes(data, **kwargs)]

    assert labels() == ['Global Admin', 'Alpha', 'Bravo', 'Charlie']
    assert labels(sort='Recent activity', activity=activity) == ['Global Admin', 'Bravo', 'Alpha', 'Charlie']
    assert labels(sort='Attention first', activity=activity) == ['Global Admin', 'Charlie', 'Bravo', 'Alpha']
    assert labels(sort='VM state', activity=activity) == ['Global Admin', 'Alpha', 'Bravo', 'Charlie']
    assert labels(sort='Recent activity') == ['Global Admin', 'Alpha', 'Bravo', 'Charlie']  # no activity: name order
    vms = hierarchy_nodes(data, mode=['Agents', 'VMs'], sort='VM state')[1]['children']
    assert [node['label'] for node in vms] == ['vm-b', 'vm-a', 'vm-c']


async def test_domain_admin_landing_picks_first_agent_and_hides_platform_banner():
    a1 = {'id': 'a1', 'name': 'Alpha', 'domain_id': 'd1', 'account_id': 'acc1'}
    a2 = {'id': 'a2', 'name': 'Beta', 'domain_id': 'd2', 'account_id': 'acc2'}

    class Auth:
        async def identity(self, token, renew=True):
            return {'userid': 'domain-admin', 'username': 'dana', 'domainid': 'd1', 'type': 2, 'csrf': 'csrf'}

    class Service(AgentCapabilities):
        platform_status = staticmethod(lambda: {'version': 1, 'updated': 1e12, 'healthy': False, 'issues': ['host down']})
        visible = [a1, a2]

        async def hierarchy(self, current):
            return {'domains': [{'id': 'd1', 'name': 'D1'}, {'id': 'd2', 'name': 'D2'}], 'agents': self.visible}

        async def authorize(self, current, agent_id):
            return next(a for a in self.visible if a['id'] == agent_id)

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda conversation_id: [])
        queued = set()
        async def conversations(self, current, agent_id):
            return []

    service = Service()
    async with user_simulation() as user:
        build_ui(service, Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        await user.should_see('Virtual machines')
        heading = next(iter(user.find('agent_details_toggle').elements))
        assert heading.text == 'Alpha' and heading.enabled
        await user.should_not_see('platform_banner')
        service.visible = []
        await user.open('/')
        heading = next(iter(user.find('agent_details_toggle').elements))
        assert heading.text == 'Select an agent' and not heading.enabled


async def test_readonly_mcp_log_guards_actions_and_resets_state_and_queue_on_switch():
    a1 = {'id': 'a1', 'name': 'Alpha', 'domain_id': 'd1', 'account_id': 'acc1', 'is_main': True}
    a2 = {'id': 'a2', 'name': 'Beta', 'domain_id': 'd2', 'account_id': 'acc2'}

    class Auth:
        async def identity(self, token, renew=True):
            return {'userid': 'owner', 'username': 'owner', 'domainid': 'd1', 'type': 1, 'csrf': 'csrf'}

    class Service(AgentCapabilities):
        fail_a2 = False

        async def hierarchy(self, current):
            return {'domains': [{'id': 'd1', 'name': 'D1'}, {'id': 'd2', 'name': 'D2'}], 'agents': [a1, a2]}

        async def authorize(self, current, agent_id):
            if self.fail_a2 and agent_id == 'a2':
                raise PermissionError('denied')
            return a1 if agent_id == 'a1' else a2

        async def providers(self, current):
            return []

    class Runtime:
        queued = set()
        sent = []
        fail_restore = False
        queue = staticmethod(lambda cid: [{'id': 'q1', 'text': 'Stale queued', 'images': 0}] if cid == 'c-normal' else [])

        async def conversations(self, current, agent_id):
            if agent_id == 'a1':
                return [{'id': 'c-normal', 'title': 'Normal', 'pinned': 0, 'activity': 2},
                        {'id': 'c-mcp', 'title': 'MCP Log', 'pinned': 0, 'activity': 1}]
            return []

        async def restore(self, current, cid):
            if self.fail_restore and cid == 'c-normal':
                raise RuntimeError('restore failed')
            if cid == 'c-mcp':
                return {'id': 'c-mcp', 'agent_id': 'a1', 'mcp': 'key-1', 'messages': [
                    {'parts': [{'part_kind': 'user-prompt', 'content': 'Call tool'}]},
                    {'parts': [{'part_kind': 'text', 'content': 'Done'}]},
                ], 'runs': []}
            return {'id': 'c-normal', 'agent_id': 'a1', 'messages': [], 'runs': []}

        async def submit(self, current, agent_id, cid, text, images=()):
            self.sent.append((agent_id, cid, text))
            return {'conversation_id': cid or 'new', 'operation_id': 'op', 'status': 'completed'}

    runtime = Runtime()
    service = Service()
    async with user_simulation() as user:
        build_ui(service, Auth(), runtime)
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        await user.should_see('Stale queued')
        selector = next(iter(user.find(kind=ui.select, content='Conversation').elements))
        selector.set_value('c-mcp')
        await user.should_see('Done')
        await user.should_not_see('Stale queued')
        prompt = next(iter(user.find(kind=ui.textarea, content='Message').elements))
        assert not prompt.enabled
        action_btns = [el for el in user.client.elements.values()
                       if isinstance(el, ui.button) and el.props.get('aria-label') in ('Edit message', 'Retry reply')]
        assert len(action_btns) == 2 and all(not el.visible for el in action_btns)
        # Failed conversation switch while on read-only log must leave composer disabled.
        runtime.fail_restore = True
        selector.set_value('c-normal')
        await asyncio.sleep(0.05)
        assert not prompt.enabled
        runtime.fail_restore = False
        # Calling send() directly while readonly must be ignored; New conversation clears readonly.
        prompt.set_value('Blocked send')
        user.find('Send').trigger('click')
        await asyncio.sleep(0.05)
        assert not runtime.sent
        # New conversation clears readonly, then switching to c-normal and back to New conversation clears queue.
        user.find('New conversation').click()
        await asyncio.sleep(0.05)
        assert prompt.enabled
        selector.set_value('c-normal')
        await user.should_see('Stale queued')
        user.find('New conversation').click()
        await asyncio.sleep(0.05)
        assert prompt.enabled
        await user.should_not_see('Stale queued')
        # Also switching back to MCP then another agent resets readonly.
        selector.set_value('c-mcp')
        await user.should_see('Done')
        user.find('hierarchy').trigger('update:selected', 'agent:a2')
        await user.should_see('Beta')
        await asyncio.sleep(0.05)
        assert prompt.enabled
        # Failed agent switch while on MCP log must leave composer disabled.
        user.find('hierarchy').trigger('update:selected', 'agent:a1')
        await user.should_see('Alpha')
        selector.set_value('c-mcp')
        await user.should_see('Done')
        assert not prompt.enabled
        service.fail_a2 = True
        user.find('hierarchy').trigger('update:selected', 'agent:a2')
        await asyncio.sleep(0.05)
        assert not prompt.enabled


async def test_vm_mode_reload_skips_ssh_and_files_guards_disconnect_and_quotes(tmp_path):
    from types import SimpleNamespace
    from dirigentenstab.web_vm import Mods

    mods = Mods()
    mods.tap('Ctrl')
    mods.tap('Alt', now=0.0)
    mods.tap('Alt', now=0.1)
    assert mods.state == {'Ctrl': 'armed', 'Alt': 'locked'}
    assert set(mods.reset()) == {'Ctrl', 'Alt'}
    assert mods.state == {'Ctrl': 'off', 'Alt': 'off'}

    agent = {'id': 'a1', 'name': 'Main', 'domain_id': 'd1', 'account_id': 'acc1', 'is_main': True}
    vm = {'id': 'vm-1', 'name': 'box-1', 'displayname': 'Box One', 'owner_agent': 'a1'}
    ssh_calls = []

    class Auth:
        async def identity(self, token, renew=True):
            return {'userid': 'owner', 'username': 'owner', 'domainid': 'd1', 'type': 1, 'csrf': 'csrf'}

    class FakeSftp:
        async def realpath(self, path):
            return '/'

        async def readdir(self, path):
            attrs = SimpleNamespace(permissions=0o100644, size=12, mtime=0)
            return [SimpleNamespace(filename='bad"quote.txt', attrs=attrs),
                    SimpleNamespace(filename='🔥.png', attrs=attrs)]

    class FakeConn:
        def close(self):
            pass

        async def start_sftp_client(self):
            return FakeSftp()

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'd1', 'name': 'D1'}], 'agents': [agent], 'vms': [vm]}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return []

        async def open_vm_terminal_connection(self, current, vm_id):
            ssh_calls.append(vm_id)
            raise AssertionError('SSH must not be dialed when reloading into console/files mode')

        async def open_vm_connection(self, current, vm_id):
            return FakeConn(), vm

    class Runtime:
        queue = staticmethod(lambda cid: [])
        queued = set()
        async def conversations(self, current, agent_id):
            return []

    async with user_simulation() as user:
        build_ui(Service(), Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/?vm=vm-1&mode=files')
        await user.should_see('bad"quote.txt')
        await user.should_see('🔥.png')
        await user.should_see('12 B')
        await user.should_not_see('12 B ·')
        assert not ssh_calls
        assert not next(iter(user.find('files_up').elements)).enabled
        dls = [el for el in user.find(kind=ui.button).elements if el.props.get('icon') == 'download']
        assert sorted(el.props['aria-label'] for el in dls) == ['Download bad"quote.txt', 'Download 🔥.png']
        assert all('\ud83d' not in el.props['aria-label'] for el in dls)
        user.find('terminal_disconnect').click()
        await user.should_see('Disconnected')
        user.find('files_path').trigger('keydown.enter')
        await user.should_see('Files are not connected')
        err = next(iter(user.find('terminal_error').elements))
        assert err.props.get('role') == 'alert' and 'whitespace-normal' in err.classes


async def test_live_sidebar_sort_reorders_tree_on_activity_poll(monkeypatch):
    from types import SimpleNamespace

    a1 = {'id': 'a1', 'name': 'Alpha', 'domain_id': 'd1', 'account_id': 'acc1', 'is_main': True}
    a2 = {'id': 'a2', 'name': 'Bravo', 'domain_id': 'd2', 'account_id': 'acc2'}
    rows = [{'id': 'c1', 'agent_id': 'a1', 'title': 'T1', 'operation_id': 'r1', 'status': 'completed', 'updated': 10, 'seen': 10},
            {'id': 'c2', 'agent_id': 'a2', 'title': 'T2', 'operation_id': 'r2', 'status': 'completed', 'updated': 5, 'seen': 5}]

    class Service(AgentCapabilities):
        async def hierarchy(self, current):
            return {'domains': [{'id': 'd1', 'name': 'D1'}, {'id': 'd2', 'name': 'D2'}], 'agents': [a1, a2]}

        async def authorize(self, current, agent_id):
            return a1 if agent_id == 'a1' else a2

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda cid: [])
        queued = set()
        async def conversations(self, current, agent_id):
            return []

    monkeypatch.setattr(web_chat, 'conversation_activity', lambda *args: list(rows))
    async def current(token, renew=True):
        return {'userid': 'owner', 'username': 'owner', 'domainid': 'd1', 'type': 1, 'csrf': 'csrf'}

    async with user_simulation() as user:
        build_ui(Service(), SimpleNamespace(identity=current), Runtime())
        await user.open('/')
        await user.should_see('Virtual machines')
        await asyncio.sleep(0.05)  # wait for restore_sidebar timer to enable sort_button
        tree = next(iter(user.find('hierarchy').elements))
        user.find('sidebar_sort').click()
        recent_label = next(iter(user.find(kind=ui.label, content='Recent activity').elements))
        recent_item = next(a for a in recent_label.ancestors() if isinstance(a, ui.menu_item))
        from nicegui.testing.user_interaction import UserInteraction
        UserInteraction(user, {recent_item}, ui.menu_item).click()
        await asyncio.sleep(0.05)
        poll = next(el for el in user.client.elements.values()
                    if isinstance(el, ui.timer) and el.callback.__name__ == 'poll_activity')
        poll.deactivate()
        await poll.callback()
        assert [n['label'] for n in tree.props['nodes']] == ['Main Agent', 'Bravo']
        rows[1]['updated'] = 20
        await poll.callback()
        assert [n['label'] for n in tree.props['nodes']] == ['Bravo', 'Main Agent']
        assert tree.props['selected'] == 'agent:a1'


async def test_configure_agent_provider_switch_gpu_cancel_shell_and_cleared_numeric_inputs(monkeypatch):
    from types import SimpleNamespace

    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'd1', 'type': 1, 'csrf': 'csrf'}
    agent = {'id': 'a1', 'name': 'Main', 'domain_id': 'd1', 'account_id': 'acc1',
             'provider_id': 'p1', 'model': 'm1', 'thinking': 'default'}
    calls = {'thinking': [], 'context': [], 'shell': [], 'gpu_applied': []}
    actor_calls = 0

    class Auth:
        async def identity(self, token, renew=True):
            nonlocal actor_calls
            actor_calls += 1
            return {**identity, 'seq': actor_calls}

    class Service(AgentCapabilities):
        settings = SimpleNamespace(gpu_helper_socket='/tmp/gpu.sock')

        async def hierarchy(self, current):
            return {'domains': [{'id': 'd1', 'name': 'D1'}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return [{'id': 'p1', 'name': 'One', 'default_model': 'm1'},
                    {'id': 'p2', 'name': 'Two', 'default_model': 'm2'}]

        async def shell_image_view(self, target):
            return {'spec': {}, 'source': 'default', 'from': None, 'pending': []}

        owner_ssh_key = staticmethod(lambda current: '')
        shell_share_logins = staticmethod(lambda: True)
        shell_home_gib = staticmethod(lambda: 5)

        def save_shell_image(self, current, agent_id, spec):
            calls['shell'].append((current['seq'], agent_id, spec))

        async def gpu_agent_settings(self, current, agent_id):
            return {'policy': {'profiles': [], 'max_allocations': 1,
                               'release_on_stop': False, 'reconfigure_unused': False, 'subgroup_requests': True},
                    'profiles': {'p40': 'P40'}, 'parent': None, 'owned': [], 'free': {}}

        async def gpu_policy_plan(self, current, agent_id, new):
            return {'changes': [{'agent_id': 'root', 'name': 'Root', 'profiles': ['P40'], 'max': [1, 2], 'flags': []}],
                    'activated': [], 'target': new}

        async def gpu_apply_policy(self, current, plan):
            calls['gpu_applied'].append(plan)

        async def update_agent(self, current, agent_id, provider_id, model, instructions, **options):
            agent.update(provider_id=provider_id, model=model, instructions=instructions)

    class Runtime:
        queue = staticmethod(lambda cid: [])
        queued = set()

        async def conversations(self, current, agent_id):
            return []

        async def models(self, current, provider_id):
            return ['m1'] if provider_id == 'p1' else ['m2']

        async def thinking_capabilities(self, current, provider_id, model_id):
            calls['thinking'].append((provider_id, model_id))
            return {'options': {'default': 'Model default'}, 'source': 'Reported'}

        async def context_limits(self, current, provider_id, model_id, context_window=None, max_output_tokens=None):
            calls['context'].append((provider_id, model_id))
            return {'context_window': None, 'response_reserve': 8192, 'usable_tokens': None, 'source': 'None.'}

    async with user_simulation() as user:
        build_ui(Service(), Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        user.find('hierarchy').trigger('update:selected', 'agent:a1')
        await user.should_see('Configure')
        user.find('Configure').click()
        await user.should_see('Allowed vGPU profiles')
        cfg_dialog = next(el for el in user.client.elements.values() if isinstance(el, ui.dialog) and el.value)
        calls['thinking'].clear()
        calls['context'].clear()
        user.find('Model provider').trigger('update:modelValue', {'value': 1})
        await asyncio.sleep(0.05)
        assert calls['thinking'] == [('p2', 'm2')]
        assert calls['context'] == [('p2', 'm2')]
        next(iter(user.find('shell-apt').elements)).set_value('jq')
        next(iter(user.find(kind=ui.number, content='Max vGPUs (-1 = unlimited)').elements)).set_value(2)
        from nicegui.testing.user_interaction import UserInteraction
        user.find('Save').click()
        await user.should_see('Widen ancestor GPU policies?')
        UserInteraction(user, {max(user.find(kind=ui.button, content='Cancel').elements, key=lambda e: e.id)}, ui.button).click()
        await asyncio.sleep(0.05)
        assert calls['shell'] == [] and calls['gpu_applied'] == []
        user.find('Save').click()
        await user.should_see('Widen ancestor GPU policies?')
        user.find('Widen and save').click()
        for _ in range(100):
            if not cfg_dialog.value:
                break
            await asyncio.sleep(0.02)
        assert not cfg_dialog.value
        assert len(calls['shell']) == 1 and calls['shell'][0][2] == {'apt': ['jq']}
        assert calls['shell'][0][0] > 2  # uses a fresh actor() call, not the initial dialog-open identity
        assert len(calls['gpu_applied']) == 1
        UserInteraction(user, {cfg_dialog}, ui.dialog).trigger('hide')
        await asyncio.sleep(0.01)
        user.find('Configure').click()
        await user.should_see('Allowed vGPU profiles')
        next(iter(user.find(kind=ui.number, content='Max vGPUs (-1 = unlimited)').elements)).set_value(None)
        user.find('Save').click()
        await user.should_see('Max vGPUs must be a whole number')
        next(iter(user.find(kind=ui.select, content='GPU offering profile').elements)).set_value('p40')
        next(iter(user.find(kind=ui.number, content='Offering vCPUs').elements)).set_value(None)
        user.find(kind=ui.button, content='Prepare authorized GPU offering').click()
        await user.should_see('Offering vCPUs must be a whole number')


async def test_revoke_agent_requires_confirmation_and_clears_state(monkeypatch):
    from types import SimpleNamespace

    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'd1', 'type': 1, 'csrf': 'csrf'}
    agent = {'id': 'a1', 'name': 'Alpha', 'domain_id': 'd1', 'account_id': 'acc1', 'is_main': True}
    revoked = []

    class Auth:
        async def identity(self, token, renew=True):
            return identity

    class Service(AgentCapabilities):
        settings = SimpleNamespace(gpu_helper_socket=None)

        async def hierarchy(self, current):
            return {'domains': [{'id': 'd1', 'name': 'D1'}], 'agents': ([] if revoked else [agent])}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return []

        async def shell_image_view(self, target):
            return {'spec': {}, 'source': 'default', 'from': None, 'pending': []}

        owner_ssh_key = staticmethod(lambda current: '')
        shell_share_logins = staticmethod(lambda: True)
        shell_home_gib = staticmethod(lambda: 5)

        async def agent_shell_host(self, fresh=False):
            return 'vm1'

        async def revoke_agent(self, current, agent_id):
            revoked.append(agent_id)

    class Runtime:
        queue = staticmethod(lambda cid: [{'id': 'q1', 'text': 'Queued msg', 'images': 0}] if cid == 'c-mcp' else [])
        queued = set()

        async def conversations(self, current, agent_id):
            return [{'id': 'c-mcp', 'title': 'MCP · k', 'pinned': 0, 'activity': 1}]

        async def restore(self, current, conversation_id):
            return {'id': conversation_id, 'agent_id': 'a1', 'mcp': True, 'messages': [], 'runs': []}

    async with user_simulation() as user:
        build_ui(Service(), Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        user.find('hierarchy').trigger('update:selected', 'agent:a1')
        await user.should_see('Queued msg')
        assert next(iter(user.find('agent_view').elements)).visible
        user.find('Configure').click()
        await user.should_see('Revoke access')
        from nicegui.testing.user_interaction import UserInteraction
        user.find(kind=ui.button, content='Revoke access').click()
        await user.should_see('Revoke access for Alpha? This disables the agent.')
        UserInteraction(user, {max(user.find(kind=ui.button, content='Cancel').elements, key=lambda e: e.id)}, ui.button).click()
        await asyncio.sleep(0.05)
        assert revoked == []
        user.find(kind=ui.button, content='Revoke access').click()
        await user.should_see('Revoke access for Alpha? This disables the agent.')
        UserInteraction(user, {max(user.find(kind=ui.button, content='Revoke access').elements, key=lambda e: e.id)}, ui.button).click()
        await user.should_see('Agent access revoked')
        assert revoked == ['a1']
        await user.should_not_see('agent_view')
        assert next(iter(user.find(kind=ui.textarea, content='Message').elements)).enabled
        await user.should_not_see('Queued msg')
        assert next(iter(user.find('Conversation').elements)).options == {}


async def test_resources_skips_hidden_metrics_renders_cached_first_and_clears_mcp_feedback(monkeypatch):
    from types import SimpleNamespace
    from dirigentenstab import mcp

    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'd1', 'type': 1, 'csrf': 'csrf'}
    agent = {'id': 'a1', 'name': 'Alpha', 'domain_id': 'd1', 'account_id': 'acc1', 'is_main': True}
    metric_calls = []
    hidden = True

    class Service(AgentCapabilities):
        settings = SimpleNamespace(gpu_helper_socket=None)
        platform_status = staticmethod(lambda: {
            'updated': 10**12, 'stale': False, 'hosts': [], 'system_vms': [], 'issues': [], 'actions': [],
            'capacity': {'cpu_allocated_pct': 31.0, 'memory_allocated_pct': 43.0, 'local_storage_used_pct': 15.0}})

        async def hierarchy(self, current):
            return {'domains': [{'id': 'd1', 'name': 'D1', 'vmtotal': 2, 'vmlimit': 10}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return []

        async def shell_image_view(self, target):
            return {'spec': {}, 'source': 'default', 'from': None, 'pending': []}

        owner_ssh_key = staticmethod(lambda current: '')
        shell_share_logins = staticmethod(lambda: True)
        shell_home_gib = staticmethod(lambda: 5)

        async def human_call(self, current, command, params=None):
            metric_calls.append(command)
            return {'host': [{'name': 'kvm1', 'cpuused': '12%', 'memoryused': 1024, 'memorytotal': 2048}]}

        def save_agent_shell_storage(self, *args):
            raise AssertionError('Should not save non-finite home_gib')

        async def save_owner_ssh_key(self, *args):
            pass

        def save_escalation_request_limit(self, *args):
            pass

        def save_run_slots(self, *args):
            pass

        def save_dashboard_url(self, *args):
            pass

        def save_agent_shell_host(self, *args):
            pass

        async def create_subgroup(self, parent_id, name, *args):
            assert name == ''
            raise ValueError('Subgroup name required')

    class Runtime:
        queue = staticmethod(lambda cid: [])
        queued = set()

        async def conversations(self, current, agent_id):
            return []

    class Integration:
        def __init__(self, svc):
            pass

        async def configuration(self, current, agent_id):
            return {'can_manage_servers': True, 'servers': [
                {'id': 's1', 'name': 'One', 'url': 'https://one.example/mcp', 'enabled': True, 'agent_enabled': True, 'tools': []},
                {'id': 's2', 'name': 'Two', 'url': 'https://two.example/mcp', 'enabled': True, 'agent_enabled': True, 'tools': []}]}

        async def discover(self, current, agent_id, server_id):
            return [{'name': 't1', 'description': 'desc'}]

        async def save_server(self, current, name, url, token, server_id=None, enabled=True):
            return server_id or 's1'

    monkeypatch.setattr(mcp, 'MCP', Integration)

    class Auth:
        async def identity(self, token, renew=True):
            return identity

    async with user_simulation() as user:
        user.javascript_rules[re.compile(r'document\.hidden')] = lambda _: hidden
        build_ui(Service(), Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        initial_dialogs = {el.id for el in user.client.elements.values() if isinstance(el, ui.dialog)}
        user.find('hierarchy').trigger('update:selected', 'agent:a1')
        await user.should_see('Configure')
        panel = next(iter(user.find('resources_panel').elements))
        panel.set_value(True)
        await asyncio.sleep(0.05)
        await user.should_see('VMs 2 of 10')
        assert metric_calls == []  # skipped while document.hidden is True
        hidden = False
        res_tick = next(el for el in user.client.elements.values()
                        if isinstance(el, ui.timer) and el.callback.__name__ == 'tick')
        res_tick.deactivate()
        with user.client:
            await res_tick.callback()
        assert metric_calls == ['listHostsMetrics']
        # Subgroup cleared name & Platform NaN home_gib fail cleanly.
        from nicegui.testing.user_interaction import UserInteraction
        user.find('Create subgroup').click()
        await user.should_see('Create subgroup under Alpha')
        next(iter(user.find(kind=ui.input, content='Name').elements)).set_value(None)
        UserInteraction(user, {max(user.find(kind=ui.button, content='Create subgroup').elements, key=lambda e: e.id)}, ui.button).click()
        await user.should_see('Subgroup name required')
        UserInteraction(user, {max(user.find(kind=ui.button, content='Cancel').elements, key=lambda e: e.id)}, ui.button).click()
        user.find('Platform settings').click()
        await user.should_see('shell-home-gib')
        next(iter(user.find('shell-home-gib').elements)).set_value(None)
        UserInteraction(user, {max(user.find(kind=ui.button, content='Save').elements, key=lambda e: e.id)}, ui.button).click()
        await user.should_see('Agent shell home size must be a whole number of GiB')
        UserInteraction(user, {max(user.find(kind=ui.button, content='Cancel').elements, key=lambda e: e.id)}, ui.button).click()
        # MCP feedback clears on server switch.
        user.find('Configure').click()
        await user.should_see('MCP tools')
        user.find('MCP tools').click()
        await user.should_see('Save server settings')
        user.find('Save server settings').click()
        await user.should_see('Server saved. Select tools to enable access for this agent.')
        user.find('MCP server').trigger('update:modelValue', {'value': 2})
        await user.should_not_see('Server saved. Select tools to enable access for this agent.')
        # Dynamic dialogs delete themselves when Quasar emits 'hide'.
        dynamic_dialogs = [el for el in list(user.client.elements.values())
                           if isinstance(el, ui.dialog) and el.id not in initial_dialogs]
        assert dynamic_dialogs
        for d in dynamic_dialogs:
            UserInteraction(user, {d}, ui.dialog).trigger('hide')
            await asyncio.sleep(0.01)
            assert d.is_deleted


async def test_closing_dialog_mid_async_load_and_image_lightbox_survives_transcript_clear():
    from types import SimpleNamespace
    from nicegui.testing.user_interaction import UserInteraction

    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'd1', 'type': 1, 'csrf': 'csrf'}
    agent = {'id': 'a1', 'name': 'Alpha', 'domain_id': 'd1', 'account_id': 'acc1', 'is_main': True, 'provider_id': 'p1', 'model': 'm1'}
    activity_entered, activity_release = asyncio.Event(), asyncio.Event()
    models_entered, models_release = asyncio.Event(), asyncio.Event()
    fail_activity = False

    class Auth:
        async def identity(self, token, renew=True):
            return identity

    class Service(AgentCapabilities):
        settings = SimpleNamespace(gpu_helper_socket='')

        async def hierarchy(self, current):
            return {'domains': [{'id': 'd1', 'name': 'D1'}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return [{'id': 'p1', 'name': 'P1', 'default_model': 'm1'}]

        async def owner_ssh_key_access(self, ag):
            return {'allowed': True, 'selected': False}

        async def escalation_access(self, ag):
            return {'allowed': True, 'selected': False}

        async def provider_configuration(self, current, aid):
            return {'allowed': None, 'selected': []}

        async def secret_configuration(self, current, ag):
            return {'names': [], 'selected': []}

        async def shell_image_view(self, ag):
            return {'source': 'default', 'from': None, 'spec': {}, 'pending': []}

        async def list_escalation_requests(self, current):
            return []

        async def activity(self, current, agent_id, level, limit):
            if fail_activity:
                raise RuntimeError('activity boom')
            activity_entered.set()
            await activity_release.wait()
            return ([{'time': 1, 'source': 'CS', 'level': 'INFO', 'text': 'event'}], False)

    class Runtime:
        queue = staticmethod(lambda cid: [])
        queued = set()

        async def conversations(self, current, agent_id):
            return [{'id': 'c1', 'title': 'With Image', 'pinned': 0, 'activity': 1}]

        async def restore(self, current, cid):
            return {'id': cid, 'agent_id': 'a1', 'messages': [
                {'parts': [{'part_kind': 'user-prompt', 'content': [{'kind': 'binary', 'media_type': 'image/png', 'data': 'AAAA'}]}]},
            ], 'runs': []}

        async def models(self, current, pid):
            models_entered.set()
            await models_release.wait()
            return ['m1', 'm2']

        async def thinking_capabilities(self, current, pid, mid):
            return {'options': {'default': 'Model default'}, 'source': 'default'}

        async def context_limits(self, current, pid, mid, override):
            return {'usable_tokens': 1000, 'context_window': 1200, 'response_reserve': 200, 'source': 'default'}

    async with user_simulation() as user:
        build_ui(Service(), Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        initial_dialogs = {el.id for el in user.client.elements.values() if isinstance(el, ui.dialog)}
        # 1. Close Activity dialog while initial load is in flight, then release loader.
        act_btn = next(el for el in user.client.elements.values()
                       if isinstance(el, ui.button) and el.props.get('aria-label') == 'Activity')
        UserInteraction(user, {act_btn}, ui.button).click()
        await asyncio.wait_for(activity_entered.wait(), 2)
        act_dlg = next(el for el in user.client.elements.values() if isinstance(el, ui.dialog) and el.id not in initial_dialogs)
        UserInteraction(user, {act_dlg}, ui.dialog).trigger('hide')
        await asyncio.sleep(0.01)
        assert act_dlg.is_deleted
        activity_release.set()
        await asyncio.sleep(0.02)
        assert not [el for el in user.client.elements.values() if isinstance(el, ui.dialog) and el.id not in initial_dialogs]

        # 2. Failed initial activity load still opens and attaches hide handler so closing cleans up.
        fail_activity = True
        UserInteraction(user, {act_btn}, ui.button).click()
        await user.should_see('activity boom')
        err_dlg = next(el for el in user.client.elements.values() if isinstance(el, ui.dialog) and el.id not in initial_dialogs)
        UserInteraction(user, {err_dlg}, ui.dialog).trigger('hide')
        await asyncio.sleep(0.01)
        assert err_dlg.is_deleted

        # 3. Close Configure dialog while async model loader is in flight.
        user.find('Configure').click()
        await asyncio.wait_for(models_entered.wait(), 2)
        cfg_dlg = next(el for el in user.client.elements.values() if isinstance(el, ui.dialog) and el.id not in initial_dialogs)
        UserInteraction(user, {cfg_dlg}, ui.dialog).trigger('hide')
        await asyncio.sleep(0.01)
        assert cfg_dlg.is_deleted
        models_release.set()
        await asyncio.sleep(0.02)
        assert not [el for el in user.client.elements.values() if isinstance(el, ui.dialog) and el.id not in initial_dialogs]

        # 4. Image lightbox dialog is parented to client, surviving transcript.clear().
        selector = next(iter(user.find(kind=ui.select, content='Conversation').elements))
        selector.set_value('c1')
        await asyncio.sleep(0.05)
        thumb = next(el for el in user.client.elements.values() if el.tag == 'img' and 'chat-image' in el.classes)
        UserInteraction(user, {thumb}, ui.element).click()
        await asyncio.sleep(0.02)
        lightbox = next(el for el in user.client.elements.values() if isinstance(el, ui.dialog) and el.id not in initial_dialogs)
        transcript = next(el for el in user.client.elements.values() if 'messages' in el.classes)
        transcript.clear()
        assert not lightbox.is_deleted
        # Double-hide is safe and does not raise ValueError.
        UserInteraction(user, {lightbox}, ui.dialog).trigger('hide')
        UserInteraction(user, {lightbox}, ui.dialog).trigger('hide')
        await asyncio.sleep(0.01)
        assert lightbox.is_deleted


async def test_mcp_save_assignment_snapshots_agent_enabled_across_server_switch(monkeypatch):
    from types import SimpleNamespace
    from dirigentenstab import mcp

    identity = {'userid': 'owner', 'username': 'owner', 'domainid': 'd1', 'type': 2, 'csrf': 'csrf'}
    agent = {'id': 'a1', 'name': 'Alpha', 'domain_id': 'd1', 'account_id': 'acc1', 'is_main': True}
    assign_entered, assign_release = asyncio.Event(), asyncio.Event()
    enabled_calls = []

    class Auth:
        async def identity(self, token, renew=True):
            return identity

    class Integration:
        def __init__(self, service):
            pass

        async def configuration(self, current, aid):
            return {'can_manage_servers': False, 'servers': [
                {'id': 's1', 'name': 'One', 'url': 'https://one.example/mcp', 'enabled': True,
                 'server_allowed': True, 'agent_enabled': True, 'tools': ['t1'], 'allowed_tools': None},
                {'id': 's2', 'name': 'Two', 'url': 'https://two.example/mcp', 'enabled': True,
                 'server_allowed': True, 'agent_enabled': False, 'tools': ['t2'], 'allowed_tools': None},
            ]}

        async def discover(self, current, aid, sid):
            return [{'name': 't1' if sid == 's1' else 't2', 'description': 'desc'}]

        async def assign(self, current, aid, sid, tools):
            assign_entered.set()
            await assign_release.wait()

        async def set_enabled(self, current, aid, sid, flag):
            enabled_calls.append((sid, flag))

    class Service(AgentCapabilities):
        settings = SimpleNamespace(gpu_helper_socket='')

        async def hierarchy(self, current):
            return {'domains': [{'id': 'd1', 'name': 'D1'}], 'agents': [agent]}

        async def authorize(self, current, agent_id):
            return agent

        async def providers(self, current):
            return []

    class Runtime:
        queue = staticmethod(lambda cid: [])
        queued = set()

        async def conversations(self, current, agent_id):
            return []

    monkeypatch.setattr(mcp, 'MCP', Integration)
    async with user_simulation() as user:
        build_ui(Service(), Auth(), Runtime())
        user.http_client.cookies.set('ds_session', 'session')
        await user.open('/')
        user.find('hierarchy').trigger('update:selected', 'agent:a1')
        await user.should_see('Configure')
        user.find('Configure').click()
        await user.should_see('MCP tools')
        user.find('MCP tools').click()
        await user.should_see('1 tools available.')
        user.find('Save assigned tools').click()
        await asyncio.wait_for(assign_entered.wait(), 2)
        user.find('MCP server').trigger('update:modelValue', {'value': 's2'})
        await asyncio.sleep(0.05)
        assign_release.set()
        await asyncio.sleep(0.05)
        assert enabled_calls == [('s1', True)]


def test_composer_and_server_share_one_message_limit():
    import inspect
    from dirigentenstab import runtime, web_chat
    assert runtime.MAX_MESSAGE == web_chat.MAX_MESSAGE == 32768
    source = inspect.getsource(web_chat)
    assert 'maxlength={MAX_MESSAGE}' in source and '16000' not in source


def test_a_reconnected_page_gets_the_current_state_in_place_of_the_updates_it_missed():
    from collections import deque
    from types import SimpleNamespace
    from weakref import WeakValueDictionary

    from nicegui.outbox import Outbox, deleted

    from dirigentenstab import web

    assert Outbox.try_rewind is web.resend_missed

    class Element:
        pass

    transcript, dialog, status = Element(), Element(), Element()
    client = SimpleNamespace(id='page', elements={1: transcript, 2: dialog, 3: status})
    outbox = object.__new__(Outbox)
    outbox._client, outbox._enqueue_event, outbox._loaded_components = (lambda: client), None, {'dialog'}
    client.check_existence = lambda: None
    outbox.updates = WeakValueDictionary({1: transcript, 3: status})  # changed while the page was away
    outbox.messages = deque([('page', 'notify', {'message': 'later'})])
    missed = [('update', {1: {'children': [10]}, 4: {'tag': 'div'}}), ('load_js_components', {'components': []}),
              ('update', {2: {'tag': 'nicegui-dialog'}, 5: None}), ('run_javascript', {'code': 'scroll()'})]
    outbox.message_history = deque((7 + n, 0, ('page', kind, data | {'_id': 7 + n})) for n, (kind, data) in enumerate(missed))
    outbox.next_message_id = 11
    outbox.try_rewind(7)
    assert outbox.next_message_id == 7
    # The elements as they are now, once; the lost dialog component is named again before the dialog is used.
    assert dict(outbox.updates) == {1: transcript, 2: dialog, 3: status, 4: deleted, 5: deleted}
    assert outbox._loaded_components == set()
    # Everything else keeps its order; the text typed meanwhile is put back last.
    assert [data.get('code', data.get('message')) for _, _, data in outbox.messages] == [
        'scroll()', 'later', 'window.dsDraft?.keep()']


@pytest.mark.parametrize('entry', ['dirigentenstab.web', 'scripts.browser_fixture'])
def test_the_application_runs_without_orjson(entry):
    import subprocess
    import sys
    from pathlib import Path

    code = (f'import importlib, os; os.environ["DIRIGENTENSTAB_BROWSER_FIXTURE"] = "1"; importlib.import_module("{entry}")\n'
            'from nicegui import core, json\n'
            'try:\n    import orjson\nexcept ImportError:\n    pass\nelse:\n    raise SystemExit("orjson was imported")\n'
            'assert json.loads.__module__ == json.NiceGUIJSONResponse.__module__ == "nicegui.json.builtin_wrapper"\n'
            'assert json.dumps.__module__ == "dirigentenstab.web" and core.sio.packet_class.json is json\n')
    result = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).parents[1], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_half_a_surrogate_pair_can_be_sent_to_a_page():
    from nicegui import core

    from dirigentenstab.web_chat import pause_reason

    packet = core.sio.packet_class(data=['update', {1: {'text': 'cut \ud83d off, whole 🔥'}}]).encode()
    assert packet.encode().decode() == '2["update",{"1":{"text":"cut ? off, whole 🔥"}}]'
    assert pause_reason('{"reason": "wait for `\\ud83d`"}') == 'wait for `?`'

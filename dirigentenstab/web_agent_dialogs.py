import json
import math
import re
import time
from contextlib import contextmanager

import httpx
from nicegui import ui

from . import agent_setup, shell_image
from .diagnostics import diagnose
from .gpu import FLAG_LABELS, FLAGS, PASSTHROUGH, describe_plan
from .limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT
from .web_admin_dialogs import confirm_delete, lock_fields, settings_card, tabbed
from .web_resources import ago
from .web_sidebar import agent_label
from .web_mcp_export import keys_panel


def settings_tab(message):
    """The Configure tab that fixes a failed run, from the failure shown in the chat."""
    if 'API credentials' in message:
        return 'Access'
    return 'Advanced' if 'automatic compaction' in message else 'Model'


def _error_tab(message, instructions):
    """The tab holding the field a refused save complains about."""
    if 'ompaction' in message or 'Context window' in message:
        return 'Advanced'
    if 'MCP' in message:
        return 'Tools'
    if any(word in message for word in ('Provider selections', 'Enabled providers', 'ecret', 'scalation', 'SSH')):
        return 'Access'
    return 'Prompt' if len(instructions) > 32000 else 'Model'


@contextmanager
def _on_tab(tabs, name):
    try:
        yield
    except (ValueError, PermissionError):
        tabs.set_value(name)
        raise


async def _access_fields(service, current, agent, options):
    """Allowances; returns the function that collects the ones this dialog may change."""
    key_access = await service.owner_ssh_key_access(agent)
    owner_key_enabled = ui.checkbox('Access owner SSH public key', value=key_access['selected'] and key_access['allowed'])
    if not key_access['allowed']:
        owner_key_enabled.disable()
        ui.label('Disabled by an ancestor. The saved selection is retained.').classes('text-sm text-stone-600')
    escalation_access = await service.escalation_access(agent)
    escalation_enabled = ui.checkbox('Request permission escalation', value=escalation_access['selected'] and escalation_access['allowed'])
    if not escalation_access['allowed']:
        escalation_enabled.disable()
        ui.label('Escalation requests disabled by an ancestor. The saved selection is retained.').classes('text-sm text-stone-600')
    provider_access = await service.provider_configuration(current, agent['id'])
    enabled_providers = ui.select(options, label='Enabled providers', multiple=True,
        value=provider_access['selected']).classes('w-full')
    if provider_access['allowed'] is not None:
        ui.label('Ancestor access limits currently available providers. Saved selections are retained.').classes('text-sm text-stone-600')
    secret_access = await service.secret_configuration(current, agent)
    enabled_secrets = ui.select(secret_access['names'], label='Granted secrets', multiple=True,
        value=secret_access['selected']).classes('w-full').mark('enabled-secrets')
    ui.label('Agents see granted secret names only. Ancestor access limits what can be granted.').classes('text-sm text-stone-600')

    def collect():
        chosen = {'enabled_providers': enabled_providers.value, 'enabled_secrets': enabled_secrets.value}
        if escalation_access['allowed']:
            chosen['escalation_requests_enabled'] = escalation_enabled.value
        if key_access['allowed']:
            chosen['owner_ssh_key_enabled'] = owner_key_enabled.value
        return chosen

    return collect


async def _shell_image_fields(service, agent):
    """Shell image editor; returns the function that validates it and, given an identity, saves it."""
    view = await service.shell_image_view(agent)
    texts = shell_image.to_text(view['spec'])
    with ui.expansion('Shell image', icon='terminal').classes('w-full').mark('shell-image'):
        ui.label({'own': 'Set on this agent.', 'default': 'Default image (nothing added).'}.get(
            view['source'], f"Inherited from {(view['from'] or {}).get('name')}.")).classes('text-sm').mark('shell-image-source')
        shell_harnesses = ui.select(list(shell_image.HARNESSES), label='Extra harnesses', multiple=True,
                                    value=view['spec'].get('harnesses', [])).classes('w-full')
        shell_fields = {field: ui.textarea(label, value=texts[field]).classes('w-full').props('autogrow').mark('shell-' + field) for field, label in (
            ('apt', 'apt packages (Ubuntu, one per line)'), ('apt_repos', 'apt repositories: name uri suite comp1,comp2 key_url'),
            ('npm', 'npm global packages'), ('pip', 'pip packages (installed with pipx)'), ('urls', 'downloads: name https-url sha256 (to /opt/extra)'))}
        ui.label('Owner edits apply without approval. Clear every field to inherit again. The image rebuilds on the next terminal open.').classes('text-sm text-stone-600')
        for pending in view['pending']:
            ui.label('Awaiting approval: ' + pending['description']).classes('text-sm break-words')

    def shell_save(actor_identity=None):
        spec = shell_image.from_text(shell_harnesses.value, {f: e.value for f, e in shell_fields.items()})
        if actor_identity and spec != view['spec']:
            service.save_shell_image(actor_identity, agent['id'], spec)

    return shell_save


def _whole_number(value, minimum, label):
    if type(value) not in {int, float} or not math.isfinite(value) or value < minimum or int(value) != value:
        raise ValueError(f'{label} must be a whole number ({minimum} or greater)')
    return int(value)


def _gpu_fields(ctx, agent, dialog):
    """GPU section, filled after the dialog opens; returns its state: still loading, and the save function."""
    actor, protect, service = ctx.actor, ctx.protect, ctx.service

    def safe_delete(element):
        if not element.is_deleted:
            element.delete()

    state = {'loading': True, 'save': None}
    gpu_box = ui.column().classes('w-full')
    with gpu_box:
        ui.label('Loading GPU settings…').classes('text-sm text-stone-600')

    async def load_gpu():
        try:
            gpu = await service.gpu_agent_settings(await actor(), agent['id'])
        except Exception as exc:
            gpu = None
            if dialog.is_deleted:
                return
            gpu_box.clear()
            with gpu_box:
                ui.label(str(diagnose(exc, agent_id=agent['id'], tool='gpu_agent_settings'))).classes('text-sm')
        state['loading'] = False
        if not gpu or dialog.is_deleted:
            return
        gpu_box.clear()
        with gpu_box:
            policy = gpu['policy']
            gpu_profiles = ui.select(gpu['profiles'], multiple=True, with_input=True, value=policy['profiles'],
                                     label='Allowed vGPU profiles').props('use-chips').classes('w-full')
            gpu_max = ui.number('Max vGPUs (-1 = unlimited)', value=policy['max_allocations'], min=-1, precision=0).classes('w-full')
            labels = {**FLAG_LABELS, 'subgroup_requests': 'Subagents may request GPU capacity' if agent['id'] in {APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT}
                      else 'This agent and its subagents may request GPU capacity'}
            gpu_flags = {flag: ui.checkbox(labels[flag], value=policy[flag]) for flag in FLAGS}
            if gpu['parent']:
                ui.label(f"Allowed by {gpu['parent']['name']}: {', '.join(gpu['parent']['profiles']) or 'no profiles'}"
                         f" · max {gpu['parent']['max_allocations']}").classes('text-sm text-stone-600 break-words')
            ui.label('GPUs owned by this agent').classes('font-semibold')
            owned_list = ui.column().classes('w-full min-w-0 gap-0')
            free_device = ui.select(gpu['free'], label='Free GPU').classes('w-full')
            ui.label('An owned GPU is usable by this agent and its parents, not by its subagents.').classes('text-sm text-stone-600')

            def render_owned():
                owned_list.clear()
                with owned_list:
                    for pool in gpu['owned']:
                        with ui.row().classes('w-full items-center gap-2 no-wrap'):
                            ui.label(f"{gpu['profiles'].get(pool['profile'], pool['profile'])} · {pool['uuid']}").classes('text-sm break-all grow')
                            btn = ui.button('Release').props('flat dense no-caps')
                            btn.on_click(lambda _, uuid=pool['uuid'], btn=btn: protect(lambda: release(uuid, btn)))
                    if not gpu['owned']:
                        ui.label('None').classes('text-sm')

            async def release(uuid, btn):
                btn.disable()
                try:
                    await service.gpu_admin(await actor(), 'release', uuid=uuid)
                    if dialog.is_deleted or btn.is_deleted:
                        return
                    gpu.update(await service.gpu_agent_settings(await actor(), agent['id']))
                    if dialog.is_deleted or btn.is_deleted:
                        return
                    free_device.set_options(gpu['free'], value=None)
                    render_owned()
                    ui.notify('GPU released; it is now free and unassigned.', type='positive')
                finally:
                    if not btn.is_deleted:
                        btn.enable()
            render_owned()

            async def claim():
                if not free_device.value:
                    raise ValueError('Select a free GPU')
                claim_button.disable()
                try:
                    await service.gpu_admin(await actor(), 'claim', domain_id=agent['domain_id'], uuid=free_device.value)
                    if dialog.is_deleted:
                        return
                    gpu.update(await service.gpu_agent_settings(await actor(), agent['id']))
                    if dialog.is_deleted:
                        return
                    free_device.set_options(gpu['free'], value=None)
                    render_owned()
                    ui.notify('GPU assigned to this agent.', type='positive')
                finally:
                    if not dialog.is_deleted:
                        claim_button.enable()
            claim_button = ui.button('Assign free GPU to this agent', on_click=lambda: protect(claim)).props('outline')
            with ui.expansion('Prepare authorized GPU offering', icon='memory').classes('w-full'):
                offering_profile = ui.select({k: v for k, v in gpu['profiles'].items() if k != PASSTHROUGH}, label='GPU offering profile').classes('w-full')
                offering_cpus = ui.number('Offering vCPUs', value=1, min=1, precision=0)
                offering_memory = ui.number('Offering RAM MiB', value=1024, min=512, precision=0)
                offering_disk = ui.number('Offering root disk GiB', value=20, min=8, precision=0)

                async def offering():
                    if not offering_profile.value:
                        raise ValueError('Select a profile first')
                    cpus = _whole_number(offering_cpus.value, 1, 'Offering vCPUs')
                    memory = _whole_number(offering_memory.value, 512, 'Offering RAM MiB')
                    root_disk = _whole_number(offering_disk.value, 8, 'Offering root disk GiB')
                    offering_button.disable()
                    try:
                        result = await service.gpu_admin(await actor(), 'offering', domain_id=agent['domain_id'],
                                                         profile=offering_profile.value, cpus=cpus,
                                                         memory=memory, root_disk=root_disk)
                        if not dialog.is_deleted:
                            ui.notify('Authorized native GPU offering: ' + result['offering_id'], type='positive')
                    finally:
                        if not dialog.is_deleted:
                            offering_button.enable()
                offering_button = ui.button('Prepare authorized GPU offering', on_click=lambda: protect(offering)).props('outline')

            async def save_gpu():
                new = {'profiles': gpu_profiles.value or [], 'max_allocations': _whole_number(gpu_max.value, -1, 'Max vGPUs'),
                       **{flag: gpu_flags[flag].value for flag in FLAGS}}
                if new == policy:
                    return True
                plan = await service.gpu_policy_plan(await actor(), agent['id'], new)
                if dialog.is_deleted:
                    return False
                if plan['changes']:
                    with ui.dialog() as confirm_dialog, ui.card().classes('w-full max-w-xl min-w-0'):
                        ui.label('Widen ancestor GPU policies?').classes('text-lg font-semibold')
                        for text in describe_plan(plan):
                            ui.label(text).classes('text-sm break-words')
                        with ui.row():
                            ui.button('Widen and save', on_click=lambda: confirm_dialog.submit(True))
                            ui.button('Cancel', on_click=lambda: confirm_dialog.submit(False)).props('flat')
                    confirmed = await confirm_dialog
                    safe_delete(confirm_dialog)
                    if not confirmed or dialog.is_deleted:
                        return False
                await service.gpu_apply_policy(await actor(), plan)
                return True
        state['save'] = save_gpu

    ui.timer(0.01, lambda: protect(load_gpu), once=True)
    return state


def _credential_actions(ctx, agent, dialog):
    actor, protect, service, state = ctx.actor, ctx.protect, ctx.service, ctx.state

    def safe_delete(element):
        if not element.is_deleted:
            element.delete()

    async def rotate():
        await service.rotate_credentials(await actor(), agent['id'])
        ui.notify('Agent credentials replaced and previous keys revoked.', type='positive')

    async def revoke():
        with ui.dialog() as confirm_dialog, ui.card():
            ui.label(f'Revoke access for {agent["name"]}? This disables the agent.')
            with ui.row():
                ui.button('Revoke access', on_click=lambda: confirm_dialog.submit(True), color='negative')
                ui.button('Cancel', on_click=lambda: confirm_dialog.submit(False)).props('flat')
        confirmed = await confirm_dialog
        safe_delete(confirm_dialog)
        if not confirmed:
            return
        await service.revoke_agent(await actor(), agent['id'])
        if not dialog.is_deleted:
            dialog.close()
        if state.get('terminal_agent'):
            ctx.leave_agent_terminal()
        state.update(agent=None, conversation=None, readonly=False, busy=False, active_operation=None, imported=False)
        ctx.details_menu.close()
        ctx.agent_heading.set_text('Select an agent')
        ctx.agent_heading.disable()
        ctx.status_label.set_text('Agent access revoked')
        ctx.sync_run_details()
        ctx.queue_column.clear()
        ctx.queue_column.shown = None
        ctx.queue_column.set_visibility(False)
        ctx.view_toggle.set_visibility(False)
        ctx.history_select.set_options({}, value=None)
        ctx.sync_composer()
        ctx.sync_url()
        ctx.transcript.clear()
        ctx.details.clear()
        await ctx.refresh()

    ui.label('CloudStack credential access').classes('font-semibold')
    ui.label('Rotation replaces the API key pair. Revocation disables this agent.').classes(
        'text-sm text-stone-600')
    with ui.row().classes('w-full gap-2'):
        ui.button('Rotate credentials', icon='key', on_click=lambda: protect(rotate)).props('outline')
        ui.button('Revoke access', icon='block', on_click=lambda: protect(revoke), color='negative').props('flat')


def setup_agent_dialogs(ctx):
    actor, agents, protect, runtime, service, state = ctx.actor, ctx.agents, ctx.protect, ctx.runtime, ctx.service, ctx.state

    def safe_delete(element):
        if not element.is_deleted:
            element.delete()

    async def open_skill(skill_id=None):
        ctx.tree.props['selected'] = None
        ctx.tree.update()
        current = await actor()
        skill = await service.get_skill(current, skill_id) if skill_id else {
            'creator_agent_id': state['agent'], 'name': '', 'description': '', 'text': '',
            'shared_agent_ids': [], 'can_edit': True, 'shareable_agents': [], 'global_shared': False,
        }
        if not skill['creator_agent_id']:
            raise ValueError('Select an agent before creating a skill')
        if ctx.client.is_deleted:
            return
        editable = skill['can_edit'] and not skill.get('builtin')
        with ui.dialog() as skill_dialog, ui.card().classes('w-full max-w-2xl min-w-0 gap-3'):
            ui.label('Skill' if skill_id else 'New skill').classes('text-xl font-semibold')
            creator = agents.get(skill['creator_agent_id'])
            ui.label('Creator: ' + (agent_label(creator) if creator else skill['creator_agent_id'])).classes('text-sm text-stone-600')
            name = ui.input('Skill name', value=skill['name']).props('maxlength=100').classes('w-full')
            description = ui.textarea('Short description', value=skill['description']).props(
                'rows=2 maxlength=500').classes('w-full')
            text = ui.textarea('Full text', value=skill['text']).props('rows=8 maxlength=60000').classes('w-full')
            for field in (name, description, text):
                field.set_enabled(editable)
            sharing = ui.select({agent['id']: agent['name'] for agent in skill['shareable_agents']},
                                multiple=True, value=skill['shared_agent_ids'],
                                label='Share with children').classes('w-full')
            sharing.set_visibility(bool(skill_id and editable and skill['shareable_agents']))
            if skill.get('builtin'):
                ui.label('Built-in skill (updated with the hub). Create a new skill to customize it.').classes(
                    'text-sm text-stone-600')
            elif skill['global_shared']:
                ui.label('This revision is shared globally. Editing requires approval again.').classes(
                    'text-sm text-stone-600')
            usage_panel = None
            if skill_id:
                usage_key = json.dumps('dirigentenstab.skill_usage_open')
                with ui.expansion('Usage', value=False).props('dense dense-toggle').classes('w-full').mark('skill_usage') as usage_panel:
                    usage_body = ui.column().classes('w-full gap-1')
                usage_state = {'loaded': False, 'loading': False}

                async def load_usage():
                    if usage_state['loaded'] or usage_state['loading'] or skill_dialog.is_deleted:
                        return
                    usage_state['loading'] = True
                    usage_body.clear()
                    with usage_body:
                        ui.label('Loading…').classes('text-xs text-stone-500')
                    try:
                        stats = await service.skill_usage(await actor(renew=False), skill_id)
                        if skill_dialog.is_deleted or usage_body.is_deleted:
                            return
                        usage_state['loaded'] = True
                        usage_body.clear()
                        with usage_body:
                            if not stats['total']:
                                ui.label('Not used yet.').classes('text-xs text-stone-600')
                            else:
                                noun = 'call' if stats['total'] == 1 else 'calls'
                                suffix = f" (last {stats['scanned_limit']} runs)" if stats.get('truncated') else ''
                                ui.label(f"Total: {stats['total']} {noun}{suffix}").classes('text-xs font-medium')
                                now = time.time()
                                for item in stats['by_agent']:
                                    when = ago(now - item['last_used'], minute='m', gap='')
                                    ui.label(f"{item['agent_name']}: {item['count']} · {when}").classes(
                                        'text-xs text-stone-600 break-words')
                    except Exception as exc:
                        if skill_dialog.is_deleted or usage_body.is_deleted:
                            return
                        usage_body.clear()
                        with usage_body:
                            ui.label(str(diagnose(exc))).classes('text-xs text-amber-900')
                    finally:
                        usage_state['loading'] = False

                async def usage_changed(e):
                    ui.run_javascript(
                        f'try {{ localStorage.setItem({usage_key}, {json.dumps("open" if e.value else "closed")}) }} catch (_) {{}}'
                    )
                    if e.value:
                        await load_usage()

                async def restore_usage():
                    if skill_dialog.is_deleted:
                        return
                    opened = False
                    try:
                        opened = await ui.run_javascript(
                            f'try {{ return localStorage.getItem({usage_key}) === "open" }} catch (_) {{ return false }}'
                        ) is True
                    except TimeoutError:
                        opened = False
                    if skill_dialog.is_deleted:
                        return
                    if opened:
                        usage_panel.set_value(True)
                    if not skill_dialog.is_deleted:
                        usage_panel.on_value_change(lambda e: protect(lambda: usage_changed(e)))
                    if opened or usage_panel.value:
                        await load_usage()

            async def save():
                save_button.disable()
                try:
                    saved = skill
                    if not skill_id or (name.value, description.value, text.value) != (
                            skill['name'], skill['description'], skill['text']):
                        saved = await service.save_skill(await actor(), skill['creator_agent_id'], name.value or '',
                                                         description.value or '', text.value or '', skill_id=skill_id)
                    if skill_id:
                        await service.share_skill(await actor(), saved['id'], sharing.value or [])
                    await ctx.refresh()
                    if not skill_dialog.is_deleted:
                        skill_dialog.close()
                    ui.notify('Skill saved', type='positive')
                finally:
                    if not skill_dialog.is_deleted:
                        save_button.enable()

            async def review_global():
                with ui.dialog() as approval_dialog, ui.card().classes('w-full max-w-2xl min-w-0 gap-3'):
                    ui.label('Approve global sharing').classes('text-xl font-semibold')
                    ui.label('Revision ' + str(skill['revision'])).classes('text-sm')
                    ui.label(skill['name']).classes('font-semibold break-all')
                    ui.label(skill['description']).classes('whitespace-pre-wrap break-words')
                    ui.label(skill['text']).classes('w-full whitespace-pre-wrap break-words')
                    ui.label('All agents can read this revision. Edits require a new approval.').classes('text-sm')

                    async def approve():
                        await service.approve_skill_global(await actor(), skill_id, skill['revision'])
                        await ctx.refresh()
                        if not approval_dialog.is_deleted:
                            approval_dialog.close()
                        if not skill_dialog.is_deleted:
                            skill_dialog.close()
                        ui.notify('Skill shared globally', type='positive')

                    with ui.row():
                        ui.button('Approve', on_click=lambda: protect(approve))
                        ui.button('Cancel', on_click=approval_dialog.close).props('flat')
                approval_dialog.on('hide', lambda: safe_delete(approval_dialog))
                approval_dialog.open()

            async def delete():
                with ui.dialog() as confirm_dialog, ui.card():
                    ui.label(f'Delete skill {skill["name"]}?')
                    with ui.row():
                        ui.button('Delete', on_click=lambda: confirm_dialog.submit(True)).props('color=negative')
                        ui.button('Cancel', on_click=lambda: confirm_dialog.submit(False)).props('flat')
                confirmed = await confirm_dialog
                safe_delete(confirm_dialog)
                if confirmed:
                    await service.delete_skill(await actor(), skill_id)
                    await ctx.refresh()
                    if not skill_dialog.is_deleted:
                        skill_dialog.close()
                    ui.notify('Skill deleted', type='positive')

            with ui.row().classes('w-full items-center gap-2'):
                if editable:
                    save_button = ui.button('Save skill', on_click=lambda: protect(save))
                if skill_id and editable and current.get('type') == 1 and not skill['global_shared']:
                    global_button = ui.button('Approve global sharing', on_click=lambda: protect(review_global)).props('outline')

                    def changed():
                        global_button.set_enabled((name.value, description.value, text.value) == (
                            skill['name'], skill['description'], skill['text']))

                    for field in (name, description, text):
                        field.on_value_change(changed)
                if skill_id and current.get('type') == 1 and not skill.get('builtin'):
                    ui.button('Delete', on_click=lambda: protect(delete)).props('outline color=negative')
                ui.button('Close', on_click=skill_dialog.close).props('flat')
        ctx.close_drawer()
        ctx.sync_url(skill_id)
        skill_dialog.on('hide', lambda: (ctx.sync_url(), safe_delete(skill_dialog)))
        skill_dialog.open()
        if usage_panel is not None:
            ui.timer(0.01, restore_usage, once=True)
    ctx.open_skill = open_skill

    async def mcp_dialog(agent_id):
        from .mcp import MCP

        integration = MCP(service)
        configuration = await integration.configuration(await actor(), agent_id)
        if ctx.client.is_deleted:
            return
        servers = {server['id']: server for server in configuration['servers']}
        manage = configuration['can_manage_servers']
        with ui.dialog() as dialog, ui.card().classes('w-full max-w-xl gap-3'):
            ui.label('MCP tools').classes('text-xl font-semibold')
            ui.label('Global Admin starts with all tools enabled. Every ancestor limits descendant access. '
                     'External results are untrusted.').classes('text-sm')
            options = ({'': 'New server'} if manage else {}) | {key: row['name'] for key, row in servers.items()}
            selected = ui.select(options, label='MCP server', value=next(iter(servers), '' if manage else None)).classes('w-full')
            if manage:
                name = ui.input('Server name').props('maxlength=100').classes('w-full')
                url = ui.input('HTTPS Streamable HTTP endpoint').classes('w-full')
                token = ui.input('API key / bearer token (blank keeps existing)', password=True, password_toggle_button=True).classes('w-full')
                ui.label('Tavily: use https://mcp.tavily.com/mcp and paste your Tavily API key.').classes('text-sm')
                clear_token = ui.checkbox('Clear saved bearer token')
                enabled = ui.checkbox('Server enabled', value=True)
            else:
                ui.label('Server endpoints are managed by administrators of the main agent domain.').classes('text-sm')
            agent_enabled = ui.checkbox('Enable server for this agent', value=True)
            ui.label('Available tools').classes('font-semibold')
            tool_list = ui.column().classes('w-full shrink-0 max-h-64 overflow-y-auto gap-2')
            inherited = ui.label('').classes('text-sm whitespace-pre-wrap')
            discovery_status = ui.label('').props('role=status').classes('text-sm')
            feedback = ui.label('').props('role=status').classes('text-sm')
            choices = {key: set(row['tools']) for key, row in servers.items()}
            catalogues, checkboxes = {}, {}
            displayed, ready, generation = None, None, 0
            form_server = None  # whose settings the form holds; None while they load

            def remember():
                if displayed and (catalogues.get(displayed) or '*' not in choices.get(displayed, set())):
                    choices[displayed] = {name for name, checkbox in checkboxes.items() if checkbox.value}

            def render(server_id):
                nonlocal displayed
                displayed = server_id
                checkboxes.clear()
                tool_list.clear()
                catalogue = catalogues.get(server_id, {})
                checked = choices.get(server_id, set())
                with tool_list:
                    for tool_name in sorted(catalogue.keys() | (checked - {'*'})):
                        with ui.column().classes('w-full shrink-0 gap-0 min-w-0'):
                            checkboxes[tool_name] = ui.checkbox(tool_name, value='*' in checked or tool_name in checked)
                            ui.label(catalogue.get(tool_name, '(unavailable)')).classes(
                                'text-sm whitespace-pre-wrap break-words')

            def server_fields():
                return (agent_enabled, *((name, url, token, clear_token, enabled, save_server_button) if manage else ()))

            def load():
                nonlocal form_server
                form_server = selected.value
                lock_fields(server_fields(), False)
                row = servers.get(selected.value, {})
                if manage:
                    name.set_value(row.get('name', ''))
                    url.set_value(row.get('url', ''))
                    token.set_value('')
                    clear_token.set_value(False)
                    enabled.set_value(bool(row.get('enabled', True)))
                agent_enabled.set_value(row.get('agent_enabled', True))
                agent_enabled.set_enabled(bool(row) and row.get('server_allowed', True))
                allowed = row.get('allowed_tools')
                inherited.set_text('Ancestor allows: ' + (', '.join(allowed) or 'no tools')
                                   if allowed is not None else 'Select only the external tools this agent needs.')
                feedback.set_text('')

            async def discover():
                nonlocal generation, ready
                remember()
                generation += 1
                request_generation, server_id = generation, selected.value
                ready = None
                assignment_button.disable()
                render(server_id)
                if not server_id:
                    refresh_tools.disable()
                    discovery_status.set_text('Save server settings to discover tools.')
                    return
                refresh_tools.disable()
                discovery_status.set_text('Loading available tools…')
                try:
                    tools = await integration.discover(await actor(), agent_id, server_id)
                except Exception as exc:
                    if not dialog.is_deleted and generation == request_generation and selected.value == server_id:
                        error = diagnose(exc, agent_id=agent_id, tool='discover_mcp_tools')
                        discovery_status.set_text(str(error) + ' Refresh tools to retry. Your selections are preserved.')
                else:
                    if not dialog.is_deleted and generation == request_generation and selected.value == server_id:
                        remember()
                        catalogues[server_id] = {tool['name']: tool['description'] for tool in tools}
                        render(server_id)
                        ready = server_id
                        assignment_button.enable()
                        discovery_status.set_text(f'{len(tools)} tools available. Select tools to allow for this agent.')
                finally:
                    if not dialog.is_deleted and generation == request_generation and selected.value == server_id:
                        refresh_tools.enable()

            async def selection_changed():
                nonlocal form_server
                if selected.value != form_server:  # else save_server() has just filled the form
                    form_server = None
                    lock_fields(server_fields(), True)
                    await actor()
                    if dialog.is_deleted or selected.value == form_server:
                        return
                    remember()
                    load()
                await discover()

            async def save_server():
                nonlocal generation, ready
                previous = selected.value
                if previous != form_server:
                    raise ValueError('The chosen server is not loaded. Wait a moment or choose it again.')
                values = ((name.value or '').strip(), (url.value or '').strip(),
                          '' if clear_token.value else token.value or None, bool(enabled.value))
                shown = [(field, field.value) for field in (name, url, token, clear_token, enabled, agent_enabled)]
                remember()
                generation += 1
                save_generation = generation
                ready = None
                assignment_button.disable()
                save_server_button.disable()
                try:
                    server_id = await integration.save_server(
                        await actor(), *values[:3], server_id=previous or None, enabled=values[3])
                    if dialog.is_deleted:
                        return
                    updated = await integration.configuration(await actor(), agent_id)
                    if dialog.is_deleted:
                        return
                except Exception:
                    if generation == save_generation and selected.value == previous and not dialog.is_deleted:
                        refresh_tools.set_enabled(bool(previous))
                        discovery_status.set_text('Server settings were not confirmed. Refresh tools to retry. '
                                                  'Your selections are preserved.')
                    raise
                finally:
                    if not dialog.is_deleted:
                        save_server_button.enable()
                remember()
                servers.clear()
                servers.update({server['id']: server for server in updated['servers']})
                for key, row in servers.items():
                    choices.setdefault(key, set(row['tools']))
                if generation != save_generation or selected.value != previous:
                    return
                selected.set_options({'': 'New server', **{key: row['name'] for key, row in servers.items()}}, value=server_id)
                typed = [(field, field.value) for field, value in shown if field.value != value]  # since the click: not saved
                load()
                for field, value in typed:
                    field.set_value(value)
                feedback.set_text('Server saved. Select tools to enable access for this agent.')
                if server_id == previous:
                    await discover()

            async def save_assignment():
                server_id = selected.value
                if not server_id or ready != server_id:
                    raise ValueError('Refresh available tools before saving assignments')
                remember()
                names = sorted(choices[server_id])
                server_enabled = bool(agent_enabled.value)
                assignment_button.disable()
                try:
                    await integration.assign(await actor(), agent_id, server_id, names)
                    await integration.set_enabled(await actor(), agent_id, server_id, server_enabled)
                    servers[server_id]['agent_enabled'] = server_enabled
                    servers[server_id]['tools'] = names
                    if selected.value == server_id and not dialog.is_deleted:
                        feedback.set_text('Assigned tools saved for this agent.')
                finally:
                    if not dialog.is_deleted and ready == selected.value:
                        assignment_button.enable()

            async def delete_server():
                server_id = selected.value
                if not server_id:
                    raise ValueError('Select an MCP server first')
                references = await integration.server_references(await actor(), server_id)
                if not await confirm_delete('MCP server', servers[server_id]['name'], references,
                                            'Disable the server or clear its tools for these agents first.'):
                    return
                await integration.delete_server(await actor(), server_id)
                if dialog.is_deleted:
                    return
                servers.pop(server_id, None)
                choices.pop(server_id, None)
                selected.set_options({'': 'New server', **{key: row['name'] for key, row in servers.items()}},
                                     value='' if selected.value == server_id else selected.value)
                ui.notify('MCP server deleted.', type='positive')

            selected.on_value_change(lambda: protect(selection_changed))
            if manage:
                save_server_button = ui.button('Save server settings', on_click=lambda: protect(save_server)).props('outline')
                ui.button('Delete server', icon='delete', on_click=lambda: protect(delete_server), color='negative').props(
                    'flat').bind_visibility_from(selected, 'value', backward=bool).mark('delete-mcp-server')
            refresh_tools = ui.button('Refresh tools', icon='refresh', on_click=lambda: protect(discover)).props('outline')
            assignment_button = ui.button('Save assigned tools', on_click=lambda: protect(save_assignment))
            assignment_button.disable()
            ui.button('Close MCP tools', on_click=dialog.close).props('flat')
            load()
        dialog.on('hide', lambda: safe_delete(dialog))
        dialog.open()
        await discover()

    async def configure_agent(tab='Model'):
        ctx.details_menu.close()
        current = await actor()
        agent = await service.authorize(current, state['agent'])
        provider_rows = await service.providers(current)
        if ctx.client.is_deleted:
            return
        options = {p['id']: p['name'] for p in provider_rows}
        default_models = {p['id']: p.get('default_model') for p in provider_rows}
        root_owner = current.get('type') == 1 and not current.get('_agent_id')
        show_gpu = bool(current.get('type') == 1 and service.settings.gpu_helper_socket)
        with ui.dialog() as dialog, settings_card():
            ui.label('Configure ' + agent['name']).classes('text-xl font-semibold shrink-0')
            names = ['Model', 'Prompt', 'Tools', 'Access', *(['GPU'] if show_gpu else []), 'Advanced']
            tabs, panels = tabbed(names, tab)
            with panels['Access']:
                access = await _access_fields(service, current, agent, options)
                ui.separator()
                _credential_actions(ctx, agent, dialog)
            with panels['Tools']:
                ui.button('MCP tools', icon='extension',
                          on_click=lambda: protect(lambda: mcp_dialog(agent['id']))).props('outline')
                keys_panel(ctx, agent['id'])
            gpu = None
            if show_gpu:
                with panels['GPU']:
                    gpu = _gpu_fields(ctx, agent, dialog)
            with panels['Model']:
                provider = ui.select(options, label='Model provider', value=agent.get('provider_id')).classes('w-full')
                original_model = agent.get('model', '')
                model = ui.select([original_model] if original_model else [], label='Model ID', value=original_model or None,
                                  with_input=True, new_value_mode='add-unique').classes('w-full')
                model_status = ui.label('').classes('text-sm').props('role=status')
                thinking_choice = agent.get('thinking', 'default')
                thinking_generation = 0
                thinking_options = {'default': 'Model default'}
                if thinking_choice != 'default':
                    thinking_options[thinking_choice] = f'Saved level: {thinking_choice} (checking support)'
                thinking = ui.select(thinking_options, value=thinking_choice, label='Thinking level').classes('w-full')
                thinking.disable()
                thinking_source = ui.label('Checking model support…').classes('text-sm').props('role=status')
                ui.label('Active conversations pause while settings change, then resume with the new settings.').classes('text-sm text-stone-600')

                def thinking_changed(event):
                    nonlocal thinking_choice
                    thinking_choice = event.value or 'default'

                async def load_thinking():
                    nonlocal thinking_generation, thinking_choice
                    thinking_generation += 1
                    generation = thinking_generation
                    selected_provider, selected_model = provider.value, (model.value or '').strip()
                    thinking.disable()
                    thinking.props('loading')
                    save_button.disable()
                    thinking_source.set_text('Checking model support…')
                    try:
                        current = await actor()
                        capabilities = (await runtime.thinking_capabilities(current, selected_provider, selected_model)
                                        if selected_provider else {'options': {'default': 'Model default'},
                                                                  'source': 'Select a provider and model to discover thinking support.'})
                        if (dialog.is_deleted or generation != thinking_generation or provider.value != selected_provider
                                or (model.value or '').strip() != selected_model):
                            return
                        options = capabilities['options']
                        chosen = thinking_choice if thinking_choice in options else 'default'
                        source = capabilities['source']
                        if chosen != thinking_choice:
                            source += ' The previous thinking level is unavailable for this model; using Model default.'
                        thinking_choice = chosen
                        thinking.set_options(options, value=chosen)
                        thinking_source.set_text(source)
                    except Exception as exc:
                        if not dialog.is_deleted and generation == thinking_generation and provider.value == selected_provider and (model.value or '').strip() == selected_model:
                            thinking_choice = 'default'
                            thinking.set_options({'default': 'Model default'}, value='default')
                            error = diagnose(exc, agent_id=agent['id'], tool='thinking_capabilities')
                            thinking_source.set_text(str(error) + ' Thinking support could not be verified; only Model default is available.')
                    finally:
                        if not dialog.is_deleted and generation == thinking_generation and provider.value == selected_provider and (model.value or '').strip() == selected_model:
                            thinking.props(remove='loading')
                            thinking.enable()
                            save_button.enable()

                suppress_model_change = False
                thinking.on_value_change(thinking_changed)
                model.on_value_change(lambda: None if suppress_model_change else protect(load_thinking))
                response_limit = ui.number('Response limit (tokens, optional)', value=agent.get('max_output_tokens'),
                                           min=1, precision=0).props('clearable').classes('w-full')
                ui.label('Longest single answer, including reasoning. Empty uses the model’s own limit.').classes('text-sm text-stone-600')
            context_generation = 0
            context_info = {'usable_tokens': None}
            with panels['Advanced']:
                with ui.expansion('Context compaction', value=agent.get('auto_compact_percent') is not None).classes('w-full'):
                    automatic = ui.checkbox('Automatically compact context', value=agent.get('auto_compact_percent') is not None)
                    auto_percent = ui.number('Compact at % of usable context', value=agent.get('auto_compact_percent') or 75,
                                             min=1, max=99, precision=0).classes('w-full')
                    auto_percent.bind_enabled_from(automatic, 'value')
                    compaction_provider = ui.select({'': 'Same as conversation', **options},
                        value=agent.get('compaction_provider_id') or '', label='Compaction provider').classes('w-full')
                    saved_compaction_model = agent.get('compaction_model', '')
                    compaction_model = ui.select([saved_compaction_model] if saved_compaction_model else [],
                        value=saved_compaction_model or None, label='Compaction model', with_input=True,
                        new_value_mode='add-unique').classes('w-full')
                    compaction_model.bind_visibility_from(compaction_provider, 'value', backward=bool)
                    compaction_model.bind_enabled_from(compaction_provider, 'value', backward=bool)
                    compaction_model_status = ui.label('').classes('text-sm').props('role=status')
                    window_override = ui.number('Context window override (tokens, optional)', value=agent.get('context_window'),
                                                min=2, precision=0).props('clearable').classes('w-full')
                    ui.label('The conversation model API supplies its context limit unless overridden. '
                             'Usage is estimated; the usable window excludes the response reserve.').classes('text-sm')
                    context_source = ui.label('').classes('text-sm').props('role=status')
                shell_save = await _shell_image_fields(service, agent) if root_owner else None

            async def load_context():
                nonlocal context_generation, context_info
                context_generation += 1
                generation = context_generation
                context_info = {'usable_tokens': None}
                selected_provider, selected_model = provider.value, (model.value or '').strip()
                override = int(window_override.value) if window_override.value is not None else None
                context_source.set_text('Checking conversation context limit…')
                try:
                    current = await actor()
                    output = int(response_limit.value) if response_limit.value else None
                    limits = (await runtime.context_limits(current, selected_provider, selected_model, override, output)
                              if selected_provider else {'usable_tokens': None,
                                                        'source': 'Select a conversation provider and model.'})
                    if (dialog.is_deleted or generation != context_generation or provider.value != selected_provider
                            or (model.value or '').strip() != selected_model):
                        return
                    context_info = limits
                    if limits.get('usable_tokens'):
                        context_source.set_text(f"Usable context: {limits['context_window']:,} − "
                            f"{limits['response_reserve']:,} response tokens = {limits['usable_tokens']:,} tokens. "
                            + limits['source'])
                    else:
                        context_source.set_text(limits['source'] + ' Enter a context window override before enabling automatic compaction.')
                except Exception as exc:
                    if not dialog.is_deleted and generation == context_generation:
                        context_info = {'usable_tokens': None}
                        error = diagnose(exc, agent_id=agent['id'], tool='context_limits')
                        context_source.set_text(str(error) + ' Context limit unavailable; enter a manual override for automatic compaction.')

            async def load_compaction_models():
                selected_provider = compaction_provider.value
                if not selected_provider:
                    compaction_model_status.set_text('Uses the conversation provider and model.')
                    return
                compaction_model.props('loading')
                try:
                    choices = await runtime.models(await actor(), selected_provider)
                    if not dialog.is_deleted and compaction_provider.value == selected_provider:
                        selected_model = compaction_model.value
                        compaction_model.set_options(list(dict.fromkeys(([selected_model] if selected_model else []) + choices)),
                                                     value=selected_model)
                        compaction_model_status.set_text('Choose a model or enter a custom model ID.')
                except Exception as exc:
                    if not dialog.is_deleted and compaction_provider.value == selected_provider:
                        error = diagnose(exc, agent_id=agent['id'], tool='discover_compaction_models')
                        compaction_model_status.set_text(str(error) + ' Enter a compaction model ID manually.')
                finally:
                    if not dialog.is_deleted and compaction_provider.value == selected_provider:
                        compaction_model.props(remove='loading')

            model.on_value_change(lambda: None if suppress_model_change else protect(load_context))
            window_override.on_value_change(lambda: protect(load_context))
            response_limit.on_value_change(lambda: protect(load_context))
            compaction_provider.on_value_change(lambda: protect(load_compaction_models))
            ui.timer(0.01, lambda: protect(load_compaction_models), once=True)

            previous_provider = [provider.value]
            model_provider = None  # whose model the form holds; None while the models load

            async def load_models():
                nonlocal suppress_model_change, model_provider
                selected_provider = provider.value
                model_provider = None
                lock_fields((model, save_button), True)
                model.props('loading')
                model_status.set_text('Loading models…')
                choices, failure = [], None
                try:
                    choices = await runtime.models(await actor(), selected_provider) if selected_provider else []
                except Exception as exc:
                    failure = exc
                if dialog.is_deleted or provider.value != selected_provider:
                    return
                # A model equal to the previous provider's default is not a custom choice: follow the provider.
                selected_model = model.value
                if not selected_model or selected_model == default_models.get(previous_provider[0]):
                    selected_model = default_models.get(selected_provider) or None
                previous_provider[0] = selected_provider
                suppress_model_change = True
                try:
                    model.set_options(list(dict.fromkeys(([selected_model] if selected_model else []) + choices)),
                                      value=selected_model)
                finally:
                    suppress_model_change = False
                if failure:
                    error = diagnose(failure, agent_id=agent['id'], tool='discover_models')
                    unsupported = isinstance(failure, httpx.HTTPStatusError) and failure.response.status_code in {404, 405, 501}
                    model_status.set_text(('This provider does not support model discovery.' if unsupported else str(error))
                                          + ' Enter a custom Model ID and press Enter.')
                else:
                    model_status.set_text(f'{len(choices)} models available. Custom IDs can be entered.' if choices
                                          else 'No models discovered. Enter a custom Model ID and press Enter.')
                model_provider = selected_provider
                model.props(remove='loading')
                lock_fields((model, save_button), False)

            async def provider_changed():
                selected_provider = provider.value
                await load_models()
                if dialog.is_deleted or provider.value != selected_provider:
                    return
                await load_thinking()
                if dialog.is_deleted or provider.value != selected_provider:
                    return
                await load_context()

            provider.on_value_change(lambda: protect(provider_changed))
            ui.timer(0.01, lambda: protect(provider_changed), once=True)
            with panels['Prompt']:
                instructions = ui.textarea('System prompt', value=agent.get('instructions', '')).props(
                    'maxlength=32000 rows=8').classes('w-full')
                ui.label('Custom instructions for this agent, applied on its next model call.').classes('text-sm text-stone-600')

            async def save():
                if model_provider != provider.value:
                    raise ValueError('The models of the chosen provider are still loading. Wait a moment.')
                save_button.disable()
                try:
                    options = access()
                    if automatic.value and (type(auto_percent.value) not in {int, float} or not math.isfinite(auto_percent.value)
                                            or not 1 <= auto_percent.value <= 99 or int(auto_percent.value) != auto_percent.value):
                        tabs.set_value('Advanced')
                        raise ValueError('Automatic compaction must be a whole percentage from 1 to 99, or disabled')
                    if window_override.value is not None and (type(window_override.value) not in {int, float}
                            or not math.isfinite(window_override.value)
                            or not 2 <= window_override.value <= 2147483647 or int(window_override.value) != window_override.value):
                        tabs.set_value('Advanced')
                        raise ValueError('Context window must be a whole token count from 2 to 2147483647')
                    if automatic.value and not context_info.get('usable_tokens'):
                        tabs.set_value('Advanced')
                        raise ValueError('Set a known context window before enabling automatic compaction')
                    if response_limit.value is not None and (type(response_limit.value) not in {int, float}
                            or not math.isfinite(response_limit.value)
                            or not 1 <= response_limit.value <= 2147483647 or int(response_limit.value) != response_limit.value):
                        tabs.set_value('Model')
                        raise ValueError('Response limit must be a whole token count from 1 to 2147483647')
                    options.update(max_output_tokens=int(response_limit.value) if response_limit.value is not None else None)
                    options.update(compaction_provider_id=compaction_provider.value or None,
                                   compaction_model=(compaction_model.value or '').strip() if compaction_provider.value else '',
                                   auto_compact_percent=int(auto_percent.value) if automatic.value else None,
                                   context_window=int(window_override.value) if window_override.value is not None else None)
                    chosen = (provider.value, (model.value or '').strip(), instructions.value or '')
                    level = thinking.value
                    if gpu and gpu['loading']:
                        tabs.set_value('GPU')
                        raise ValueError('GPU settings are still loading')
                    if shell_save:
                        with _on_tab(tabs, 'Advanced'):
                            shell_save()
                    if gpu and gpu['save']:
                        with _on_tab(tabs, 'GPU'):
                            if not await gpu['save']():
                                return
                    if dialog.is_deleted:
                        return
                    save_actor = await actor()
                    if dialog.is_deleted:
                        return
                    if shell_save:
                        with _on_tab(tabs, 'Advanced'):
                            shell_save(save_actor)
                    try:
                        await service.update_agent(save_actor, agent['id'], *chosen, thinking=level, **options)
                    except (ValueError, PermissionError) as exc:
                        tabs.set_value(_error_tab(str(exc), chosen[2]))
                        raise
                    await ctx.refresh()
                    selected_conversation = state['conversation']
                    selected_draft = ctx.prompt.value or ''
                    await ctx.show_agent(agent['id'])
                    if selected_conversation and state['conversation'] == selected_conversation:
                        await ctx.redraw(await actor(), selected_conversation)
                        if state['conversation'] == selected_conversation:
                            ctx.prompt.set_value(selected_draft)
                    if not dialog.is_deleted:
                        dialog.close()
                finally:
                    if not dialog.is_deleted and thinking.enabled:
                        save_button.enable()

            with ui.row().classes('w-full justify-end shrink-0'):
                ui.button('Cancel', on_click=dialog.close).props('flat')
                save_button = ui.button('Save', on_click=lambda: protect(save))
                save_button.disable()
        dialog.on('hide', lambda: safe_delete(dialog))
        dialog.open()
    ctx.configure_agent = configure_agent

    async def activity_dialog():
        ctx.details_menu.close()
        agent_id = state['agent']
        view = {'limit': 50, 'level': '', 'generation': 0}
        with ui.dialog() as dialog, ui.card().classes('w-full max-w-2xl min-w-0 gap-3'):
            ui.label('Activity').classes('text-xl font-semibold')
            ui.select({'': 'All', 'INFO': 'INFO', 'WARN': 'WARN', 'ERROR': 'ERROR'}, value='', label='CloudStack level',
                      on_change=lambda event: protect(lambda: load(level=event.value))).classes('w-full')
            rows = ui.column().classes('w-full min-w-0 gap-1 max-h-[60vh] overflow-auto')
            more = ui.button('Load more', on_click=lambda: protect(lambda: load(grow=True))).props('flat')
            ui.button('Close', on_click=dialog.close).props('flat').classes('self-end')

            async def load(level=None, grow=False):
                view['level'] = view['level'] if level is None else level
                view['limit'] = view['limit'] + 50 if grow else 50
                view['generation'] += 1
                generation = view['generation']
                more.disable()
                try:
                    found, has_more = await service.activity(await actor(), agent_id, view['level'], view['limit'])
                    if generation != view['generation'] or dialog.is_deleted:
                        return
                    rows.clear()
                    with rows:
                        if not found:
                            ui.label('No activity.').classes('text-sm')
                        for row in found:
                            stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(row['time']))
                            ui.label(f"{stamp} · {row['source']} {row['level']} · {row['text']}").classes(
                                'text-sm break-words min-w-0 w-full')
                    more.set_visibility(has_more)
                finally:
                    if generation == view['generation'] and not dialog.is_deleted:
                        more.enable()
        dialog.on('hide', lambda: safe_delete(dialog))
        dialog.open()
        await load()
    ctx.activity_dialog = activity_dialog

    async def export_dialog():
        ctx.details_menu.close()
        setup, notes = await agent_setup.export_setup(service, await actor(), state['agent'])
        data = agent_setup.dump(setup)
        if ctx.client.is_deleted:
            return
        tools, model = setup['tools'], setup['model']
        with ui.dialog() as dialog, ui.card().classes('w-full max-w-xl min-w-0 gap-3 flex-nowrap').mark('export-setup'):
            ui.label('Export ' + setup['name']).classes('text-xl font-semibold break-words')
            ui.label('This is everything the file contains. Prompt and skills can hold private text: read them before you '
                     'share the file.').classes('text-sm text-amber-900')
            for note in notes:
                ui.label(note).classes('text-sm break-words')
            for title, value in (
                    ('Model', f"{model.get('name', 'not configured')} · thinking level {model['thinking']}"),
                    ('Usual VM size', agent_setup.size_text(setup['vm_size']) if 'vm_size' in setup else 'none'),
                    *((label, 'on' if tools[key] else 'off') for key, label in agent_setup.SWITCHES.items()),
                    *(('MCP server ' + server['name'], 'all tools' if server['tools'] == 'all' else ', '.join(server['tools']))
                      for server in tools['mcp_servers']),
                    ('Built-in skills (names only)', ', '.join(setup['builtin_skills']) or 'none')):
                ui.label(f'{title}: {value}').classes('text-sm w-full').style('overflow-wrap:anywhere')
            for title, texts in (('Prompt', [setup['prompt'] or 'Empty']),
                                 *(('Skill: ' + skill['name'], [skill['description'], skill['text']]) for skill in setup['skills'])):
                with ui.expansion(title).classes('w-full min-w-0').style('overflow-wrap:anywhere'):
                    for text in texts:
                        ui.label(text).classes('text-sm w-full whitespace-pre-wrap').style('overflow-wrap:anywhere')
            slug = re.sub(r'[^a-z0-9]+', '-', setup['name'].lower()).strip('-') or 'agent'
            with ui.row().classes('w-full justify-end'):
                ui.button('Close', on_click=dialog.close).props('flat')
                ui.button('Download', icon='download', on_click=lambda: ui.download(data, f'{slug}-setup.json'))
        dialog.on('hide', lambda: safe_delete(dialog))
        dialog.open()
    ctx.export_dialog = export_dialog

    def imported_fields(found):
        """What a setup file adds to the form for a new subgroup; returns the function that collects it."""
        finger = 'min-height:44px'
        ui.label('From the file').classes('font-semibold')
        for note in found['notes']:
            ui.label(note).classes('text-sm text-amber-900 w-full').style('overflow-wrap:anywhere').mark('import-note')
        thinking = ui.select(found['thinking_options'], value=found['thinking'], label='Thinking level').classes(
            'w-full') if found['thinking'] else None
        switches = {key: ui.checkbox(label, value=found['switches'][key]['value']).style(finger) for key, label in agent_setup.SWITCHES.items()}
        for key, box in switches.items():
            box.set_enabled(found['switches'][key]['allowed'])
        servers = []
        for server in found['servers']:
            servers.append(ui.checkbox('MCP server ' + server['name'], value=server['enabled']).style(finger))
            ui.label('Tools: ' + ('all the parent has' if server['tools'] is None else ', '.join(server['tools']) or 'none')).classes(
                'text-sm w-full').style('overflow-wrap:anywhere')
        sentence, mention = '', None
        if found['vm_size']:
            sentence = f"Usual VM size: {agent_setup.size_text(found['vm_size'])}."
            ui.label(sentence + (f" Matching compute offering here: {found['offering']}." if found['offering'] else '')).classes(
                'text-sm w-full').style('overflow-wrap:anywhere')
            if sentence not in found['prompt']:
                mention = ui.checkbox('Add this size to the system prompt', value=bool(found['offering'])).style(finger)
        skills = []
        for skill in found['skills']:
            with ui.expansion('Skill: ' + skill['name']).classes('w-full min-w-0').style('overflow-wrap:anywhere').mark('import-skill'):
                skills.append((
                    ui.checkbox('Create this skill', value=True).style(finger),
                    ui.input('Skill name', value=skill['name']).props('maxlength=100').classes('w-full'),
                    ui.textarea('Short description', value=skill['description']).props('rows=2 maxlength=500').classes('w-full'),
                    ui.textarea('Full text', value=skill['text']).props('rows=8 maxlength=60000').classes('w-full')))

        def collect():
            return {'sentence': sentence if mention and mention.value else '',
                    'thinking': thinking.value if thinking else None,
                    'switches': {key: bool(box.value) for key, box in switches.items() if found['switches'][key]['allowed']},
                    'servers': [{**server, 'enabled': bool(box.value)} for server, box in zip(found['servers'], servers, strict=True)],
                    'skills': [{'name': name.value or '', 'description': description.value or '', 'text': text.value or ''}
                               for wanted, name, description, text in skills if wanted.value]}
        return collect

    async def subgroup_dialog():
        ctx.details_menu.close()
        current = await actor()
        parent = await service.authorize(current, state['agent'])
        if ctx.client.is_deleted:
            return
        with ui.dialog() as dialog, ui.card().classes('w-full max-w-xl gap-4'):
            ui.label('Create subgroup under ' + parent['name']).classes('text-xl font-semibold')
            imported = {}
            imports = [0, 0]  # setup files chosen, and dealt with; a chosen one will still fill the form

            def loading():
                return imports[0] > imports[1]

            def count_import(step):
                imports[step] += 1
                lock_fields((import_button, name, model, instructions, import_box, create_button), loading())

            async def load_file(event):
                try:
                    if event.file.size() > agent_setup.MAX_BYTES:
                        raise ValueError(too_large)
                    setup = agent_setup.parse(await event.file.read())
                    found = await agent_setup.review(service, runtime, await actor(), parent['id'], setup)
                    if dialog.is_deleted or not create_button.enabled:
                        return
                    name.set_value(found['name'])
                    model.set_value(found['model'])
                    instructions.set_value(found['prompt'])
                    imported.update(found)
                    import_box.clear()
                    with import_box:
                        imported['collect'] = imported_fields(found)
                finally:
                    if not dialog.is_deleted:
                        upload.reset()
                        count_import(1)

            too_large = f'The agent setup file is larger than {agent_setup.MAX_BYTES // 1024} KiB'
            upload = ui.upload(auto_upload=True, max_file_size=agent_setup.MAX_BYTES,
                               on_upload=lambda event: protect(lambda: load_file(event)),
                               on_rejected=lambda: ui.notify(too_large, type='negative')).props('accept=".json"').classes('hidden')
            # Not on_begin_upload: the server calls it only after its permission check of the upload request.
            upload.on('added', lambda: count_import(0), args=[])
            upload.on('failed', lambda: (count_import(1), ui.notify('Upload failed', type='negative')))
            import_button = ui.button('Import from file', icon='upload_file').props('outline').on(
                'click', js_handler=f'() => getElement({upload.id}).$refs.qRef.pickFiles()')
            name = ui.input('Name').props('autofocus maxlength=64').classes('w-full')
            model = ui.input('Model ID (blank inherits parent)').classes('w-full')
            instructions = ui.textarea('System prompt (blank inherits parent)').classes('w-full')
            import_box = ui.column().classes('w-full min-w-0 gap-2')
            result_label = ui.label('').classes('text-sm')

            async def create_imported():
                choice = imported['collect']()
                chosen_model, prompt = (model.value or '').strip(), instructions.value or ''
                thinking = choice['thinking']
                problems = []
                if thinking and chosen_model != imported['model']:
                    thinking = None  # it was checked for the model from the file only
                    problems.append('The thinking level was left at the parent’s because you chose another model.')
                if choice['sentence']:
                    prompt = (prompt or parent['instructions']).rstrip() + '\n\n' + choice['sentence']
                child, failed = await agent_setup.create(
                    service, await actor(), parent['id'], (name.value or '').strip(), chosen_model or None, prompt or None,
                    thinking=thinking, switches=choice['switches'], servers=choice['servers'], skills=choice['skills'])
                for problem in problems + failed:
                    ui.notify(f'{child["name"]} was created, but: {problem}', type='warning', timeout=0, close_button=True)
                return child

            async def create():
                if not create_button.enabled:
                    return
                if loading():
                    raise ValueError('The setup file is still loading. Wait a moment.')
                create_button.disable()
                result_label.set_text('Provisioning CloudStack identity…')
                try:
                    await service.authorize(await actor(), parent['id'])
                    if dialog.is_deleted:
                        return
                    child = await create_imported() if imported else await service.create_subgroup(
                        parent['id'], (name.value or '').strip(), (model.value or '').strip() or None, instructions.value or None)
                    if not dialog.is_deleted:
                        dialog.close()
                    await ctx.refresh()
                    await ctx.show_agent(child['id'])
                finally:
                    if not dialog.is_deleted:
                        create_button.enable()
                        result_label.set_text('')

            name.on('keydown.enter', lambda: protect(create))
            with ui.row().classes('w-full justify-end'):
                ui.button('Cancel', on_click=dialog.close).props('flat')
                create_button = ui.button('Create subgroup', on_click=lambda: protect(create))
        dialog.on('hide', lambda: safe_delete(dialog))
        dialog.open()
    ctx.subgroup_dialog = subgroup_dialog

import asyncio
import base64
import binascii
import json
import math
import time

import httpx
from nicegui import ui

from .provider_check import PROTOCOLS, explain
from .runtime import provider_models, test_provider
from .diagnostics import diagnose
from .gpu import describe_plan
from .health import load_provider_usage, usage_rows
from .limits import RUN_SLOTS
from .service import SHELL_HOME_GIB
from .web_mcp_export import keys_panel
from .web_resources import ago
from .web_sidebar import agent_label

# Only a starting point for a new provider: protocol and address stay editable. The local ones name a container.
PRESETS = {
    'OpenAI': ('responses', 'https://api.openai.com/v1'),
    'Claude': ('anthropic', 'https://api.anthropic.com/v1'),
    'OpenRouter': ('chat', 'https://openrouter.ai/api/v1'),
    'DeepInfra': ('chat', 'https://api.deepinfra.com/v1/openai'),
    'DeepSeek': ('chat', 'https://api.deepseek.com'),  # no /v1; thinking.py knows the host
    'Groq': ('chat', 'https://api.groq.com/openai/v1'),
    'NanoGPT': ('chat', 'https://api.nano-gpt.com/api/v1'),
    'Together AI': ('chat', 'https://api.together.ai/v1'),
    'xAI': ('chat', 'https://api.grok.com/v1'),
    'Ollama': ('chat', 'http://ollama:11434/v1'),
    'llama.cpp': ('chat', 'http://inference:8080/v1'),
}

SHELL_SETUP_MESSAGE = ('Please set up the agent shell host for this hub using the agent-shell-host skill: '
                       'use an existing tagged VM if there is one, otherwise deploy a new one, and report when it is ready.')
SHELL_RERUN_MESSAGE = ('Please re-run the agent-shell-host skill on the existing agent shell host: check every step and repair '
                       'what is missing or outdated, idempotently, and report what changed.')
AGE_CUTOFFS = {'any': 0, '1h': 3600, '24h': 86400}


def lock_fields(fields, locked):
    """Refuse input in the page while a form loads. Unlike disable(), the server still takes what was already on its way,
    so the values it sets afterwards always reach the page."""
    for field in fields:
        field.props('readonly inert') if locked else field.props(remove='readonly inert')


def filter_escalations(rows, *, agent='__all__', command='__all__', age='any', now=None):
    """Filter escalation rows by agent id, command name, and minimum age bucket."""
    cutoff = AGE_CUTOFFS.get(age or 'any', 0)
    current = time.time() if now is None else now
    return [
        row for row in rows
        if (agent in (None, '__all__') or row['agent_id'] == agent)
        and (command in (None, '__all__') or row['command'] == command)
        and (cutoff == 0 or (current - row['created']) > cutoff)
    ]


def settings_card():
    """A dialog card of fixed height: only the tab panels inside scroll, so Save stays in view."""
    return ui.card().classes('w-full max-w-xl gap-3 p-3 flex-nowrap').style(
        'height:calc(var(--viewport-height,100dvh)*.85);overflow:hidden')


def tabbed(names, value=None):
    with ui.tabs().props('dense no-caps').classes('w-full shrink-0') as tabs:
        for name in names:
            ui.tab(name).style('min-width:0;padding:0 1px;flex:1 0 auto')
    panels = {}
    with ui.tab_panels(tabs, value=value if value in names else names[0]).classes('w-full flex-1 min-h-0 bg-transparent'):
        for name in names:
            panels[name] = ui.tab_panel(name).classes('px-0 py-2 gap-4')
    return tabs, panels


async def confirm_delete(kind, name, references, remedy):
    """True once the owner confirms; while agents still use it, only say which."""
    with ui.dialog() as dialog, ui.card().classes('w-full max-w-md gap-3'):
        if references['using']:
            ui.label(f'{name} is still in use').classes('text-base font-semibold')
            ui.label('Used by: ' + ', '.join(references['using']) + '. ' + remedy).classes('text-sm break-words')
            ui.button('Close', on_click=lambda: dialog.submit(False)).props('flat')
        else:
            ui.label(f'Delete {kind} {name}?').classes('text-base font-semibold break-words')
            ui.label('Its stored credential is removed. This cannot be undone.').classes('text-sm')
            if references['allowed']:
                ui.label('Also removed from the selection of: ' + ', '.join(references['allowed'])).classes(
                    'text-sm break-words')
            if references.get('summary'):
                ui.label('The summary model is switched off.').classes('text-sm')
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('Cancel', on_click=lambda: dialog.submit(False)).props('flat')
                ui.button('Delete', color='negative', on_click=lambda: dialog.submit(True)).mark('confirm-delete')
    confirmed = await dialog
    if not dialog.is_deleted:
        dialog.delete()
    return bool(confirmed)


def setup_admin_dialogs(ctx):
    actor, agents, protect, runtime, service = ctx.actor, ctx.agents, ctx.protect, ctx.runtime, ctx.service

    def safe_delete(element):
        if not element.is_deleted:
            element.delete()

    ctx.escalation_rows = []
    deciding_escalations = set()
    bulk_dismissing = False
    detail_request_id = None
    detail_plan = []

    with ui.dialog() as escalation_dialog, ui.card().classes('w-full max-w-xl min-w-0 gap-4'):
        ui.label('Escalation requests').classes('text-xl font-semibold')
        # The dialog says what the header icon stands for: a touch screen shows no tooltip.
        ui.label('Approvals: requests from your agents that wait for your decision.').classes(
            'text-sm text-stone-600').mark('approvals_help')
        with ui.row().classes('w-full flex-wrap items-center gap-2'):
            agent_filter = ui.select({'__all__': 'All'}, value='__all__', label='Agent').props(
                'dense outlined').classes('flex-1 min-w-[100px]').mark('escalation_agent_filter')
            command_filter = ui.select({'__all__': 'All'}, value='__all__', label='Command').props(
                'dense outlined').classes('flex-1 min-w-[100px]').mark('escalation_command_filter')
            age_filter = ui.select({'any': 'Any', '1h': '> 1 h', '24h': '> 24 h'}, value='any', label='Age').props(
                'dense outlined').classes('flex-1 min-w-[90px]').mark('escalation_age_filter')
        escalation_content = ui.column().classes('w-full min-w-0 gap-2')
        with ui.row().classes('w-full items-center justify-between gap-2'):
            dismiss_filtered_btn = ui.button('Dismiss filtered', on_click=lambda: protect(dismiss_filtered)).props(
                'outline color=negative no-caps').mark('dismiss_filtered_escalations')
            dismiss_filtered_btn.set_visibility(False)
            ui.button('Close', on_click=escalation_dialog.close).props('flat')

    with ui.dialog() as escalation_detail_dialog, ui.card().classes('w-full max-w-xl min-w-0 gap-4'):
        escalation_detail_content = ui.column().classes('w-full min-w-0 gap-4')
        ui.button('Back to requests', on_click=escalation_detail_dialog.close).props('flat')

    async def decide_escalation(request_id, approve):
        if request_id in deciding_escalations:
            return
        deciding_escalations.add(request_id)
        render_escalation_detail()
        try:
            await service.decide_escalation(await actor(), request_id, approve)
            if approve:
                await runtime.deliver_escalation_decisions()
        finally:
            deciding_escalations.discard(request_id)
            render_escalation_detail()
            await ctx.refresh_escalations(await actor())

    def render_escalation_detail():
        escalation_detail_content.clear()
        row = next((row for row in ctx.escalation_rows if row['id'] == detail_request_id), None)
        with escalation_detail_content:
            if not row:
                ui.label('Request unavailable.')
                return
            ui.label(agents.get(row['agent_id'], {}).get('name', row['agent_id'])).classes('font-semibold break-all')
            ui.label('Dismissed' if row['status'] == 'deferred' else row['status'].capitalize()).classes('text-sm')
            ui.label('Goal: ' + row['description']).classes('w-full whitespace-pre-wrap break-words font-semibold')
            ui.label('Permission needed: ' + row['reason']).classes('w-full whitespace-pre-wrap break-words text-sm')
            ui.label(row['command']).classes('w-full font-mono font-semibold break-all')
            if row['conversation_id']:
                ui.button('Open conversation', on_click=lambda: protect(lambda: open_request_conversation(row))).props(
                    'outline no-caps')
            params = dict(row['params'])
            userdata = params.get('userdata')
            if isinstance(userdata, str):
                try:
                    params['userdata'] = base64.b64decode(userdata, validate=True).decode()
                    ui.label('userdata is shown decoded from base64').classes('text-xs font-semibold')
                except (binascii.Error, UnicodeDecodeError):
                    ui.label('userdata is not valid base64 text; shown as sent').classes('text-xs font-semibold')
            ui.label(json.dumps(params, indent=2, ensure_ascii=False)).classes(
                'w-full whitespace-pre-wrap break-all font-mono text-xs')
            for text in detail_plan if row['status'] == 'pending' else []:
                ui.label(text).classes('w-full whitespace-pre-wrap break-words text-sm')
            if row['status'] == 'pending':
                with ui.row():
                    approve = ui.button('Approve', on_click=lambda: protect(
                        lambda: decide_escalation(row['id'], True)))
                    dismiss = ui.button('Dismiss', on_click=lambda: protect(
                        lambda: decide_escalation(row['id'], False))).props('outline')
                    approve.set_enabled(row['id'] not in deciding_escalations)
                    dismiss.set_enabled(row['id'] not in deciding_escalations)
            if row.get('result'):
                ui.label(json.dumps(row['result'], indent=2, ensure_ascii=False)).classes(
                    'w-full whitespace-pre-wrap break-all text-xs')

    async def open_request_conversation(row):
        escalation_detail_dialog.close()
        escalation_dialog.close()
        await ctx.open_conversation(row['agent_id'], row['conversation_id'])

    async def open_escalation_detail(request_id):
        nonlocal detail_request_id, detail_plan
        await ctx.refresh_escalations(await actor())
        detail_request_id, detail_plan = request_id, []
        if next((r['command'] for r in ctx.escalation_rows if r['id'] == request_id), None) == 'grantGpuPolicy':
            try:
                detail_plan = ['Approving applies, top-down:'] + describe_plan(await service.gpu_grant_plan(await actor(), request_id))
            except Exception as exc:
                detail_plan = [str(diagnose(exc, tool='gpu_grant_plan'))]
        render_escalation_detail()
        escalation_detail_dialog.open()

    def filtered_escalations():
        return filter_escalations(
            ctx.escalation_rows,
            agent=agent_filter.value,
            command=command_filter.value,
            age=age_filter.value,
        )

    async def dismiss_filtered():
        nonlocal bulk_dismissing
        targets = [row['id'] for row in filtered_escalations() if row['status'] == 'pending']
        if not targets or bulk_dismissing:
            return
        count = len(targets)
        noun = 'request' if count == 1 else 'requests'
        with ui.dialog() as confirm_dialog, ui.card().classes('w-full max-w-md gap-3'):
            ui.label(f'Dismiss {count} pending escalation {noun}?').classes('text-base font-semibold')
            ui.label('Agents will not be invoked and no infrastructure changes will be made.').classes('text-sm text-stone-600')
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('Cancel', on_click=lambda: confirm_dialog.submit(False)).props('flat')
                ui.button('Dismiss', color='negative', on_click=lambda: confirm_dialog.submit(True)).mark('confirm_dismiss_filtered')
        confirmed = await confirm_dialog
        safe_delete(confirm_dialog)
        if not confirmed or escalation_dialog.is_deleted:
            return
        bulk_dismissing = True
        dismiss_filtered_btn.disable()
        dismissed = 0
        try:
            current = await actor()
            for req_id in targets:
                if escalation_dialog.is_deleted or ctx.client.is_deleted:
                    break
                result = await service.decide_escalation(current, req_id, approve=False)
                if result.get('status') == 'deferred':
                    dismissed += 1
            if escalation_dialog.is_deleted or ctx.client.is_deleted:
                return
            await ctx.refresh_escalations(await actor())
            if not ctx.client.is_deleted:
                ui.notify(f'Dismissed {dismissed} escalation ' + ('request.' if dismissed == 1 else 'requests.'), type='positive')
        finally:
            bulk_dismissing = False
            if not escalation_dialog.is_deleted:
                render_escalations()

    def render_escalations():
        agent_options = {'__all__': 'All'} | dict(sorted(
            ((row['agent_id'], agents.get(row['agent_id'], {}).get('name', row['agent_id']))
             for row in ctx.escalation_rows),
            key=lambda item: item[1].casefold(),
        ))
        if agent_filter.options != agent_options:
            next_agent = agent_filter.value if agent_filter.value in agent_options else '__all__'
            agent_filter.set_options(agent_options, value=next_agent)
        cmd_options = {'__all__': 'All'} | {cmd: cmd for cmd in sorted({row['command'] for row in ctx.escalation_rows})}
        if command_filter.options != cmd_options:
            next_cmd = command_filter.value if command_filter.value in cmd_options else '__all__'
            command_filter.set_options(cmd_options, value=next_cmd)

        visible_rows = filtered_escalations()
        pending_count = sum(row['status'] == 'pending' for row in visible_rows)
        dismiss_filtered_btn.set_visibility(pending_count >= 1)
        dismiss_filtered_btn.set_enabled(pending_count >= 1 and not bulk_dismissing)

        escalation_content.clear()
        with escalation_content:
            if not ctx.escalation_rows:
                ui.label('No escalation requests.')
            elif not visible_rows:
                ui.label('No matching escalation requests.')
            for row in visible_rows:
                with ui.button(color=None, on_click=lambda _, request_id=row['id']: protect(
                        lambda: open_escalation_detail(request_id))).props(
                            'flat no-caps aria-haspopup="dialog"').classes(
                                'escalation-summary w-full min-w-0 p-3 border rounded'):
                    with ui.column().classes('w-full min-w-0 gap-1'):
                        ui.label(' · '.join((
                            'Dismissed' if row['status'] == 'deferred' else row['status'].capitalize(),
                            agents.get(row['agent_id'], {}).get('name', row['agent_id']), row['command'],
                            ago(time.time() - row['created'], minute='m', gap='')))).classes(
                                'w-full text-xs text-left text-stone-600 break-all')
                        ui.label(row['description']).classes('w-full truncate text-left text-base font-bold')
                        ui.label(row['reason']).classes('w-full truncate text-left text-sm text-stone-600')
        if detail_request_id is not None:
            render_escalation_detail()

    for select in (agent_filter, command_filter, age_filter):
        select.on_value_change(lambda: render_escalations())

    async def refresh_escalations(current):
        if current.get('type') != 1:
            return
        rows = await service.list_escalation_requests(current)
        count = sum(row['status'] == 'pending' for row in rows)
        ctx.escalation_button.props(f'aria-label="Escalation requests: {count} pending"')
        ctx.escalation_badge.set_text(str(count))
        ctx.escalation_badge.set_visibility(bool(count))
        ctx.escalation_button.classes(add='pending' if count else '', remove='' if count else 'pending')
        if rows != ctx.escalation_rows:
            ctx.escalation_rows = rows
            render_escalations()
    ctx.refresh_escalations = refresh_escalations

    async def open_escalations(agent_name=None):
        """The approvals list; a push notification names an agent, whose newest pending request opens on top."""
        await ctx.refresh_escalations(await actor())
        render_escalations()
        escalation_dialog.open()
        waiting = next((row for row in ctx.escalation_rows if row['status'] == 'pending' and
                        agent_label(agents.get(row['agent_id'], {'name': row['agent_name']})) == agent_name), None)
        if waiting:
            await open_escalation_detail(waiting['id'])
    ctx.open_escalations = open_escalations

    async def platform_dialog():
        current = await actor()
        if current.get('type') != 1:
            raise PermissionError('Platform administrator required')
        if ctx.client.is_deleted:
            return
        with ui.dialog() as dialog, settings_card():
            ui.label('Platform settings').classes('text-xl font-semibold shrink-0')
            gpu_recovery = bool(service.settings.gpu_helper_socket)
            tabs, panels = tabbed(['General', 'Shells', 'Secrets', 'MCP', *(['GPU'] if gpu_recovery else [])])
            with panels['General']:
                url = ui.input('CloudStack Dashboard URL', value=service.dashboard_url(current)).classes('w-full')
                ui.label('Browser-accessible private URL. CloudStack uses its own login; blank hides the link.').classes('text-sm')
                owner_key = ui.textarea('Owner SSH public key', value=service.owner_ssh_key(current)).classes('w-full')
                ui.label('Added alongside agent access to compatible new managed VMs.').classes('text-sm')
                request_limit = ui.number('Open escalation requests per agent', value=service.escalation_request_limit(),
                                          min=1, step=1, precision=0).classes('w-full')
                ui.label('Global limit across all conversations. Pending requests and commands being applied count as open.').classes('text-sm')
                slots = ui.number('Runs at the same time', value=service.run_slots(), min=RUN_SLOTS[0], max=RUN_SLOTS[1],
                                  step=1, precision=0).classes('w-full').mark('run-slots')
                ui.label('How many runs of all agents may use their model at once; others queue. A run waiting for a long command '
                         'does not count. Applies at once.').classes('text-sm')
            with panels['Shells']:
                hosts = set(service.agent_shell_hosts())
                names = {vm['id']: vm.get('displayname') or vm['name'] for vm in ctx.state['data'].get('vms', []) if vm['id'] in hosts}
                saved = service.store.one("SELECT value FROM platform_settings WHERE name='agent_shell_host'")
                shell_host = ui.select({'': 'Off', **names}, value=saved['value'] if saved and saved['value'] in names else '',
                                       label='Agent shell host').classes('w-full').mark('agent-shell-host')
                ui.label('Managed VM (owned by Global Admin or the root Main Agent) that runs each agent\'s terminal container. '
                         'A VM tagged dirigentenstab-agent-shell-host also qualifies when this is Off.').classes('text-sm')
                share_logins = ui.switch('Share harness logins across agents', value=service.shell_share_logins()).mark('shell-share-logins')
                ui.label('File logins (Codex, Gemini, opencode, gh) live in one volume shared by every agent shell; env-var logins use secrets. '
                         'Applies when a shell container is next recreated.').classes('text-sm')
                home_gib = ui.number('Agent shell home size (GiB)', value=service.shell_home_gib(), min=SHELL_HOME_GIB[0],
                                     max=SHELL_HOME_GIB[1], step=1, precision=0).classes('w-full').mark('shell-home-gib')
                ui.label('Fixed per agent; a larger value grows homes on their next container recreation, homes never shrink.').classes('text-sm')
                main = next((a for a in ctx.agents.values() if a.get('is_main')), None)
                try:
                    resolved = await service.agent_shell_host(fresh=True)
                except ValueError as exc:
                    resolved = str(exc)
                if dialog.is_deleted:
                    return
                if main:
                    async def setup_shell_host():
                        if not dialog.is_deleted:
                            dialog.close()
                        await service.install_agent_shell_skill(await actor())
                        await ctx.show_agent(main['id'])
                        await ctx.new_conversation()
                        ctx.prompt.set_value(SHELL_RERUN_MESSAGE if resolved in hosts else SHELL_SETUP_MESSAGE)
                        await ctx.send()
                    ui.button(('Re-run setup with ' if resolved in hosts else 'Set up with ') + agent_label(main), on_click=lambda: protect(setup_shell_host)).props(
                        'outline no-caps').mark('setup-agent-shell-host')
                if resolved and resolved not in hosts:
                    ui.label(resolved).classes('text-sm text-red-600')
            with panels['Secrets']:
                ui.label('Secrets').classes('font-semibold')
                ui.label('Write-only named values injected by the hub into VM commands and files; agents see names only. '
                         'Granting is per agent in its settings. Setting an existing name replaces its value.').classes('text-sm')
                secret_name = ui.select(service.secret_names(), label='Secret name', with_input=True,
                                        new_value_mode='add-unique').classes('w-full').mark('secret-name')
                secret_value = ui.input('Value (never shown again)', password=True, password_toggle_button=True).classes('w-full').mark('secret-value')

                def show_secret_names(chosen):
                    names = service.secret_names()
                    # A new name typed during an action stays: a value that is not in the list would be dropped.
                    secret_name.set_options(names + [chosen] if chosen and chosen not in names else names, value=chosen)

                async def set_secret():
                    name, value = secret_name.value or '', secret_value.value or ''
                    service.save_secret(await actor(), name, value)
                    if secret_value.value == value:  # else typed since: not saved yet
                        secret_value.set_value('')
                    show_secret_names(secret_name.value)
                    ui.notify('Secret saved.', type='positive')

                async def delete_secret():
                    name, value = secret_name.value or '', secret_value.value
                    service.delete_secret(await actor(), name)
                    show_secret_names(None if secret_name.value == name else secret_name.value)
                    if secret_value.value == value:
                        secret_value.set_value('')
                    ui.notify('Secret deleted.', type='positive')
                with ui.row().classes('w-full gap-2'):
                    ui.button('Set secret', on_click=lambda: protect(set_secret)).props('outline').mark('set-secret')
                    ui.button('Delete secret', on_click=lambda: protect(delete_secret), color='negative').props('flat').mark('delete-secret')
            with panels['MCP']:
                keys_panel(ctx)
            if gpu_recovery:
                with panels['GPU'], ui.expansion('GPU operation recovery', icon='restore').classes('w-full'):
                    operation = ui.select([], label='GPU operation reference').classes('w-full')

                    async def load_operations():
                        data = await service.gpu_admin(await actor())
                        if not dialog.is_deleted:
                            operation.set_options({o['id']: o['id'] + ' · ' + o['phase'] for o in data['operations']})

                    async def recover(action):
                        if not operation.value:
                            raise ValueError('Select a saved GPU operation')
                        result = await service.gpu_admin(await actor(), action, operation_id=operation.value)
                        ui.notify('GPU operation verified: ' + json.dumps(result)[:1024], type='positive')
                    ui.button('Load GPU operations', on_click=lambda: protect(load_operations)).props('outline')
                    ui.button('Reconcile GPU operation', on_click=lambda: protect(lambda: recover('reconcile'))).props('outline')
                    ui.button('Resume saved pre-dispatch GPU plan', on_click=lambda: protect(lambda: recover('resume'))).props('outline')

            async def save():
                save_button.disable()
                try:
                    actor_identity = await actor()
                    if dialog.is_deleted:
                        return
                    if (type(request_limit.value) not in {int, float} or not math.isfinite(request_limit.value)
                            or request_limit.value < 1 or int(request_limit.value) != request_limit.value):
                        tabs.set_value('General')
                        raise ValueError('Open escalation requests per agent must be a positive whole number')
                    if type(slots.value) not in {int, float} or slots.value not in range(RUN_SLOTS[0], RUN_SLOTS[1] + 1):
                        tabs.set_value('General')
                        raise ValueError(f'Runs at the same time must be a whole number from {RUN_SLOTS[0]} to {RUN_SLOTS[1]}')
                    if (type(home_gib.value) not in {int, float} or not math.isfinite(home_gib.value)
                            or int(home_gib.value) != home_gib.value):
                        tabs.set_value('Shells')
                        raise ValueError('Agent shell home size must be a whole number of GiB')
                    try:
                        await service.save_owner_ssh_key(actor_identity, owner_key.value or '')
                        if dialog.is_deleted:
                            return
                        service.save_escalation_request_limit(actor_identity, int(request_limit.value))
                        service.save_run_slots(actor_identity, int(slots.value))
                        service.save_dashboard_url(actor_identity, url.value or '')
                    except ValueError:
                        tabs.set_value('General')
                        raise
                    try:
                        service.save_agent_shell_host(actor_identity, shell_host.value or '')
                        service.save_agent_shell_storage(actor_identity, bool(share_logins.value), int(home_gib.value))
                    except ValueError:
                        tabs.set_value('Shells')
                        raise
                    await ctx.refresh_shell_toggle()
                    value = service.dashboard_url(actor_identity)
                    for link in ctx.dashboard_links:
                        link.props['href'] = value or '#'
                        link.set_visibility(bool(value))
                        link.update()
                    if not dialog.is_deleted:
                        dialog.close()
                finally:
                    if not dialog.is_deleted:
                        save_button.enable()
            with ui.row().classes('w-full justify-end shrink-0'):
                ui.button('Cancel', on_click=dialog.close).props('flat')
                save_button = ui.button('Save', on_click=lambda: protect(save))
        dialog.on('hide', lambda: safe_delete(dialog))
        dialog.open()
    ctx.platform_dialog = platform_dialog

    async def provider_dialog():
        current = await actor()
        if current.get('type') != 1:
            raise PermissionError('Root administrator required')
        providers = {p['id']: p for p in await service.providers(current)}
        usage = await asyncio.to_thread(load_provider_usage, service.store)
        if ctx.client.is_deleted:
            return
        with ui.dialog() as dialog, ui.card().classes('w-full max-w-xl gap-3'):
            ui.label('Model providers').classes('text-xl font-semibold')
            existing = ui.select({'': 'New provider', **{key: p['name'] for key, p in providers.items()}},
                                 value='', label='Provider').classes('w-full')
            health_rows = ui.label('').classes('whitespace-pre-wrap text-xs text-stone-600').props('aria-label="Provider health"')

            def apply_preset(event):
                if event.value in PRESETS:
                    protocol.set_value(PRESETS[event.value][0])
                    base_url.set_value(PRESETS[event.value][1])
            preset = ui.select([*PRESETS, 'Other'], value='Other', label='Preset (fills in protocol and address)',
                               on_change=apply_preset).classes('w-full')
            preset.bind_visibility_from(existing, 'value', backward=lambda value: not value)
            ui.label('Replace the host name with the address of your own server.').classes(
                'text-sm text-stone-600').bind_visibility_from(preset, 'value', backward=lambda value: value in {'Ollama', 'llama.cpp'})
            name = ui.input('Name').classes('w-full')
            protocol = ui.select(PROTOCOLS, value='chat', label='Protocol').classes('w-full')
            base_url = ui.input('Base URL (including /v1)').classes('w-full')
            key = ui.input('API key (blank keeps existing)', password=True, password_toggle_button=True).classes('w-full')
            model = ui.input('Default model / test model').classes('w-full')
            timeout_input = ui.number('Request timeout (seconds)', value=None, min=10, max=1800, step=1,
                                      precision=0, placeholder='60').props('clearable').classes('w-full')
            header_rows = []
            with ui.expansion('Advanced settings').classes('w-full'):
                ui.label('Additional HTTP headers').classes('font-semibold')
                ui.label('Values may use {{conversation_id}} and {{app_version}}. Saved values stay hidden; '
                         'leave a value blank to keep it.').classes('text-sm text-stone-600')
                header_box = ui.column().classes('w-full gap-1')

                def add_header(header_name='', saved=False):
                    with header_box:
                        with ui.row().classes('w-full items-center no-wrap gap-2') as row:
                            header_name = ui.input('Header name', value=header_name).classes('flex-1')
                            header_value = ui.input('Header value', password=True, password_toggle_button=True,
                                                    placeholder='unchanged' if saved else '').classes('flex-1')
                            ui.button(icon='delete', on_click=lambda: (header_rows.remove((header_name, header_value)),
                                                                       row.delete())).props('flat round aria-label="Remove header"')
                    header_rows.append((header_name, header_value))

                add_button = ui.button('Add header', icon='add', on_click=lambda: add_header()).props('flat')
            test_status = ui.label('').classes('whitespace-pre-wrap text-sm')
            model_options = ui.select([], label='Discovered models',
                                      on_change=lambda e: model.set_value(e.value or '')).classes('w-full')

            selection_generation = 0
            form_provider = ''  # whose values the form holds; None while they load

            def form_fields():
                return (preset, name, protocol, base_url, key, model, timeout_input, add_button, model_options,
                        *action_buttons, *(field for row in header_rows for field in row))

            async def selected(event):
                nonlocal selection_generation, form_provider
                if event.value == form_provider:
                    return  # save() has just stored what the form shows
                selection_generation += 1
                generation = selection_generation
                form_provider = None
                lock_fields(form_fields(), True)
                current = await actor()
                saved = (await service.get_provider(current, event.value))['extra_headers'] if event.value else None
                if generation != selection_generation or dialog.is_deleted:
                    return
                lock_fields(form_fields(), False)
                provider = providers.get(event.value, {})
                preset.set_value('Other')
                name.set_value(provider.get('name', ''))
                protocol.set_value(provider.get('protocol', 'chat'))
                base_url.set_value(provider.get('base_url', ''))
                model_options.set_options([])  # first: losing its value empties the model
                model.set_value(provider.get('default_model', ''))
                timeout_input.set_value(provider.get('timeout_seconds'))
                key.set_value('')
                test_status.set_text('')
                health_rows.set_text('\n'.join(usage_rows(usage.get(event.value))) if event.value else '')
                header_box.clear()
                header_rows.clear()
                for header in (service.store.open(saved) if saved else {}):
                    add_header(header, saved=True)
                form_provider = event.value

            async def save():
                nonlocal form_provider
                if existing.value != form_provider:
                    raise ValueError('The chosen provider is not loaded. Wait a moment or choose it again.')
                generation = selection_generation
                timeout_val = timeout_input.value
                if timeout_val in (None, ''):
                    timeout_seconds = None
                elif (type(timeout_val) not in {int, float} or not math.isfinite(timeout_val)
                      or int(timeout_val) != timeout_val):
                    raise ValueError('Provider request timeout must be a whole number of seconds from 10 to 1800')
                else:
                    timeout_seconds = int(timeout_val)
                secrets = [(field, field.value) for field in (key, *(value for _, value in header_rows))]
                values = ((name.value or '').strip(), protocol.value, (base_url.value or '').strip(), key.value or '',
                          (model.value or '').strip(), form_provider or None,
                          {(n.value or '').strip(): (v.value or '') for n, v in header_rows
                           if (n.value or '').strip() or (v.value or '')})
                provider_id = await service.save_provider(await actor(), *values, timeout_seconds=timeout_seconds)
                if dialog.is_deleted:
                    return provider_id
                if generation == selection_generation:
                    for field, value in secrets:
                        if field.value == value:  # else typed since: not saved yet
                            field.set_value('')
                        if field is not key:
                            field.props('placeholder=unchanged')
                updated = await service.providers(await actor())
                if dialog.is_deleted:
                    return provider_id
                providers.clear()
                providers.update({p['id']: p for p in updated})
                chosen = existing.value
                if generation == selection_generation and chosen == form_provider != provider_id:
                    chosen = form_provider = provider_id
                    health_rows.set_text('\n'.join(usage_rows(usage.get(provider_id))))
                existing.set_options({'': 'New provider', **{k: p['name'] for k, p in providers.items()}},
                                     value=chosen)
                summary_provider.set_options({'': 'Disabled', **{k: p['name'] for k, p in providers.items()}},
                                             value=summary_provider.value)
                test_status.set_text('Provider saved. Run the tool-calling test before assigning it to an agent.')
                return provider_id

            async def discover():
                provider_id = await save()
                if dialog.is_deleted or existing.value != provider_id:
                    return
                provider = await service.get_provider(await actor(), provider_id)
                if dialog.is_deleted or existing.value != provider_id:
                    return
                try:
                    models = await provider_models(provider, service.store)
                except (httpx.HTTPError, ValueError) as exc:
                    if not dialog.is_deleted and existing.value == provider_id:
                        test_status.set_text('No model list: ' + explain(exc, provider, service.store)
                                             + ' You can also enter a model ID.')
                    return
                if dialog.is_deleted or existing.value != provider_id:
                    return
                model_options.set_options(models)
                test_status.set_text(f'{len(models)} model(s) discovered. Manual IDs are also supported.')

            async def test():
                provider_id = await save()
                if dialog.is_deleted or existing.value != provider_id:
                    return
                provider = await service.get_provider(await actor(), provider_id)
                if dialog.is_deleted or existing.value != provider_id:
                    return
                test_status.set_text('Testing reachability, authentication, model and actual tool calling…')
                result = await test_provider(provider, (model.value or '').strip(), service.store)
                if dialog.is_deleted or existing.value != provider_id:
                    return
                labels = {'reachable': 'Reachable', 'authenticated': 'Authenticated',
                          'model_available': 'Model available', 'tool_calling': 'Tool calling'}
                test_status.set_text('\n'.join(f'{label}: {result.get(field)}' for field, label in labels.items())
                                     + ('\n' + result['error'] if result.get('error') else ''))

            async def run_action(fn):
                for button in action_buttons:
                    button.disable()
                try:
                    return await fn()
                finally:
                    if not dialog.is_deleted:
                        for button in action_buttons:
                            button.enable()

            async def delete():
                provider_id = existing.value
                if not provider_id:
                    raise ValueError('Select a provider first')
                references = await service.provider_references(await actor(), provider_id)
                if not await confirm_delete('model provider', providers[provider_id]['name'], references,
                                            'Choose another model or compaction provider for these agents first.'):
                    return
                await service.delete_provider(await actor(), provider_id)
                if dialog.is_deleted:
                    return
                providers.pop(provider_id, None)
                existing.set_options({'': 'New provider', **{k: p['name'] for k, p in providers.items()}},
                                     value='' if existing.value == provider_id else existing.value)
                summary_provider.set_options(
                    {'': 'Disabled', **{k: p['name'] for k, p in providers.items()}},
                    value='' if summary_provider.value == provider_id else summary_provider.value)
                ui.notify('Model provider deleted.', type='positive')

            existing.on_value_change(lambda e: protect(lambda: selected(e)))
            with ui.row().classes('w-full gap-2 flex-wrap'):
                save_button = ui.button('Save', on_click=lambda: protect(lambda: run_action(save)))
                discover_button = ui.button('Discover models', on_click=lambda: protect(lambda: run_action(discover))).props('outline')
                test_button = ui.button('Test tool calling', on_click=lambda: protect(lambda: run_action(test))).props('outline')
                ui.button('Delete provider', icon='delete', on_click=lambda: protect(delete), color='negative').props(
                    'flat').bind_visibility_from(existing, 'value', backward=bool).mark('delete-provider')
            action_buttons = (save_button, discover_button, test_button)
            ui.separator().classes('my-1')
            ui.label('Summary model').classes('text-lg font-semibold')
            ui.label('Globally select a model to name chats after the first message.').classes('text-sm text-stone-600')
            summary = service.summary_settings(current)
            summary_provider = ui.select({'': 'Disabled', **{k: p['name'] for k, p in providers.items()}},
                                         value=summary['provider_id'] or '', label='Summary model provider').classes('w-full')
            saved_summary_model = summary['model']
            summary_model = ui.select([saved_summary_model] if saved_summary_model else [],
                                      value=saved_summary_model or None, label='Summary model ID',
                                      with_input=True, new_value_mode='add-unique').classes('w-full')
            summary_model_status = ui.label('').classes('text-sm').props('role=status')
            summary_prompt = ui.textarea('Summary prompt', value=summary['prompt']).props('maxlength=16000 rows=2 autogrow').classes('w-full')

            async def load_summary_models():
                selected_provider = summary_provider.value
                if not selected_provider:
                    summary_model_status.set_text('Summary model disabled. Chats will retain the initial prompt excerpt.')
                    return
                summary_model.props('loading')
                try:
                    choices = await runtime.models(await actor(), selected_provider)
                    if not dialog.is_deleted and summary_provider.value == selected_provider:
                        selected_model = summary_model.value
                        summary_model.set_options(list(dict.fromkeys(([selected_model] if selected_model else []) + choices)),
                                                  value=selected_model)
                        summary_model_status.set_text(f'{len(choices)} models available. Custom IDs can be entered.' if choices
                                                      else 'No models discovered. Enter a custom Model ID and press Enter.')
                except Exception as exc:
                    if not dialog.is_deleted and summary_provider.value == selected_provider:
                        error = diagnose(exc, tool='discover_summary_models')
                        summary_model_status.set_text(str(error) + ' Enter a model ID manually.')
                finally:
                    if not dialog.is_deleted and summary_provider.value == selected_provider:
                        summary_model.props(remove='loading')

            async def save_summary():
                current_actor = await actor()
                if dialog.is_deleted:
                    return
                service.save_summary_settings(current_actor, summary_provider.value, summary_model.value or '', summary_prompt.value or '')
                summary_model_status.set_text('Summary model settings saved.')

            summary_provider.on_value_change(lambda: protect(load_summary_models))
            ui.timer(0.01, lambda: protect(load_summary_models), once=True)
            with ui.row().classes('w-full gap-2 flex-wrap items-center'):
                ui.button('Save summary model', on_click=lambda: protect(save_summary)).props('outline')
                ui.space()
                ui.button('Close', on_click=dialog.close).props('flat')
        dialog.on('hide', lambda: safe_delete(dialog))
        dialog.open()
    ctx.provider_dialog = provider_dialog

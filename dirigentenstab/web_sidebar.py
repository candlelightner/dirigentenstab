import html
import json
import time

from nicegui import ui

from . import push
from .web_resources import build_resources

# Safari only asks for permission during the click itself, before the server hears of it.
PUSH_CLICK_JS = """value => { window.dsPushPermission = value && window.Notification && window.PushManager
  ? Notification.requestPermission() : null }"""
PUSH_ON_JS = """if (!window.PushManager || !navigator.serviceWorker) return {problem: 'unsupported'};
if (await window.dsPushPermission !== 'granted') return {problem: 'blocked'};
try {
  await navigator.serviceWorker.register('/sw.js');
  const manager = (await navigator.serviceWorker.ready).pushManager;
  await (await manager.getSubscription())?.unsubscribe();  // another account's, or bound to a replaced hub key
  return (await manager.subscribe({userVisibleOnly: true, applicationServerKey: %s})).toJSON();
} catch (e) { return {problem: String(e)} }"""
PUSH_STATE_JS = """try { const worker = await navigator.serviceWorker?.getRegistration();
  return (await worker?.pushManager?.getSubscription())?.endpoint || null } catch (_) { return null }"""
PUSH_OFF_JS = """try { const worker = await navigator.serviceWorker?.getRegistration();
  await (await worker?.pushManager?.getSubscription())?.unsubscribe() } catch (_) {}"""
PUSH_PROBLEMS = {
    'unsupported': 'This browser offers no push notifications here. On iPhone and iPad, first add this page to the '
                   'Home Screen and open it from there.',
    'blocked': 'Notifications for this page are blocked. Allow them in the browser or system settings.',
}


SIDEBAR_VIEWS = ('Agents', 'VMs', 'Workspaces', 'Skills', 'Revoked')
# Markers of agents and conversations: the shape carries the meaning, the label says it.
MARKERS = {'queued': ('◷', 'Queued'), 'running': ('▶', 'Running'),
           'blocked': ('‖', 'Blocked or paused'), 'unread': ('●', 'Unread output')}
VM_MARKERS = (('▶', 'Running VM'), ('■', 'Stopped VM'), ('◆', 'Other VM state'))


def agent_label(agent):
    if agent.get('is_global'):
        return 'Global Admin'
    return 'Main Agent' if agent.get('is_main') else agent['name']


SORTS = ('Name', 'Recent activity', 'Attention first', 'VM state')


def hierarchy_nodes(data, mode='Agents', show_aliases=False, show_all_domains=False, sort='Name', activity=None):
    """Join authoritative CloudStack parents to managed-agent presentation metadata.

    `activity` maps agent id to {'updated', 'attention'}; it only orders siblings and Global Admin stays on top.
    """
    selected = set(mode) if isinstance(mode, (list, tuple, set)) else set(mode.split(' and '))

    def vm_label(vm):
        alias = vm.get('displayname')
        return alias if (show_aliases and alias and alias != vm.get('name')) else (vm.get('name') or vm['id'])

    global_agents = [a for a in data.get('agents', []) if a.get('is_global')]
    agents = {a['domain_id']: a for a in data.get('agents', []) if not a.get('is_global')}
    resources_by_agent = {}
    for vm in data.get('vms', []):
        kind = 'Workspaces' if vm.get('workspace') else 'VMs'
        if kind in selected and vm.get('owner_agent'):
            resources_by_agent.setdefault(vm['owner_agent'], []).append({
                'id': 'vm:' + vm['id'], 'label': vm_label(vm), 'icon': 'terminal' if vm.get('workspace') else 'dns',
                'state': str(vm.get('state') or ''), 'children': []})
    if 'Skills' in selected:
        for skill in data.get('skills', []):
            resources_by_agent.setdefault(skill['creator_agent_id'], []).append({
                'id': 'skill:' + skill['id'], 'label': skill['name'], 'icon': 'description', 'children': []})

    # By default keep only domains holding this hub's agents plus the path of ancestors leading to them.
    parents = {d['id']: d.get('parentdomainid') for d in data.get('domains', [])}
    keep = set()
    for domain_id in agents:
        while domain_id in parents and domain_id not in keep:
            keep.add(domain_id)
            domain_id = parents[domain_id]
    shown = [d for d in data.get('domains', []) if show_all_domains or d['id'] in keep]

    domains, roots = {}, []
    for domain in shown:
        agent = agents.get(domain['id'])
        node_id = 'agent:' + agent['id'] if agent else 'domain:' + domain['id']
        label = agent_label(agent) if agent else domain['name']
        icon = 'smart_toy' if agent else 'folder'
        children = list(resources_by_agent.get(agent['id'], [])) if agent else []
        domains[domain['id']] = {'id': node_id, 'label': label, 'icon': icon, 'children': children}

    for domain in shown:
        node = domains[domain['id']]
        parent = domains.get(domain.get('parentdomainid'))
        if parent is None or parent is node:
            roots.append(node)
        else:
            parent['children'].append(node)

    # Keep the global identity separate from the native domain hierarchy.
    native_roots = {d['id'] for d in data.get('domains', [])
                    if d.get('path') == 'ROOT' or d.get('level') == 0 or
                    (d['name'] == 'ROOT' and not d.get('parentdomainid'))}
    global_nodes = []
    for agent in global_agents:
        children = list(resources_by_agent.get(agent['id'], []))
        global_nodes.append({'id': 'agent:' + agent['id'], 'label': agent_label(agent),
                             'icon': 'admin_panel_settings', 'children': children})

    all_nodes = [
        child for node in roots for child in
        (node['children'] if node['id'].startswith('domain:') and node['id'].removeprefix('domain:') in native_roots else [node])
    ]

    running = {'vm:' + vm['id'] for vm in data.get('vms', []) if str(vm.get('state')).lower() == 'running'}

    def own(node):
        seen = (activity or {}).get(node['id'].removeprefix('agent:'), {}) if node['id'].startswith('agent:') else {}
        if sort == 'Recent activity':
            return -(seen.get('updated') or 0)
        if sort == 'Attention first':
            return {'blocked': 0, 'unread': 1}.get(seen.get('attention'), 2)
        if sort == 'VM state':
            return 1 if node['id'].startswith('vm:') and node['id'] not in running else 0
        return 0

    def rank(node):  # a domain ranks with its best descendant; ties fall back to name order
        return min([own(node)] + [rank(child) for child in node['children']])

    def order(nodes):
        for node in nodes:
            order(node['children'])
        nodes.sort(key=lambda node: (rank(node), node['label'].lower()))

    order(global_nodes)
    order(all_nodes)
    all_nodes = global_nodes + all_nodes

    # Revoked agents have no place in the domain tree any more: listed last, only when asked for.
    revoked = [{'id': 'revoked:' + row['id'], 'label': agent_label(row) + ' (revoked)', 'icon': 'block',
                'children': []} for row in data.get('revoked', [])] if 'Revoked' in selected else []

    if 'Agents' not in selected:
        def prune_and_mark(node):
            valid_children = []
            has_resource_in_sub = False
            for c in node.get('children', []):
                if c['id'].startswith(('vm:', 'skill:')):
                    valid_children.append(c)
                    has_resource_in_sub = True
                else:
                    child_pruned, child_has_resource = prune_and_mark(c)
                    if child_has_resource:
                        valid_children.append(child_pruned)
                        has_resource_in_sub = True
            if has_resource_in_sub:
                new_node = dict(node)
                new_node['children'] = valid_children
                new_node['selectable'] = False
                return new_node, True
            return None, False

        pruned = []
        for n in all_nodes:
            p, has_resource = prune_and_mark(n)
            if has_resource:
                pruned.append(p)
        return pruned + revoked

    return all_nodes + revoked


def mark_attention(nodes, attention):
    """Set attention markers (blocked/unread) in place on agent nodes and their ancestors; True when any node changed."""
    changed = False
    for node in nodes:
        changed = mark_attention(node.get('children', []), attention) or changed
        found = {attention.get(node['id'].removeprefix('agent:')) if node['id'].startswith('agent:') else None}
        found |= {child.get('attention') for child in node.get('children', [])}
        marker = 'blocked' if 'blocked' in found else 'unread' if 'unread' in found else None
        if node.get('attention') != marker:
            node['attention'], changed = marker, True
    return changed


def build_sidebar(ctx):
    data, identity, protect = ctx.data, ctx.identity, ctx.protect

    # QDrawer owns responsive visibility; a server model can lag a viewport change and reopen it.
    with ui.left_drawer(value=False).props('show-if-above breakpoint=900 bordered width=300 '
            ':model-value="null"').classes('bg-stone-50') as ctx.drawer:
        # Same 900px as the breakpoint above: wide screens keep the drawer pinned open.
        ctx.close_drawer = lambda: ui.run_javascript(
            f'if (innerWidth < 900) runMethod({ctx.drawer.id}, "hide", [])')
        with ui.column().classes('sidebar-column h-full w-full no-wrap p-3 gap-3'):
            # Tabs that toggle: several views can be shown together. Revoked agents are a rarer look back.
            ctx.views, ctx.view_buttons = ['Agents'], {}
            with ui.row().classes('sidebar-tabs w-full items-center no-wrap gap-1').props('role=group aria-label="Sidebar view"'):
                for name in SIDEBAR_VIEWS[:-1]:
                    ctx.view_buttons[name] = ui.button(name, color=None).props('flat no-caps').classes('flex-auto').mark(
                        f'sidebar_view_{name}')
            with ui.row().classes('w-full items-center no-wrap'):
                ctx.view_buttons['Revoked'] = ui.button('Revoked', icon='block', color=None).props(
                    'flat dense no-caps no-wrap size=sm aria-label="Show revoked agents"').classes(
                        'sidebar-revoked text-stone-500 shrink-0').mark('sidebar_view_Revoked')
                for name, button in ctx.view_buttons.items():
                    button.props(f'aria-pressed={str(name in ctx.views).lower()}')
                    button.disable()
                ui.space()
                ui.button(icon='close', on_click=lambda: ctx.drawer.run_method('hide')).props('flat round aria-label="Close agent hierarchy"')
                ctx.sort_button = ui.button(icon='sort').props('flat round aria-label="Sort hierarchy" aria-haspopup="menu"').mark('sidebar_sort')
                ctx.sort_button.disable()
                ctx.sort = 'Name'
                ctx.sort_checks = {}
                with ctx.sort_button, ui.menu():
                    for name in SORTS:
                        with ui.menu_item(on_click=lambda name=name: ctx.set_sort(name)):
                            with ui.row().classes('items-center no-wrap gap-2'):
                                ctx.sort_checks[name] = ui.icon('check').classes('invisible' if name != 'Name' else '')
                                ui.label(name)
                ctx.refresh_button = ui.button(icon='refresh').props('flat round aria-label="Refresh hierarchy"')
            ctx.alias_switch = ui.switch('Show aliases', value=False).props('dense').classes(
                'sidebar-show-aliases text-xs text-stone-600').mark('sidebar_show_aliases')
            ctx.alias_switch.disable()
            ctx.alias_switch.set_visibility(bool({'VMs', 'Workspaces'} & set(ctx.views)))
            ctx.domains_switch = ui.switch('Show all domains', value=False).props('dense').classes(
                'sidebar-show-domains text-xs text-stone-600').mark('sidebar_show_domains')
            ctx.domains_switch.disable()
            ctx.new_skill_button = ui.button('New skill', icon='add', on_click=lambda: protect(lambda: ctx.open_skill())).props('outline').classes('w-full')
            ctx.new_skill_button.set_visibility(False)
            ctx.search = ui.input('Search agents and domains').props('clearable').classes('w-full')
            with ui.scroll_area().classes('w-full flex-1 min-h-0'):
                ctx.tree = ui.tree(hierarchy_nodes(data, mode=ctx.views, show_aliases=ctx.alias_switch.value,
                                                show_all_domains=ctx.domains_switch.value)).props('dense selected-color=primary').classes('w-full').mark('hierarchy')
                ctx.tree.add_slot('default-header', '''<div class="row items-center no-wrap" style="min-width:0" :title="props.node.label">
                    <q-icon :name="props.node.icon" size="sm" class="q-mr-sm" />
                    <span class="ellipsis">{{ props.node.label }}</span>
                    <span v-if="props.node.state" role="img" :aria-label="'VM ' + props.node.state" :title="'VM ' + props.node.state"
                    class="q-ml-sm" :class="props.node.state.toLowerCase() === 'running' ? 'text-primary' : props.node.state.toLowerCase() === 'stopped' ? 'text-grey-6' : 'text-secondary'"
                    style="flex:none;font-size:11px">{{ props.node.state.toLowerCase() === 'running' ? '%s' : props.node.state.toLowerCase() === 'stopped' ? '%s' : '%s' }}</span>
                    <span v-if="props.node.attention" role="img" class="q-ml-sm text-secondary text-weight-bold" style="flex:none"
                    :title="props.node.attention === 'blocked' ? 'Blocked or paused conversation' : 'Unread conversation output'"
                    :aria-label="props.node.attention === 'blocked' ? 'Blocked or paused conversation' : 'Unread conversation output'"
                    >{{ props.node.attention === 'blocked' ? '%s' : '%s' }}</span></div>''' % (
                    *(glyph for glyph, _ in VM_MARKERS), MARKERS['blocked'][0], MARKERS['unread'][0]))
            with ui.row().classes('sidebar-legend w-full gap-x-3 gap-y-0 text-xs text-stone-600').props(
                    'role=note aria-label="Marker legend"').mark('marker_legend'):
                for glyph, label in MARKERS.values():
                    ui.html(f'<span aria-hidden="true">{glyph}</span> {label}', sanitize=False)
                with ui.row().classes('gap-x-3 gap-y-0') as ctx.vm_legend:
                    for glyph, label in VM_MARKERS:
                        ui.html(f'<span aria-hidden="true">{glyph}</span> {label}', sanitize=False)
            ctx.vm_legend.set_visibility(False)
            build_resources(ctx)
            ctx.status = ui.label(str(data.get('status', 'CloudStack connected'))).classes('text-xs text-stone-600')
            if identity.get('type') == 1:
                ctx.dashboard_link('dashboard-mobile w-full text-primary')
            with ui.button('Settings', icon='settings').props('outline aria-haspopup="menu"').classes('w-full').mark('settings_button'):
                with ui.menu().classes('bg-white p-2 min-w-[200px]').mark('settings_menu') as ctx.settings_menu:
                    with ui.column().classes('gap-1 p-0 w-full'):
                        ctx.autoscroll = ui.switch('Chat autoscroll',
                            value=not ctx.autoscroll_setting or ctx.autoscroll_setting['value'] != 'false',
                            on_change=lambda: protect(ctx.save_autoscroll)).mark('chat_autoscroll')
                        ctx.queue_messages = ui.switch('Queue messages while agent works',
                            value=not ctx.queue_setting or ctx.queue_setting['value'] != 'false',
                            on_change=lambda: protect(ctx.save_queue_messages)).mark('queue_messages')
                        with ui.row().classes('items-center no-wrap gap-2 px-3 py-1'):
                            ui.icon('contrast').classes('text-xl')
                            ui.label('Theme')
                            ctx.theme = ui.toggle(['System', 'Light', 'Dark'], value='System').props('dense no-caps').mark('theme_choice')
                        ctx.notifications = ui.switch('Desktop notifications').mark('desktop_notifications')
                        ctx.push_device = None
                        if identity.get('type') == 1:
                            ctx.push = ui.switch('Push notifications on this device').mark('push_notifications').on(
                                'update:model-value', js_handler=PUSH_CLICK_JS)
                            ui.label('When an agent needs your decision, even with the hub closed. iPhone and iPad: first '
                                     'add this page to the Home Screen.').classes('text-xs text-stone-600 max-w-[260px] px-3')
                        if identity.get('type') == 1:
                            ctx.providers_button = ui.button('Model providers', icon='settings').props('flat no-caps align=left').classes('w-full')
                            ctx.platform_button = ui.button('Platform settings', icon='admin_panel_settings').props('flat no-caps align=left').classes('w-full')
                        else:
                            ctx.providers_button = None
                            ctx.platform_button = None
                        ui.html('<form method="post" action="/auth/logout" class="w-full" onsubmit="window.socket?.disconnect()"><input type="hidden" name="csrf" value="'
                                + html.escape(identity['csrf'], quote=True)
                                + '"><button type="submit" class="w-full text-left px-3 py-2 rounded hover:bg-stone-100">Sign out</button></form>',
                                sanitize=False)


def setup_sidebar(ctx):
    actor, agents, identity, protect, service, state = ctx.actor, ctx.agents, ctx.identity, ctx.protect, ctx.service, ctx.state

    saved = {'expanded': None}  # None until the owner first toggles a node: then today's default applies
    clock = {'ok': time.monotonic(), 'failed': False}

    def build_nodes(data):
        activity = state.get('activity') or {}
        nodes = hierarchy_nodes(data, mode=ctx.views, show_aliases=ctx.alias_switch.value,
                                show_all_domains=ctx.domains_switch.value, sort=ctx.sort, activity=activity)
        mark_attention(nodes, {agent: row['attention'] for agent, row in activity.items() if row['attention']})
        return nodes

    def apply_expansion():
        if ctx.search.value:
            ctx.tree.expand()  # a filter shows every match; the saved set returns when it clears
        elif saved['expanded'] is None:
            ctx.tree.expand() if set(ctx.views) & {'VMs', 'Workspaces', 'Skills'} else ctx.tree.collapse()
        else:
            ctx.tree.props['expanded'] = list(saved['expanded'])

    def prune_expansion(data):
        if saved['expanded'] is not None:
            valid = {'agent:' + a['id'] for a in data.get('agents', [])} | {'domain:' + d['id'] for d in data.get('domains', [])}
            saved['expanded'] = [key for key in saved['expanded'] if key in valid]

    def save_sidebar():
        value = {'view': ctx.views, 'aliases': ctx.alias_switch.value,
                 'all_domains': ctx.domains_switch.value, 'sort': ctx.sort}
        if saved['expanded'] is not None:
            value['expanded'] = saved['expanded']
        ui.run_javascript(f'try {{ localStorage.setItem({sidebar_key}, ' + json.dumps(json.dumps(value)) + ') } catch (_) {}')

    def sync_view_controls():
        vms = bool({'VMs', 'Workspaces'} & set(ctx.views))
        ctx.alias_switch.set_visibility(vms)
        ctx.vm_legend.set_visibility(vms)
        ctx.new_skill_button.set_visibility('Skills' in ctx.views)

    def show_views(views):
        ctx.views[:] = views
        for name, button in ctx.view_buttons.items():
            button.props(f'aria-pressed={str(name in views).lower()}')

    def toggle_view(name):
        views = [view for view in SIDEBAR_VIEWS if (view in ctx.views) != (view == name)]
        if views:  # the last shown view stays
            show_views(views)
            update_sidebar_view()

    def update_sidebar_view():
        sync_view_controls()
        save_sidebar()
        show_tree()

    def show_tree():
        ctx.tree.props['nodes'] = build_nodes(state.get('data', {}))
        apply_expansion()
        ctx.tree.update()

    def sync_tree_activity(attention, changed_activity=True):
        if ctx.sort in ('Recent activity', 'Attention first'):
            if changed_activity:
                nodes = build_nodes(state.get('data', {}))
                if nodes != ctx.tree.props['nodes']:
                    ctx.tree.props['nodes'] = nodes
                    apply_expansion()
                    ctx.tree.update()
        elif mark_attention(ctx.tree.props['nodes'], attention):
            ctx.tree.update()
    ctx.sync_tree_activity = sync_tree_activity

    def save_expanded(event):
        if not ctx.search.value:  # a filter expands everything: not the owner's choice
            saved['expanded'] = list(event.value)
            save_sidebar()

    def show_status():
        age = int(time.monotonic() - clock['ok'])
        ago = f'{age} s' if age < 60 else f'{age // 60} min'
        ctx.status.set_text(f'CloudStack unreachable · last ok {ago} ago' if clock['failed']
                            else f"{state.get('data', {}).get('status', 'CloudStack connected')} · updated {ago} ago")
        ctx.status.classes(add='text-secondary' if clock['failed'] else 'text-stone-600',
                           remove='text-stone-600' if clock['failed'] else 'text-secondary')

    async def refresh(renew=True):
        try:
            updated = await service.hierarchy(await actor(renew))
        except Exception:
            clock['failed'] = True
            show_status()
            raise
        state['data'] = updated
        agents.clear()
        agents.update({row['id']: row for row in updated.get('agents', [])})
        prune_expansion(updated)
        ctx.tree.props['nodes'] = build_nodes(updated)
        apply_expansion()
        ctx.tree.update()
        clock.update(ok=time.monotonic(), failed=False)
        show_status()
    ctx.refresh = refresh

    async def auto_refresh():
        try:
            if not await ui.run_javascript('document.hidden'):
                await refresh(renew=False)  # background polling must not extend the session
        except Exception:
            pass  # the status line already shows an outage; the next tick retries

    show_status()
    ui.timer(5.0, show_status)
    ui.timer(60.0, auto_refresh)

    async def select_node(event):
        value = event.value
        if not value and (event.previous_value or '').startswith(('agent:', 'revoked:')):
            # Quasar unselects a re-clicked node: keep the agent highlighted and treat it as a re-selection.
            value = ctx.tree.props['selected'] = event.previous_value
            ctx.tree.update()
        if ctx.selection_lock.locked() or not value:
            return
        if 'Agents' not in ctx.views and not value.startswith(('vm:', 'skill:', 'revoked:')):
            return
        kind, identifier = value.split(':', 1)
        if kind in ('agent', 'revoked'):
            if identifier != state.get('requested_agent', state['agent']) or ctx.terminal_pane.visible:
                await ctx.show_agent(identifier)
            else:
                ctx.close_drawer()
        elif kind == 'domain':
            current = await actor()
            updated = await service.hierarchy(current)
            domain = next((d for d in updated.get('domains', []) if d['id'] == identifier), None)
            if domain is None:
                raise PermissionError('Domain unavailable')
            with ui.dialog() as domain_dialog, ui.card().classes('w-full max-w-xl'):
                ui.label(domain['name']).classes('text-2xl font-semibold')
                ui.label(domain.get('path', '')).classes('text-stone-600')
                ui.label('CloudStack domain: ' + identifier).classes('text-xs text-stone-500 break-all')
                async def choose_domain_agent(agent_id):
                    if not domain_dialog.is_deleted:
                        domain_dialog.close()
                    await ctx.show_agent(agent_id)
                for agent in updated.get('agents', []):
                    if agent['domain_id'] == identifier:
                        ui.button('Chat with ' + agent['name'],
                                  on_click=lambda _, aid=agent['id']: protect(lambda: choose_domain_agent(aid)))
                if not any(a['domain_id'] == identifier for a in updated.get('agents', [])):
                    allowed = await service.can_add_agent(current)
                    if domain_dialog.is_deleted:
                        return
                    with ui.row().classes('w-full items-center no-wrap') as add_row:
                        name = ui.input('Agent name', value=domain['name'][:64]).props('maxlength=64').classes('flex-1')
                        add_button = ui.button('Add agent here', icon='add', on_click=lambda: protect(add_agent)).props(
                            'outline' + ('' if allowed else ' disable')).mark('add_domain_agent')
                    if not allowed:
                        add_row.tooltip('Your CloudStack role cannot create accounts here')
                        name.disable()

                    async def add_agent():
                        add_button.disable()
                        try:
                            child = await service.add_domain_agent(await actor(), identifier, (name.value or '').strip())
                        finally:
                            if not domain_dialog.is_deleted:
                                add_button.enable()
                        if not domain_dialog.is_deleted:
                            domain_dialog.close()
                        await ctx.refresh()
                        await ctx.show_agent(child['id'])
                ui.button('Close', on_click=domain_dialog.close).props('flat')

            domain_dialog.on('hide', lambda: not domain_dialog.is_deleted and domain_dialog.delete())
            # Give the highlight back at once: Quasar unselects a selected node, so while a domain kept it until the page
            # heard of the closed dialog, a click on the same domain was lost.
            if ctx.tree.props.get('selected') == value:
                ctx.tree.props['selected'] = 'agent:' + state['agent'] if state.get('agent') and not state.get('current_vm') else None
                ctx.tree.update()
            ctx.close_drawer()
            domain_dialog.open()
        elif kind == 'vm':
            await ctx.show_vm(identifier)
        elif kind == 'skill':
            await ctx.open_skill(identifier)

    def filter_tree():
        ctx.tree.props['filter'] = ctx.search.value or ''
        apply_expansion()
        ctx.tree.update()

    async def open_dialog(dialog_fn):
        ctx.settings_menu.close()
        await dialog_fn()

    ctx.search.on_value_change(filter_tree)
    ctx.tree.on_select(lambda e: protect(lambda: select_node(e)))
    ctx.tree.on_expand(save_expanded)
    ctx.refresh_button.on_click(lambda: protect(ctx.refresh))
    def show_sort(name):
        ctx.sort = name
        for key, check in ctx.sort_checks.items():
            check.classes(remove='invisible') if key == name else check.classes(add='invisible')

    def set_sort(name):
        show_sort(name)
        update_sidebar_view()
    ctx.set_sort = set_sort
    sidebar_key = json.dumps('dirigentenstab.sidebar.' + str(identity.get('userid', '')))

    async def set_notifications(enabled):
        # Per browser: kept in localStorage, and only on once the browser grants permission.
        granted = await ui.run_javascript(
            'try { if (%s) { if (!window.Notification || await Notification.requestPermission() !== "granted") return false }'
            ' localStorage.setItem("dirigentenstab.notifications", %s); return true } catch (_) { return false }'
            % (json.dumps(enabled), json.dumps('1' if enabled else '0')))
        if enabled and not granted:
            ctx.notifications.set_value(False)

    ctx.set_notifications = set_notifications

    async def restore_notifications():
        try:
            if await ui.run_javascript('try { return localStorage.getItem("dirigentenstab.notifications") === "1" } catch (_) { return false }'):
                ctx.notifications.set_value(True)
        finally:
            ctx.notifications.on_value_change(lambda e: protect(lambda: ctx.set_notifications(e.value)))

    async def set_push(enabled):
        if not enabled:
            if ctx.push_device:
                push.unsubscribe(service, await actor(), ctx.push_device)
                ctx.push_device = None
            ui.run_javascript(PUSH_OFF_JS)
            return
        try:
            key = push.b64(push.public_point(push.vapid_key(service.store)))
            result = await ui.run_javascript(PUSH_ON_JS % json.dumps(key), timeout=120)  # the permission prompt waits
            if problem := result.get('problem'):
                raise ValueError(PUSH_PROBLEMS.get(problem, 'The browser could not switch on push notifications: ' + problem))
            ctx.push_device = await push.subscribe(service, await actor(), result)
        except Exception:
            ctx.push.set_value(False)
            raise

    async def restore_push():
        try:
            ctx.push_device = push.subscribed(service, identity, await ui.run_javascript(PUSH_STATE_JS, timeout=10))
            if ctx.push_device:
                ctx.push.set_value(True)
        finally:
            ctx.push.on_value_change(lambda e: protect(lambda: set_push(e.value)))

    async def restore_sidebar():
        try:
            settings = json.loads(await ui.run_javascript(
                f'try {{ return localStorage.getItem({sidebar_key}) }} catch (_) {{ return null }}') or '{}')
            raw_view = settings.get('view')
            view = ([x for x in raw_view if isinstance(x, str) and x in SIDEBAR_VIEWS]
                    if isinstance(raw_view, list) else [])
            if isinstance(settings.get('expanded'), list):
                saved['expanded'] = [k for k in settings['expanded'] if isinstance(k, str)]
                prune_expansion(state.get('data', {}))
            ctx.alias_switch.set_value(settings.get('aliases') is True)
            ctx.domains_switch.set_value(settings.get('all_domains') is True)
            if settings.get('sort') in SORTS:
                show_sort(settings['sort'])
            if view:
                show_views(view)
            sync_view_controls()
            show_tree()  # restoring must not rewrite the saved entry
        except (ValueError, TypeError, AttributeError):
            pass  # Corrupt or foreign value: keep defaults.
        finally:
            for name, button in ctx.view_buttons.items():
                button.on_click(lambda name=name: toggle_view(name))
            ctx.alias_switch.on_value_change(lambda _: update_sidebar_view())
            ctx.domains_switch.on_value_change(lambda _: update_sidebar_view())
            for button in ctx.view_buttons.values():
                button.enable()
            ctx.alias_switch.enable()
            ctx.domains_switch.enable()
            ctx.sort_button.enable()

    dark = ui.dark_mode(None)

    async def restore_theme():
        saved = await ui.run_javascript('try { return localStorage.getItem("dirigentenstab.theme") } catch (_) { return null }')
        ctx.theme.set_value(saved if saved in ctx.theme.options else 'System')
        ctx.theme.on_value_change(lambda e: (setattr(dark, 'value', {'Light': False, 'Dark': True}.get(e.value)), ui.run_javascript(
            f'try {{ localStorage.setItem("dirigentenstab.theme", {json.dumps(e.value)}) }} catch (_) {{}}')))
        dark.value = {'Light': False, 'Dark': True}.get(ctx.theme.value)

    ui.timer(0.01, lambda: protect(restore_theme), once=True)
    ui.timer(0.01, lambda: protect(restore_sidebar), once=True)
    ui.timer(0.01, lambda: protect(restore_notifications), once=True)
    if identity.get('type') == 1:
        ui.timer(0.01, lambda: protect(restore_push), once=True)

    if ctx.providers_button is not None:
        ctx.providers_button.on_click(lambda: protect(lambda: open_dialog(ctx.provider_dialog)))

    if ctx.platform_button is not None:
        ctx.platform_button.on_click(lambda: protect(lambda: open_dialog(ctx.platform_dialog)))


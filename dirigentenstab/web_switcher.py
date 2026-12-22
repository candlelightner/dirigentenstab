from nicegui import ui

from .web_sidebar import agent_label

# Ctrl/Cmd+K clicks the header button, except while the xterm terminal or another modal dialog is open.
# Only .q-dialog--modal counts: a closing dialog stays in the DOM (without its card) while it fades out.
SWITCHER_JS = """<script>
    document.addEventListener('keydown', e => {
        if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === 'k' && !e.target.closest?.('.xterm')) {
            if ([...document.querySelectorAll('.q-dialog--modal')].some(d => !d.querySelector('.quick-switcher-card'))) return;
            e.preventDefault(); document.querySelector('.quick-switcher-button')?.click();
        }
    });
</script>"""


def setup_switcher(ctx):
    state, selected = ctx.state, {'index': 0}
    results, item_elements = [], []

    async def select_conversation(key):
        if not state.get('agent'):
            return
        if state.get('current_vm'):
            await ctx.open_conversation(state['agent'], key)
            return
        if state.get('terminal_agent'):
            ctx.leave_agent_terminal()
            ctx.sync_url()
        if ctx.history_select.value != key:
            ctx.history_select.set_value(key)
        elif state.get('conversation') != key:
            await ctx.open_conversation(state['agent'], key)

    def entries():
        for agent in state['data'].get('agents', []):
            yield 'smart_toy', agent_label(agent), 'Agent', lambda a=agent: ctx.show_agent(a['id'])
        if state['agent']:
            for key, title in ctx.history_select.options.items():
                yield 'chat', title, 'Conversation', lambda k=key: select_conversation(k)
        for vm in state['data'].get('vms', []):
            workspace = bool(vm.get('workspace'))
            name = vm.get('name') or vm['id']
            alias = vm.get('displayname')
            label = f'{alias} ({name})' if alias and alias != name else name
            yield ('terminal' if workspace else 'dns', label,
                   'Workspace' if workspace else 'VM', lambda v=vm: ctx.show_vm(v['id']))
        for skill in state['data'].get('skills', []):
            yield 'description', skill['name'], 'Skill', lambda s=skill: ctx.open_skill(s['id'])

    def render():
        raw = (field.value or '').strip()
        words = raw.lower().split()
        results[:] = [e for e in entries() if all(w in (e[1] + ' ' + e[2]).lower() for w in words)][:50]
        if raw:
            results.append(('search', f'Search messages for "{raw}" (all agents)', 'Messages',
                            lambda q=raw: ctx.search_messages(initial_query=q, all_agents=True)))
        selected['index'] = min(selected['index'], max(len(results) - 1, 0))
        items.clear()
        item_elements.clear()
        with items:
            for position, (icon, label, kind, action) in enumerate(results):
                active = position == selected['index']
                with ui.item(on_click=lambda _, a=action: choose(a)).props(
                        'clickable role="option"' + (' active aria-selected="true"' if active else ' aria-selected="false"')).classes('min-w-0') as item:
                    item_elements.append(item)
                    with ui.item_section().props('avatar'):
                        ui.icon(icon)
                    ui.item_section(label).classes('min-w-0 truncate')
                    ui.item_section(kind).props('side')
            if not results:
                ui.label('No matches').classes('p-3 text-stone-500')

    def move(step):
        if not item_elements:
            return
        prev = selected['index']
        nxt = (prev + step) % len(item_elements)
        selected['index'] = nxt
        if prev != nxt:
            item_elements[prev].props('aria-selected="false"', remove='active')
            item_elements[nxt].props('active aria-selected="true"')
        ui.run_javascript(f'getHtmlElement({item_elements[nxt].id})?.scrollIntoView({{block: "nearest"}})')

    def choose(action):
        dialog.close()
        return ctx.protect(action)

    def choose_selected():
        if results:
            return choose(results[selected['index']][3])

    with ui.dialog() as dialog, ui.card().classes('w-full max-w-xl gap-2 quick-switcher-card').mark('quick_switcher'):
        field = ui.input(placeholder='Jump to agent, conversation, VM or skill').props(
            'autofocus outlined dense clearable aria-label="Quick switcher"').classes('w-full')
        items = ui.list().props('separator role="listbox"').classes('w-full min-w-0')
    field.on_value_change(lambda: (selected.update(index=0), render()))
    field.on('keydown.down.prevent', lambda: move(1))
    field.on('keydown.up.prevent', lambda: move(-1))
    field.on('keydown.enter', choose_selected)

    def open_switcher():
        if dialog.value:
            dialog.close()
            return
        field.set_value('')
        selected['index'] = 0
        render()
        dialog.open()

    ctx.open_switcher = open_switcher
    ui.add_body_html(SWITCHER_JS)

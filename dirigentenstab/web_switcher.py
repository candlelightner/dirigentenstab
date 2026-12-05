from nicegui import ui

from .web_sidebar import agent_label

# Ctrl/Cmd+K clicks the header button, except while the xterm terminal has focus (it needs Ctrl keys).
SWITCHER_JS = """<script>
    document.addEventListener('keydown', e => {
        if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === 'k' && !e.target.closest?.('.xterm')) {
            e.preventDefault(); document.querySelector('.quick-switcher-button')?.click();
        }
    });
</script>"""


def setup_switcher(ctx):
    state, selected = ctx.state, {'index': 0}
    results = []

    async def select_conversation(key):
        ctx.history_select.set_value(key)

    def entries():
        for agent in state['data'].get('agents', []):
            yield 'smart_toy', agent_label(agent), 'Agent', lambda a=agent: ctx.show_agent(a['id'])
        if state['agent']:
            for key, title in ctx.history_select.options.items():
                yield 'chat', title, 'Conversation', lambda k=key: select_conversation(k)
        for vm in state['data'].get('vms', []):
            workspace = bool(vm.get('workspace'))
            yield ('terminal' if workspace else 'dns', vm.get('name') or vm['id'],
                   'Workspace' if workspace else 'VM', lambda v=vm: ctx.show_vm(v['id']))
        for skill in state['data'].get('skills', []):
            yield 'description', skill['name'], 'Skill', lambda s=skill: ctx.open_skill(s['id'])

    def render():
        words = (field.value or '').lower().split()
        results[:] = [e for e in entries() if all(w in (e[1] + ' ' + e[2]).lower() for w in words)][:50]
        selected['index'] = min(selected['index'], max(len(results) - 1, 0))
        items.clear()
        with items:
            for position, (icon, label, kind, action) in enumerate(results):
                with ui.item(on_click=lambda _, a=action: choose(a)).props(
                        'clickable' + (' active' if position == selected['index'] else '')).classes('min-w-0'):
                    with ui.item_section().props('avatar'):
                        ui.icon(icon)
                    ui.item_section(label).classes('min-w-0 truncate')
                    ui.item_section(kind).props('side')
            if not results:
                ui.label('No matches').classes('p-3 text-stone-500')

    def move(step):
        selected['index'] = (selected['index'] + step) % max(len(results), 1)
        render()

    def choose(action):
        dialog.close()
        return ctx.protect(action)

    def choose_selected():
        if results:
            return choose(results[selected['index']][3])

    with ui.dialog() as dialog, ui.card().classes('w-full max-w-xl gap-2').mark('quick_switcher'):
        field = ui.input(placeholder='Jump to agent, conversation, VM or skill').props(
            'autofocus outlined dense clearable aria-label="Quick switcher"').classes('w-full')
        items = ui.list().props('separator').classes('w-full min-w-0')
    field.on_value_change(lambda: (selected.update(index=0), render()))
    field.on('keydown.down.prevent', lambda: move(1))
    field.on('keydown.up.prevent', lambda: move(-1))
    field.on('keydown.enter', choose_selected)

    def open_switcher():
        field.set_value('')
        selected['index'] = 0
        render()
        dialog.open()

    ctx.open_switcher = open_switcher
    ui.add_body_html(SWITCHER_JS)

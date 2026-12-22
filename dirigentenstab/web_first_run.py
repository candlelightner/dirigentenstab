"""The short guide on the first screen while no agent has a model yet."""

from nicegui import ui

FIRST_VM_MESSAGE = ('Please create a small first VM for me: look up the available templates, offerings and networks, '
                    'propose a choice, and deploy it once I agree.')


def first_run(ctx):
    """Lead the administrator from the first sign-in to the first VM, using the existing dialogs and composer."""
    store = ctx.service.store

    def has_model():
        return bool(store.one('SELECT 1 FROM agents a JOIN providers p ON p.id=a.provider_id WHERE a.enabled=1'))
    if ctx.identity.get('type') != 1 or has_model():
        return

    def latest_run():
        return store.one('SELECT id FROM chat_runs ORDER BY created DESC LIMIT 1')
    before = latest_run()

    def current_step():
        if not has_model():
            return 1 if store.one('SELECT 1 FROM providers') else 0
        return 3 if latest_run() != before else 2

    def finish():
        timer.cancel()
        guide.delete()

    def ask_for_vm():
        ctx.prompt.set_value(FIRST_VM_MESSAGE)  # only a draft: the owner reads, changes and sends it
        ctx.prompt.run_method('focus')
        finish()

    steps = (
        ('Connect a model', 'Choose a preset, enter the key, pick a model and test it.',
         'Open model providers', lambda: ctx.protect(ctx.provider_dialog)),
        ('Give it to an agent', 'Select the provider and its model in the agent’s settings.',
         'Open agent settings', lambda: ctx.protect(ctx.configure_agent)),
        ('Send the first message', 'Write to the agent in the message field below.', None, None),
        ('Start a first VM (optional)', 'Ask the agent for it; you can edit the request before sending.',
         'Write the request', ask_for_vm),
    )

    @ui.refreshable
    def show(step):
        for number, (title, text, label, action) in enumerate(steps):
            with ui.row().classes('w-full items-center gap-2 no-wrap'):
                ui.icon('check_circle' if number < step else 'radio_button_checked' if number == step else 'radio_button_unchecked',
                        size='sm').classes('text-primary' if number <= step else 'text-stone-500')
                with ui.column().classes('flex-1 min-w-0 gap-0'):
                    ui.label(title).classes('font-semibold' if number == step else 'text-stone-600')
                    if number == step:
                        ui.label(text).classes('text-sm')
                        if label:
                            ui.button(label, on_click=action).props('no-caps').classes('mt-1')

    with ui.column().classes('w-full shrink-0 gap-1 border border-stone-300 rounded p-3').style('order:-1').mark('first_run') as guide:
        with ui.row().classes('w-full items-center justify-between no-wrap'):
            ui.label('Get started').classes('text-lg font-semibold')
            ui.button(icon='close', on_click=finish).props('flat round aria-label="Hide the guide"')
        shown = [current_step()]
        show(shown[0])

    def refresh():
        if (step := current_step()) != shown[0]:
            shown[0] = step
            show.refresh(step)
    timer = ui.timer(2.0, refresh)

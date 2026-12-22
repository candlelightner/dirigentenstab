import json
import posixpath
import stat
import time

import asyncssh
from nicegui import ui

from .files import MAX_UPLOAD, UPLOAD_LIMIT_TEXT, store_paste, store_upload
from .images import ACCEPT, MAX_IMAGE_BYTES
from .metrics import HISTORY_HOURS, Ttl, history_series, history_window, sparkline_points
from .web_sidebar import agent_label


KEYS = (('Esc', 'Escape', '\x1b'), ('Tab', 'Tab', '\t'), ('Ctrl', 'Control', None), ('Alt', 'Alt', None),
        ('←', 'Left arrow', 'D'), ('↑', 'Up arrow', 'A'), ('↓', 'Down arrow', 'B'), ('→', 'Right arrow', 'C'),
        ('|', 'Pipe', '|'), ('~', 'Tilde', '~'), ('/', 'Slash', '/'), ('-', 'Dash', '-'))
ARROWS = frozenset('←↑↓→')
RECONNECT_DELAYS = (1, 2, 4, 8, 16, 30, 30, 30)  # seconds, after a dropped connection
# What xterm.js sends on its own (mouse, focus, answers to queries): never the key an armed Ctrl or Alt waits for.
TERMINAL_REPORTS = ('\x1b[<', '\x1b[?', '\x1b[>', '\x1b[I', '\x1b[O', '\x1bP', '\x1b]')
MOUSE_OFF = '\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l'
ENDED = {'elsewhere': 'This terminal was opened elsewhere.',
         'withdrawn': 'A secret or shared login was withdrawn, so the session was ended.'}

# Browser side of both terminal kinds: the per-browser text size. Only for agent terminals (data-ds-agent): copying the
# lasting session's selection and scrolling it by touch.
TERMINAL_JS = """<script>(() => {
    const KEY = 'dirigentenstab.terminal_font_size';
    const isAgent = el => !!el.$el.closest('[data-ds-agent]');
    function prepare(el) {
        const term = el.terminal;
        let used = 0, y = null;
        for (const type of ['pointerup', 'keydown']) el.$el.addEventListener(type, () => used = Date.now(), true);
        // zellij copies a selection with OSC 52, which xterm.js ignores.
        term.parser.registerOscHandler(52, data => {
            if (!isAgent(el)) return false;
            const encoded = data.slice(data.indexOf(';') + 1);
            if (encoded === '?' || Date.now() - used > 5000) return true;  // never answer a read, no unprompted writes
            const failed = () => Quasar.Notify.create('Could not copy: hold Shift while selecting, then copy.');
            try {
                const text = new TextDecoder().decode(Uint8Array.from(atob(encoded), c => c.charCodeAt(0)));
                navigator.clipboard.writeText(text).catch(failed);
            } catch (_) { failed(); }
            return true;
        });
        // zellij holds the scrollback, so a swipe has to reach it as mouse wheel steps.
        const swipe = e => {
            if (y === null || e.touches.length !== 1 || !isAgent(el) || term.modes.mouseTrackingMode === 'none') return;
            const screen = term.element.querySelector('.xterm-screen');
            const step = 3 * screen.clientHeight / term.rows;  // zellij scrolls three lines per wheel step
            const touch = e.touches[0];
            for (let n = Math.trunc((touch.clientY - y) / step); n; n -= Math.sign(n)) {
                y += Math.sign(n) * step;
                screen.dispatchEvent(new WheelEvent('wheel', {deltaY: -Math.sign(n) * step, clientX: touch.clientX,
                                                              clientY: touch.clientY, bubbles: true, cancelable: true}));
            }
            e.preventDefault();
            e.stopPropagation();
        };
        el.$el.addEventListener('touchstart', e => {
            y = e.touches.length === 1 ? e.touches[0].clientY : null;
            // Listen on the touched node itself: a redraw detaches it, and its events then no longer bubble.
            const node = e.target;
            node.addEventListener('touchmove', swipe, {passive: false});
            for (const type of ['touchend', 'touchcancel'])
                node.addEventListener(type, () => node.removeEventListener('touchmove', swipe), {once: true});
        }, {capture: true, passive: true});
    }
    const resize = (el, size) => { if (size !== el.terminal.options.fontSize) { el.terminal.options.fontSize = size; el.fit(); } };
    window.dsTerminal = {
        setup(id) {
            const el = getElement(id);
            if (!el?.terminal) return;
            if (!el.dsReady) { el.dsReady = true; prepare(el); }
            let size = 0;
            try { size = Number(localStorage.getItem(KEY)); } catch (_) {}
            if (size) resize(el, size);
        },
        zoom(id, step) {
            const el = getElement(id), size = Math.min(32, Math.max(8, el.terminal.options.fontSize + step));
            try { localStorage.setItem(KEY, size); } catch (_) {}
            resize(el, size);
        },
    };
})();</script>"""


def modified(data, ctrl, alt):
    """Apply latched Ctrl/Alt to xterm input: a single typed character becomes its control code, Alt prefixes ESC."""
    if ctrl and len(data) == 1 and (data.isascii() and data.isalpha() or data in '@[\\]^_'):
        data = chr(ord(data.upper()) & 0x1f)
    return '\x1b' + data if alt and data else data


def arrow(final, ctrl, alt):
    mod = 1 + 2 * alt + 4 * ctrl
    return f'\x1b[1;{mod}{final}' if mod > 1 else f'\x1b[{final}'


def format_size(size):
    for unit in ('B', 'KiB', 'MiB'):
        if size < 1024:
            return f'{size} {unit}' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} GiB'


class Mods:
    """Ctrl/Alt key-bar state: off, armed (next key only) or locked (until tapped again)."""
    DOUBLE_TAP = 0.4

    def __init__(self):
        self.state = {'Ctrl': 'off', 'Alt': 'off'}
        self.tapped = {}

    def tap(self, label, now=None):
        now = time.monotonic() if now is None else now
        if self.state[label] == 'off':
            self.state[label], self.tapped[label] = 'armed', now
        elif self.state[label] == 'armed' and now - self.tapped[label] <= self.DOUBLE_TAP:
            self.state[label] = 'locked'
        else:
            self.state[label] = 'off'

    def release(self):
        """Release armed modifiers after a key; returns the labels that changed."""
        released = [label for label, st in self.state.items() if st == 'armed']
        for label in released:
            self.state[label] = 'off'
        return released

    def reset(self):
        changed = [label for label, st in self.state.items() if st != 'off']
        for label in changed:
            self.state[label] = 'off'
        return changed

    def active(self, label):
        return self.state[label] != 'off'


class TerminalSession:
    def __init__(self, user_id, vm_id, conn, chan, term, agent=False, on_end=None):
        self.user_id = user_id
        self.vm_id = vm_id
        self.conn = conn
        self.chan = chan
        self.term = term
        self.agent, self.on_end = agent, on_end  # an agent terminal's vm_id is the agent id
        self._closed = False

    @property
    def closed(self):
        return self._closed

    def end(self, reason):
        """Close because of something that happened outside this browser tab, and tell it (see ENDED)."""
        self.close()
        if self.on_end:
            self.on_end(reason)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self.chan and not self.chan.is_closing():
                self.chan.close()
        except Exception:
            pass
        try:
            if self.conn and not self.conn.is_closing():
                self.conn.close()
        except Exception:
            pass


class XtermSSHSession(asyncssh.SSHClientSession):
    exited = False  # the remote program ended; a channel that closes without this lost its connection

    def __init__(self, term, on_disconnect):
        self.term = term
        self.chan = None
        self.on_disconnect = on_disconnect

    def connection_made(self, chan):
        self.chan = chan

    def data_received(self, data, datatype):
        self.term.write(data)

    def exit_status_received(self, status):
        self.exited = True

    def exit_signal_received(self, signal, core_dumped, msg, lang):
        self.exited = True

    def connection_lost(self, exc):
        self.on_disconnect(str(exc) if exc else None)


def build_vm_view(ctx):
    protect = ctx.protect

    with ui.card().classes('terminal-pane flex-1 w-full min-h-0 min-w-0 p-2 gap-2 flex flex-col').mark('terminal_pane') as ctx.terminal_pane:
        ctx.terminal_pane.set_visibility(False)
        with ui.row().classes('terminal-controls w-full items-center justify-between gap-2'):
            with ui.row().classes('items-center gap-2 no-wrap min-w-0'):
                ctx.terminal_mode = ui.toggle({'ssh': 'SSH', 'console': 'Console', 'files': 'Files'}, value='ssh').props(
                    'dense no-caps aria-label="Connection type"').mark('terminal_mode')
                ctx.terminal_status = ui.label('').classes('text-xs text-stone-600 truncate').mark('terminal_status').props('role=status')
                ctx.console_status = ui.label('').classes('text-xs text-stone-600 truncate').mark('console_status').props('role=status')
                ctx.console_status.set_visibility(False)
            with ui.row().classes('items-center gap-1 no-wrap'):
                with ui.button(icon='format_size').props('flat round dense aria-label="Terminal text size"').mark('terminal_font') as ctx.font_btn:
                    with ui.menu(), ui.row().classes('items-center gap-1 px-2 no-wrap'):
                        ctx.font_smaller = ui.button(icon='remove').props('flat round dense aria-label="Smaller terminal text"')
                        ctx.font_larger = ui.button(icon='add').props('flat round dense aria-label="Larger terminal text"')
                ctx.upload_image_btn = ui.button(icon='image').props('flat round dense aria-label="Upload image"').mark('terminal_upload_image')
                ctx.popout_btn = ui.button(icon='open_in_new', on_click=lambda: protect(ctx.popout_console)).props(
                    'flat round dense aria-label="Open console in new tab"').mark('console_popout')
                ctx.popout_btn.set_visibility(False)
                ctx.reconnect_btn = ui.button(icon='refresh', on_click=lambda: protect(ctx.reconnect_terminal)).props('flat round dense aria-label="Reconnect"').mark('terminal_reconnect')
                ctx.disconnect_btn = ui.button(icon='power_settings_new', on_click=lambda: protect(ctx.disconnect_terminal)).props('flat round dense aria-label="Disconnect"').mark('terminal_disconnect')
                ui.button(icon='close', on_click=lambda: protect(ctx.close_terminal_view)).props('flat round dense aria-label="Close terminal"').mark('terminal_close')
        ctx.terminal_error = ui.label('').classes('text-xs text-red-600 whitespace-normal break-words').props('role=alert').mark('terminal_error')
        ctx.terminal_error.set_visibility(False)
        with ui.row().classes('w-full items-center gap-2 no-wrap') as ctx.terminal_ended:
            ctx.terminal_ended_text = ui.label('').classes('text-sm flex-1 min-w-0').mark('terminal_ended')
            ui.button('Reconnect', on_click=lambda: protect(ctx.reconnect_terminal)).props('outline dense no-caps').mark('terminal_take_back')
        ctx.terminal_ended.set_visibility(False)
        with ui.row().classes('key-bar w-full items-center gap-1 no-wrap') as ctx.key_bar:
            ctx.key_buttons = {}
            for label, name, _ in KEYS:
                button = ctx.key_buttons[label] = ui.button(label, on_click=lambda _, key=label: ctx.press_key(key)).props(
                    f'flat dense no-caps aria-label="{name}"' + (' aria-pressed=false' if label in {'Ctrl', 'Alt'} else '')).mark(
                    'key_' + name.split()[0].lower())
                button.on('mousedown', js_handler='(e) => e.preventDefault()')  # keep xterm focused so the soft keyboard stays up
        ctx.terminal_image_upload = ui.upload(multiple=True, auto_upload=True, max_file_size=MAX_IMAGE_BYTES,
                                              on_multi_upload=lambda e: protect(lambda: ctx.paste_images(e.files)),
                                              on_rejected=lambda: ui.notify('Image too large (limit 5 MiB)', type='negative'),
                                              ).props(f'accept="{ACCEPT}"').classes('hidden')
        ctx.terminal_image_upload.on('failed', lambda: ui.notify('Image upload failed', type='negative'))
        ctx.upload_image_btn.on('click', js_handler=f'() => dsImages.pick({ctx.terminal_image_upload.id})')
        with ui.element('div').classes('terminal-container w-full flex-1 min-h-0 min-w-0 bg-black rounded overflow-hidden').props(
                f'data-ds-upload={ctx.terminal_image_upload.id}').mark('terminal_container') as ctx.terminal_container:
            ctx.term = ui.xterm(options={'cursorBlink': True, 'theme': {'background': '#000000'}}).classes('w-full h-full').mark('xterm')
        ui.add_body_html(TERMINAL_JS)
        for button, step in ((ctx.font_smaller, -1), (ctx.font_larger, 1)):
            button.on('click', js_handler=f'() => dsTerminal.zoom({ctx.term.id}, {step})')
        ctx.console_frame = ui.element('iframe').classes('console-frame bg-black rounded').props(
            'title="VM console" src="about:blank" allow="clipboard-read; clipboard-write"').mark('console_frame')
        ctx.console_frame.set_visibility(False)
        # noVNC (same-origin iframe) drops its `noVNC_connected` class on disconnect; tell the server.
        ui.add_body_html("""<script>(() => { const frame = () => document.querySelector('iframe.console-frame');
                    document.addEventListener('load', e => { if (e.target !== frame()) return;
                        const f = e.target, root = f.contentDocument?.documentElement; let seen = root?.classList.contains('noVNC_connected');
                        if (root) new MutationObserver(() => { const up = root.classList.contains('noVNC_connected');
                            if (up) seen = true; else if (seen) { seen = false; f.dispatchEvent(new Event('consoledisconnect')); }
                        }).observe(root, {attributes: true, attributeFilter: ['class']}); }, true); })();</script>""")
        # Keep the terminal fitted to the visible area while the mobile keyboard is open.
        ui.add_body_html(f"""<script>(() => {{ let t; const refit = () => {{ clearTimeout(t); t = setTimeout(() => {{
                    const box = document.querySelector('.terminal-container'); if (!box?.offsetParent) return;
                    box.scrollIntoView({{block: 'nearest'}}); try {{ getElement({ctx.term.id}).fit(); }} catch (_) {{}} }}, 150); }};
                    window.visualViewport?.addEventListener('resize', refit); window.visualViewport?.addEventListener('scroll', refit);
                    window.addEventListener('resize', refit); }})();</script>""")
        with ui.column().classes('files-pane w-full flex-1 min-h-0 min-w-0 gap-1 no-wrap') as ctx.files_pane:
            with ui.row().classes('w-full items-center gap-1 no-wrap'):
                ctx.files_up = ui.button(icon='arrow_upward', on_click=lambda: protect(lambda: ctx.list_dir(posixpath.dirname(ctx.files_dir)))).props(
                    'flat round dense aria-label="Parent directory"').mark('files_up')
                ctx.files_path = ui.input().props('dense outlined aria-label="Path"').classes('flex-1 min-w-0').mark('files_path')
                ctx.files_path.on('keydown.enter', lambda: protect(lambda: ctx.list_dir(ctx.files_path.value)))
            ctx.files_list = ui.list().props('dense separator').classes('w-full flex-1 min-h-0 overflow-auto').mark('files_list')
            ctx.files_upload = ui.upload(label='Upload to this folder', multiple=True, auto_upload=True, max_file_size=MAX_UPLOAD,
                                     on_multi_upload=lambda e: protect(lambda: ctx.upload_files(e.files)),
                                     on_rejected=lambda: ui.notify(f'File too large (limit {UPLOAD_LIMIT_TEXT} per file)', type='negative'),
                                     ).props('flat bordered dense').classes('w-full max-w-full').mark('files_upload')
            ctx.files_upload.on('failed', lambda: ui.notify('Upload failed', type='negative'))
        ctx.files_pane.set_visibility(False)


def setup_vm(ctx):
    actor, client, console_proxy, protect, service, state, vm_files = ctx.actor, ctx.client, ctx.console_proxy, ctx.protect, ctx.service, ctx.state, ctx.vm_files

    active_session = None
    ssh_request = 0
    files_conn = files_sftp = None
    retry_timer = None
    dropped = None  # the terminal that was open when the browser lost the hub
    ctx.files_dir = '.'
    mods = Mods()

    def show_mod(label):
        st = mods.state[label]
        button = ctx.key_buttons[label]
        button.props(f'aria-pressed={str(st != "off").lower()} data-locked={str(st == "locked").lower()}')
        button.classes(add='bg-primary text-white') if st != 'off' else button.classes(remove='bg-primary text-white')
        button.classes(add='underline') if st == 'locked' else button.classes(remove='underline')

    def reset_mods():
        changed = mods.reset()
        if not client.is_deleted:
            for label in changed:
                show_mod(label)

    def close_active_terminal():
        nonlocal active_session, ssh_request, files_conn, files_sftp, retry_timer
        ssh_request += 1
        reset_mods()
        if retry_timer:
            retry_timer.cancel()
            retry_timer = None
        if files_conn:
            files_conn.close()
            files_conn = files_sftp = None
        if active_session:
            if hasattr(service, 'unregister_terminal_session'):
                service.unregister_terminal_session(active_session)
            active_session.close()
            active_session = None
    ctx.close_active_terminal = close_active_terminal

    def terminal_target():
        return state.get('terminal_agent') or state.get('current_vm')

    def open_elsewhere(agent_id):
        return any(s.agent and s.vm_id == agent_id and not (s.chan and s.chan.is_closing())
                   for s in service._terminal_sessions.values())

    def show_ended(reason):
        ctx.term.write(MOUSE_OFF)
        ctx.terminal_status.set_text('Opened elsewhere' if reason == 'elsewhere' else 'Session ended')
        ctx.terminal_ended_text.set_text(ENDED[reason])
        ctx.terminal_ended.set_visibility(True)
        ctx.disconnect_btn.disable()
        ctx.reconnect_btn.enable()
        # A later reload of this tab must not take the terminal back on its own.
        client.run_javascript("const u = new URL(location.href); u.searchParams.delete('view');"
                              " history.replaceState(history.state, '', u)")

    def schedule_reconnect(target, attempt):
        nonlocal retry_timer
        if attempt >= len(RECONNECT_DELAYS):
            return
        delay = RECONNECT_DELAYS[attempt]
        ctx.terminal_status.set_text(f'Connection lost · reconnecting in {delay} s')
        ctx.disconnect_btn.enable()  # gives up the retries

        async def retry():
            nonlocal retry_timer
            retry_timer = None
            if terminal_target() == target:
                name = agent_label(ctx.agents.get(target, {'name': 'agent'})) if state.get('terminal_agent') else vm_name(target)
                await connect_vm(target, name, auto=True, attempt=attempt + 1)

        with ctx.terminal_pane:
            retry_timer = ui.timer(delay, retry, once=True)

    def browser_dropped():
        nonlocal dropped
        chan = active_session and active_session.chan
        if retry_timer or (active_session and not (chan and chan.is_closing())):
            dropped = terminal_target()
        ctx.close_active_terminal()

    def browser_back():
        nonlocal dropped
        target, dropped = dropped, None
        if target and target == terminal_target():
            schedule_reconnect(target, 0)

    client.on_disconnect(browser_dropped)
    client.on_connect(browser_back)

    async def connect_vm(vm_id, vm_name=None, auto=False, attempt=0):
        ctx.close_active_terminal()
        ctx.terminal_ended.set_visibility(False)
        request = ssh_request
        agent = bool(state.get('terminal_agent'))
        if agent and auto and open_elsewhere(vm_id):  # only the user's own click takes a session over
            show_ended('elsewhere')
            return
        ctx.terminal_error.set_text('')
        ctx.terminal_error.set_visibility(False)
        ctx.reconnect_btn.disable()
        ctx.disconnect_btn.disable()
        ctx.terminal_status.set_text(f'Connecting to {vm_name or vm_id}…')
        # An automatic VM reconnect keeps what the lost shell printed; zellij repaints an agent terminal anyway.
        ctx.term.write(f'\x1b[?1049l\x1b[!p{MOUSE_OFF}\r\n' if auto and not agent else '\x1bc')
        if agent:
            ctx.terminal_container.props('data-ds-agent')
        else:
            ctx.terminal_container.props(remove='data-ds-agent')
        client.run_javascript(f'dsTerminal.setup({ctx.term.id})')
        notice = []
        try:
            current = await actor()
            if state.get('terminal_agent'):
                def progress(text):  # a skipped-secret notice must outlive the later "Connected" status
                    ctx.terminal_status.set_text(text)
                    notice[:] = [*notice, text] if text.startswith(('Not exported', 'MCP tunnel', 'New session')) else notice
                conn, command = await service.open_agent_shell(current, vm_id, progress)
                vm = {'name': vm_name}
            else:
                conn, vm = await service.open_vm_terminal_connection(current, vm_id)
                command = None
            if request != ssh_request or terminal_target() != vm_id:
                conn.close()
                return

            def ended(reason):
                if request == ssh_request and not client.is_deleted:
                    ctx.close_active_terminal()
                    show_ended(reason)

            session = TerminalSession(current['userid'], vm_id, conn, None, ctx.term, agent=agent, on_end=ended)
            if agent:
                if auto and open_elsewhere(vm_id):
                    conn.close()
                    show_ended('elsewhere')
                    return
                service.close_agent_terminal_sessions(vm_id, 'elsewhere')  # the newest view takes over
            if hasattr(service, 'register_terminal_session'):
                service.register_terminal_session(session)
            nonlocal active_session
            active_session = session

            remote = []

            def shell_session():
                remote.append(XtermSSHSession(ctx.term, on_disconnect))
                return remote[-1]

            def on_disconnect(error_msg=None):
                if request != ssh_request:
                    return
                lost = not session.closed and not remote[-1].exited
                ctx.terminal_status.set_text('Disconnected' + (f': {error_msg}' if error_msg else ''))
                ctx.reconnect_btn.enable()
                ctx.disconnect_btn.disable()
                if error_msg:
                    ctx.terminal_error.set_text(error_msg)
                    ctx.terminal_error.set_visibility(True)
                if lost:
                    ctx.term.write(MOUSE_OFF)
                    schedule_reconnect(vm_id, 0)

            cols = await ctx.term.get_columns() or 80
            rows = await ctx.term.get_rows() or 24
            chan, ssh_session = await conn.create_session(
                shell_session,
                term_type='xterm-256color',
                term_size=(cols, rows),
                encoding=None,
                command=command,
            )
            if request != ssh_request:
                chan.close()
                conn.close()
                return
            session.chan = chan
            ssh_session.chan = chan
            ctx.terminal_status.set_text(' · '.join([f"Connected: {vm.get('name', vm_id)}", *notice]))
            ctx.disconnect_btn.enable()
            ctx.reconnect_btn.enable()
            await ctx.term.fit()
        except Exception as exc:
            if request != ssh_request:
                return
            ctx.close_active_terminal()
            error_msg = str(exc)
            ctx.terminal_status.set_text('Disconnected: ' + error_msg[:60])
            ctx.terminal_error.set_text(error_msg)
            ctx.terminal_error.set_visibility(True)
            ctx.term.writeln(f'\r\n\x1b[31mConnection failed: {error_msg}\x1b[0m\r\n')
            ctx.reconnect_btn.enable()
            ctx.disconnect_btn.disable()
            if auto and not isinstance(exc, PermissionError):
                schedule_reconnect(vm_id, attempt)

    def send_input(data):
        if active_session and active_session.chan and not active_session.chan.is_closing():
            try:
                active_session.chan.write(data.encode('utf-8') if isinstance(data, str) else data)
            except Exception:
                pass

    def handle_term_data(e):
        data = getattr(e, 'data', None)
        if data is None:
            data = getattr(e, 'args', '')
        report = state.get('terminal_agent') and isinstance(data, str) and len(data) > 2 and data.startswith(TERMINAL_REPORTS)
        if isinstance(data, str) and not report:
            data = modified(data, mods.active('Ctrl'), mods.active('Alt'))
            release_mods()
        send_input(data)

    def release_mods():
        for label in mods.release():
            show_mod(label)

    def press_key(label):
        if label in mods.state:  # tap arms for one key, double tap locks, tap again unlocks
            mods.tap(label)
            show_mod(label)
            return
        data = next(data for key, _, data in KEYS if key == label)
        ctrl, alt = mods.active('Ctrl'), mods.active('Alt')
        send_input(arrow(data, ctrl, alt) if label in ARROWS else modified(data, ctrl, alt))
        release_mods()
    ctx.press_key = press_key

    def handle_term_resize(e):
        cols = getattr(e, 'cols', None) or (e.args.get('cols') if hasattr(e, 'args') and isinstance(e.args, dict) else None)
        rows = getattr(e, 'rows', None) or (e.args.get('rows') if hasattr(e, 'args') and isinstance(e.args, dict) else None)
        if active_session and active_session.chan and not active_session.chan.is_closing() and cols and rows:
            try:
                active_session.chan.change_terminal_size(cols, rows)
            except Exception:
                pass

    ctx.term.on_data(handle_term_data)
    ctx.term.on_resize(handle_term_resize)
    ctx.terminal_mode.on_value_change(lambda e: protect(lambda: switch_terminal_mode(e.value)))

    def find_vm(vm_id):
        return next((v for v in state.get('data', {}).get('vms', []) if v['id'] == vm_id), {})

    def vm_name(vm_id):
        vm = find_vm(vm_id)
        return vm.get('displayname') or vm.get('name') or vm_id

    console_request = 0

    def set_console_src(url='about:blank'):
        nonlocal console_request
        console_request += 1
        ctx.console_frame.props['src'] = url
        ctx.console_frame.update()
    ctx.set_console_src = set_console_src

    def chat_visible(shown):
        for element in (ctx.history_select, ctx.new_button, ctx.run_details_button, ctx.conversation_card):
            element.set_visibility(shown)

    def leave_agent_terminal():
        ctx.close_active_terminal()
        ctx.terminal_ended.set_visibility(False)
        state['terminal_agent'] = None
        ctx.terminal_pane.set_visibility(False)
        chat_visible(True)
        ctx.view_toggle.set_value('chat')
    ctx.leave_agent_terminal = leave_agent_terminal

    async def show_agent_terminal(agent_id, restored=False):
        ctx.close_active_terminal()
        ctx.set_console_src()
        state['terminal_agent'] = agent_id
        chat_visible(False)
        for element in (ctx.terminal_mode, ctx.console_status, ctx.console_frame, ctx.popout_btn, ctx.files_pane):
            element.set_visibility(False)
        for element in (ctx.terminal_status, ctx.terminal_container, ctx.key_bar, ctx.terminal_pane, ctx.upload_image_btn, ctx.font_btn):
            element.set_visibility(True)
        ctx.terminal_error.set_visibility(False)
        ctx.reconnect_btn.enable()
        ctx.disconnect_btn.disable()
        ctx.sync_url()
        await ctx.term.fit()
        # Following a link or bookmark opens the terminal; a reload (a phone waking up, a restarted hub) must not take a
        # session that is in use somewhere else.
        reload = restored and await client.run_javascript("return performance.getEntriesByType('navigation')[0]?.type") != 'navigate'
        await connect_vm(agent_id, agent_label(ctx.agents.get(agent_id, {'name': agent_id})), auto=reload)

    ctx.show_agent_terminal = show_agent_terminal

    async def set_agent_view(value):
        if value == 'terminal' and state.get('agent') and state.get('terminal_agent') != state['agent']:
            await show_agent_terminal(state['agent'])
        elif value == 'chat' and state.get('terminal_agent'):
            leave_agent_terminal()
            ctx.sync_url()
    ctx.view_toggle.on_value_change(lambda e: protect(lambda: set_agent_view(e.value)))

    async def refresh_shell_toggle():
        try:
            host = bool(await service.agent_shell_host())
        except ValueError:  # ambiguous tags: the open attempt reports it
            host = True
        ctx.view_toggle.set_visibility(host and not state.get('current_vm') and not state.get('revoked') and bool(state.get('agent')))
        if not host and state.get('terminal_agent'):
            leave_agent_terminal()
            ctx.sync_url()
    ctx.refresh_shell_toggle = refresh_shell_toggle

    usage_cache = Ttl()

    async def show_usage(vm_id, holder):
        """CPU/memory/network sparklines from CloudStack's usage history; hidden when the API is missing, forbidden or empty."""
        async def fetch():
            return await ctx.service.human_call(await ctx.actor(False), 'listVirtualMachinesUsageHistory', {'id': vm_id, **history_window()})
        series = history_series(await usage_cache.get(vm_id, fetch))
        if client.is_deleted or holder.is_deleted or state.get('current_vm') != vm_id:
            return
        holder.clear()
        with holder:
            for key, label, top in (('cpu', 'CPU', 100), ('memory', 'Memory', 100), ('network', 'Network', None)):
                if key in series:
                    last = series[key][-1]
                    with ui.row().classes('w-full items-center gap-2 no-wrap').mark('vm_sparkline_' + key):
                        ui.label(label).classes('text-xs text-stone-600').style('width:4.5rem')
                        ui.html(f'<svg viewBox="0 0 120 24" width="120" height="24" role="img" aria-label="{label} last {HISTORY_HOURS} hours">'
                                f'<polyline fill="none" stroke="var(--q-primary)" stroke-width="1.5" points="{sparkline_points(series[key], top=top)}"/></svg>')
                        ui.label(f'{last:.0f} %' if top else f'{last:.0f} KB').classes('text-xs')
            if series:
                ui.label(f'Last {HISTORY_HOURS} h, from CloudStack').classes('text-xs text-stone-500')

    async def show_vm(vm_id, mode='ssh'):
        mode = mode if mode in {'ssh', 'console', 'files'} else 'ssh'
        leave_agent_terminal()
        ctx.terminal_mode.set_visibility(True)
        name = vm_name(vm_id)
        state['current_vm'] = vm_id
        ctx.set_console_src()
        ctx.agent_heading.set_text(f"VM: {name}")
        ctx.agent_heading.enable()
        ctx.details_menu.close()
        ctx.details.clear()
        vm = find_vm(vm_id)
        owner = next((a for a in state['data'].get('agents', []) if a['id'] == vm.get('owner_agent')), None)
        with ctx.details:
            with ui.row().classes('w-full min-w-0 items-center gap-3'):
                ui.label(name).classes('text-xl font-semibold break-words')
                ui.space()
                ui.button(icon='close', on_click=ctx.details_menu.close).props('flat round aria-label="Close VM details"')
            for key, value in (('Display name', vm.get('displayname')), ('Name', vm.get('name')), ('VM ID', vm_id),
                               ('Owner agent', owner and agent_label(owner))):
                if value:
                    ui.label(f'{key}: {value}').classes('text-sm text-stone-600 break-words')
            usage = ui.column().classes('w-full gap-1')
            ui.timer(0.01, lambda: show_usage(vm_id, usage), once=True)
            ui.timer(60.0, lambda: show_usage(vm_id, usage))
        ctx.conversation_controls.set_visibility(False)
        ctx.conversation_card.set_visibility(False)
        ctx.terminal_pane.set_visibility(True)
        ctx.close_drawer()
        if ctx.terminal_mode.value == mode:
            await switch_terminal_mode(mode)
        else:
            ctx.terminal_mode.set_value(mode)
    ctx.show_vm = show_vm

    async def connect_console(*, popout=False):
        ctx.set_console_src()
        request = console_request
        vm_id = state.get('current_vm')
        if not vm_id:
            return
        ctx.console_status.set_text(f'Opening console: {vm_name(vm_id)}…')
        ctx.terminal_error.set_visibility(False)
        ctx.disconnect_btn.disable()
        try:
            url = await console_proxy.open(await actor(), vm_id)
        except Exception as exc:
            if request == console_request:
                ctx.console_status.set_text('Console unavailable')
                ctx.terminal_error.set_text(str(exc))
                ctx.terminal_error.set_visibility(True)
                ctx.disconnect_btn.disable()
            return
        if request != console_request or vm_id != state.get('current_vm') or ctx.terminal_mode.value != 'console':
            return
        if popout:
            ui.navigate.to(url, new_tab=True)
            ctx.console_status.set_text('Console opened in new tab')
        else:
            ctx.set_console_src(url)
            ctx.console_status.set_text(f'Console: {vm_name(vm_id)}')
            ctx.disconnect_btn.enable()

    async def console_disconnected():
        if ctx.console_frame.props.get('src') != 'about:blank':
            ctx.set_console_src()  # drop the dead canvas; Reconnect fetches a fresh single-use ticket
            ctx.console_status.set_text('Console disconnected')
            ctx.disconnect_btn.disable()

    ctx.console_frame.on('consoledisconnect', lambda: protect(console_disconnected))

    async def popout_console():
        await connect_console(popout=True)
    ctx.popout_console = popout_console

    listing = 0

    async def list_dir(path):
        nonlocal listing
        if not files_sftp:
            ctx.terminal_error.set_text('Files are not connected')
            ctx.terminal_error.set_visibility(True)
            return
        request, listing = ssh_request, listing + 1
        mine = listing
        ctx.terminal_error.set_visibility(False)
        ctx.files_path.props('loading')
        ctx.files_up.disable()
        try:
            full = await files_sftp.realpath(path or '.')
            entries = await files_sftp.readdir(full)
            rows = []
            for entry in entries:
                if entry.filename in {'.', '..'}:
                    continue
                mode = entry.attrs.permissions or 0
                directory = stat.S_ISDIR(mode) or (stat.S_ISLNK(mode) and await files_sftp.isdir(posixpath.join(full, entry.filename)))
                rows.append((not directory, entry.filename.casefold(), entry.filename, entry.attrs.size or 0, entry.attrs.mtime))
            rows.sort()
        except Exception as exc:
            if request == ssh_request and mine == listing:
                ctx.files_path.set_value(ctx.files_dir)
                ctx.terminal_error.set_text(str(exc))
                ctx.terminal_error.set_visibility(True)
            return
        finally:
            if request == ssh_request and mine == listing:
                ctx.files_path.props(remove='loading')
                ctx.files_up.set_enabled(ctx.files_dir != '/')
        if request != ssh_request or mine != listing:  # a newer navigation superseded this listing
            return
        ctx.files_dir = full
        ctx.files_path.set_value(full)
        ctx.files_up.set_enabled(full != '/')
        ctx.files_list.clear()
        with ctx.files_list:
            if not rows:
                ui.label('Empty folder').classes('text-sm text-stone-500 p-3')
            for is_file, _, name, size, mtime in rows:
                with ui.item(on_click=None if is_file else (lambda n=name: protect(lambda: ctx.list_dir(posixpath.join(ctx.files_dir, n))))).props(
                        '' if is_file else 'clickable').classes('w-full'):
                    with ui.item_section().props('avatar').classes('min-w-0'):
                        ui.icon('description' if is_file else 'folder')
                    with ui.item_section().classes('min-w-0'):
                        ui.item_label(name).classes('truncate')
                        meta = ([format_size(size)] if is_file else []) + (
                            [time.strftime('%Y-%m-%d %H:%M', time.localtime(mtime))] if mtime else [])
                        if meta:
                            ui.item_label(' · '.join(meta)).props('caption')
                    if is_file:
                        with ui.item_section().props('side'):
                            btn = ui.button(icon='download', on_click=lambda n=name: protect(lambda: download_file(n))).props('flat round dense')
                            btn.props['aria-label'] = 'Download ' + name
    ctx.list_dir = list_dir

    async def connect_files():
        nonlocal files_conn, files_sftp
        ctx.close_active_terminal()
        request = ssh_request
        vm_id = state.get('current_vm')
        if not vm_id:
            return
        ctx.files_dir = '.'
        ctx.files_up.disable()
        ctx.files_list.clear()
        ctx.terminal_error.set_visibility(False)
        ctx.disconnect_btn.disable()
        ctx.terminal_status.set_text(f'Connecting to {vm_name(vm_id)}…')
        try:
            conn, _ = await service.open_vm_connection(await actor(), vm_id)
            if request != ssh_request:
                conn.close()
                return
            files_conn = conn
            files_sftp = await conn.start_sftp_client()
            ctx.terminal_status.set_text(f'Connected: {vm_name(vm_id)}')
            ctx.disconnect_btn.enable()
            await ctx.list_dir('.')
        except Exception as exc:
            if request == ssh_request:
                ctx.close_active_terminal()
                ctx.terminal_status.set_text('Disconnected')
                ctx.terminal_error.set_text(str(exc))
                ctx.terminal_error.set_visibility(True)
                ctx.disconnect_btn.disable()

    async def download_file(name):
        # ui.download opens a new tab (target=_blank), which browsers sometimes cancel; a same-page anchor is reliable.
        url = vm_files.grant(await actor(), state['current_vm'], posixpath.join(ctx.files_dir, name))
        ui.run_javascript(f'const a = document.createElement("a"); a.href = {json.dumps(url)}; a.download = ""; a.click()')

    async def upload_files(uploads):
        vm_id, request = state.get('current_vm'), ssh_request
        try:
            if not files_sftp:
                raise ConnectionError('Files are not connected')
            current = await actor()
            for upload in uploads:
                try:
                    try:
                        await store_upload(files_sftp, ctx.files_dir, upload)
                    except FileExistsError:
                        with ui.dialog() as dialog, ui.card():
                            ui.label(f'Overwrite {upload.name}?')
                            with ui.row():
                                ui.button('Overwrite', on_click=lambda: dialog.submit(True))
                                ui.button('Cancel', on_click=lambda: dialog.submit(False)).props('flat')
                        confirmed = await dialog
                        if not dialog.is_deleted:
                            dialog.delete()
                        if not confirmed:
                            continue
                        await store_upload(files_sftp, ctx.files_dir, upload, overwrite=True)
                    service.store.audit(current['userid'], 'vm-file-upload', vm_id)
                except (OSError, ValueError, asyncssh.Error) as exc:
                    ui.notify(f'{upload.name}: {exc}', type='negative')
        finally:
            ctx.files_upload.reset()
        if request == ssh_request:
            await ctx.list_dir(ctx.files_dir)
    ctx.upload_files = upload_files

    async def paste_images(uploads):
        """Store each image on the connected target, then paste its path (and a space) through xterm so bracketed paste applies."""
        session, agent_id = active_session, state.get('terminal_agent')
        try:
            if not session or not session.chan or session.chan.is_closing() or session.vm_id != terminal_target():
                raise ConnectionError('Terminal is not connected')
            current = await actor()
            if agent_id:
                await service.authorize(current, agent_id)
            paths = [await store_paste(session.conn, upload.content_type, await upload.read(), agent_id) for upload in uploads]
            service.store.audit(current['userid'], 'terminal-image-paste', session.vm_id)
            ctx.term.run_terminal_method('paste', ' '.join(paths) + ' ')
            ctx.terminal_status.set_text(ctx.terminal_status.text.split(' · Image')[0] + f' · Image uploaded ({len(paths)})')
        except (OSError, ValueError, ConnectionError, asyncssh.Error) as exc:
            ui.notify(str(exc), type='negative')
        finally:
            ctx.terminal_image_upload.reset()
    ctx.paste_images = paste_images

    async def switch_terminal_mode(mode):
        console, files = mode == 'console', mode == 'files'
        ctx.sync_url()
        ctx.terminal_error.set_text('')
        ctx.terminal_error.set_visibility(False)
        if console or files:
            ctx.close_active_terminal()
        for element in (ctx.console_status, ctx.console_frame, ctx.popout_btn):
            element.set_visibility(console)
        ctx.terminal_status.set_visibility(not console)
        ctx.terminal_container.set_visibility(mode == 'ssh')
        ctx.key_bar.set_visibility(mode == 'ssh')
        ctx.upload_image_btn.set_visibility(mode == 'ssh')
        ctx.font_btn.set_visibility(mode == 'ssh')
        ctx.files_pane.set_visibility(files)
        ctx.reconnect_btn.enable()
        ctx.disconnect_btn.set_enabled(
            (console and ctx.console_frame.props.get('src') != 'about:blank') or bool(files_sftp) or bool(active_session))
        if files:
            ctx.set_console_src()
            await connect_files()
        elif not console:
            ctx.set_console_src()
            await ctx.term.fit()
            if state.get('current_vm') and not active_session:
                await connect_vm(state['current_vm'], vm_name(state['current_vm']))
        elif state.get('current_vm') and ctx.console_frame.props.get('src') == 'about:blank':
            await connect_console()

    async def disconnect_terminal():
        if ctx.terminal_mode.value == 'console':
            ctx.set_console_src()
            ctx.console_status.set_text('Console closed')
            ctx.disconnect_btn.disable()
            return
        ctx.close_active_terminal()
        ctx.files_list.clear()
        if state.get('terminal_agent'):
            ctx.term.write(MOUSE_OFF + '\x1b[?1049l')  # leave zellij's screen; its session goes on
        ctx.terminal_status.set_text('Disconnected')
        ctx.disconnect_btn.disable()
        ctx.reconnect_btn.enable()
        ctx.term.writeln('\r\n\x1b[33mDisconnected by user.\x1b[0m\r\n')
    ctx.disconnect_terminal = disconnect_terminal

    async def reconnect_terminal():
        if state.get('terminal_agent'):
            ctx.sync_url()
            await connect_vm(state['terminal_agent'], agent_label(ctx.agents.get(state['terminal_agent'], {'name': 'agent'})))
        elif not state.get('current_vm'):
            return
        elif ctx.terminal_mode.value == 'console':
            await connect_console()
        elif ctx.terminal_mode.value == 'files':
            await connect_files()
        else:
            await connect_vm(state['current_vm'], vm_name(state['current_vm']))
    ctx.reconnect_terminal = reconnect_terminal

    async def close_terminal_view():
        if state.get('terminal_agent'):
            leave_agent_terminal()
            ctx.sync_url()
            return
        ctx.close_active_terminal()
        ctx.set_console_src()
        state['current_vm'] = None
        ctx.terminal_pane.set_visibility(False)
        ctx.conversation_controls.set_visibility(True)
        ctx.conversation_card.set_visibility(True)
        ctx.sync_url()
        if state.get('agent'):
            await ctx.show_agent(state['agent'])
    ctx.close_terminal_view = close_terminal_view

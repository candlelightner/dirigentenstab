import asyncio
import html
import inspect
import logging
from types import SimpleNamespace
import os
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
import nicegui.json
from nicegui import app, ui
from nicegui.json import builtin_wrapper
from nicegui.outbox import Outbox, deleted

from . import push
from .auth import transient
from .cloud import CloudError
from .console import ConsoleProxy
from .diagnostics import diagnose
from .mcp_export import Exports
from .files import VMFiles, use_spool_dir
from .images import HELPER_JS as IMAGE_HELPER_JS
from .platform_status import banner
from .runtime import Runtime
from .settings import Settings
from .store import Store
from .web_admin_dialogs import setup_admin_dialogs
from .web_agent_dialogs import setup_agent_dialogs
from .web_chat import DRAFT_JS, build_chat_view, conversation_activity, history_parts, save_setting, setup_chat
from .web_first_run import first_run
from .web_sidebar import build_sidebar, hierarchy_nodes, setup_sidebar
from .web_switcher import setup_switcher
from .web_vm import TerminalSession, XtermSSHSession, build_vm_view, setup_vm

__all__ = ['TerminalSession', 'XtermSSHSession', 'build_ui', 'conversation_activity', 'hierarchy_nodes',
           'history_parts', 'main']


STATIC = Path(__file__).parent / 'static'
SIGNET = STATIC / 'signet.svg'
# Installable on the home screen, which iPhones and iPads require before they offer push notifications.
MANIFEST_HEAD = '<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/icon.png">'

# Applies the saved theme (System/Light/Dark) to <body> before first paint; Quasar's Dark plugin takes over after load.
THEME_HEAD = """<script>(() => { let t; try { t = localStorage.getItem('dirigentenstab.theme') } catch (_) {}
  if (t === 'Dark' || (t !== 'Light' && matchMedia('(prefers-color-scheme: dark)').matches))
    new MutationObserver((_, o) => { if (document.body) { document.body.classList.add('body--dark'); o.disconnect() } })
      .observe(document.documentElement, {childList: true}) })()</script>"""

# Dark overrides for the hardcoded stone/white classes and inline colors; the terminal stays black.
DARK_CSS = r"""@layer quasar_importants {
    body.body--dark{--q-primary:#8DB5A0!important;--q-accent:#8DB5A0!important;background:#1c1d19!important;color:#e7e5e4!important}
    body.body--dark .q-btn.bg-primary{color:#1c1d19!important}
    body.body--dark .text-primary{color:#8DB5A0!important}
    body.body--dark .bg-primary{background:#8DB5A0!important}
    body.body--dark .bg-white,body.body--dark .q-header,body.body--dark .q-menu{background:#25261f!important;color:#e7e5e4!important}
    body.body--dark .bg-stone-50,body.body--dark .q-drawer{background:#20211c!important}
    body.body--dark .bg-stone-100{background:#2e2f28!important}
    body.body--dark .bg-stone-200{background:#44403c!important}
    body.body--dark .bg-stone-500{background:#a8a29e!important}
    body.body--dark .bg-stone-900{background:#e7e5e4!important}
    body.body--dark .hover\:bg-stone-100:hover{background:#34352e!important}
    body.body--dark .bg-orange-100{background:#4a2e1f!important}
    body.body--dark .text-orange-900{color:#fdba74!important}
    body.body--dark .text-amber-900{color:#fbbf24!important}
    body.body--dark .text-stone-500,body.body--dark .text-stone-600,body.body--dark .msg-actions,
    body.body--dark .msg-actions .q-btn,body.body--dark .escalation-requests:not(.pending){color:#b5b0aa!important}
    body.body--dark .text-stone-800{color:#e7e5e4!important}
    body.body--dark .q-menu form button{color:inherit!important}
    body.body--dark .text-red-600{color:#f87171!important}
    body.body--dark .border,body.body--dark .border-b{border-color:#44403c!important}
    body.body--dark .q-message-text-content{color:#e7e5e4!important}
    body.body--dark .text-negative{color:#f87171!important}
    body.body--dark .q-message-text{background:#2e2f28!important;color:#e7e5e4!important}
    body.body--dark .markdown a{color:#93c5fd!important}
    body.body--dark .markdown td,body.body--dark .markdown th{color:#e7e5e4!important}
    body.body--dark .markdown pre{background:#1c1d19!important}
    body.body--dark .code-copy{background:#44403c!important;color:#e7e5e4!important}
    body.body--dark .q-tree__node-header.q-tree__node--selected,body.body--dark .sidebar-tabs .q-btn[aria-pressed=true],body.body--dark .sidebar-revoked[aria-pressed=true]{background:#34463d!important}
}
"""

replay_missed = inspect.unwrap(Outbox.try_rewind)  # NiceGUI's own, also when this module is loaded a second time


def resend_missed(outbox, next_message_id):
    """After a lost connection NiceGUI replays the messages that the page missed, but behind the changes made while it
    was away: an old update then overwrote a newer one, and the page kept a Stop button for a finished run or the first
    lines of a transcript. Send the elements of the missed updates as they are now instead. They may clear the message
    field after a sent message, so the page then puts back what its owner has typed since."""
    replay_missed(outbox, next_message_id)
    elements, others = outbox.client.elements, []
    for message in outbox.messages:
        _, kind, data = message
        if kind == 'update':
            for key in data:
                if key != '_id':
                    outbox.updates[key] = elements.get(key, deleted)
        elif kind == 'load_js_components':  # needed before the updates; the outbox names them again
            outbox._loaded_components.clear()
        else:
            others.append(message)
    outbox.messages.clear()
    outbox.messages.extend(others)
    if outbox.next_message_id:  # not on the first connection
        outbox.enqueue_message('run_javascript', {'code': 'window.dsDraft?.keep()'}, outbox.client.id)


resend_missed.__wrapped__ = replay_missed
Outbox.try_rewind = resend_missed


def page_json(value, **options):
    """Half of a surrogate pair, which JSON from models, MCP servers and CloudStack may contain, cannot be sent as UTF-8:
    the socket would close, and again after each reconnection. Show a question mark in its place."""
    return builtin_wrapper.dumps(value, **options).encode(errors='replace').decode()


nicegui.json.dumps = page_json  # for pages and socket messages


def build_ui(service, auth, runtime=None):
    runtime = runtime or Runtime(service)
    console_proxy = ConsoleProxy(service, auth)
    console_proxy.install(app)
    vm_files = VMFiles(service)
    vm_files.install(app)
    exports = Exports(service, runtime)
    exports.install(app)
    app.on_shutdown(exports.stop)
    app.add_static_file(local_file=SIGNET, url_path='/signet.svg')
    for name in ('sw.js', 'manifest.webmanifest', 'icon.png'):
        app.add_static_file(local_file=STATIC / name, url_path='/' + name)

    @app.get('/login', response_class=HTMLResponse)
    async def login_page(request: Request):
        reason = request.query_params.get('failed') or request.query_params.get('error')
        message = {'unreachable': 'CloudStack is unreachable. Your details were not checked; try again shortly.',
                   'limit': 'Too many sign-in attempts. Wait 15 minutes and try again.'}.get(
                       reason, 'Sign-in failed. Check your account details and try again.')
        error = f'<p role="alert">{message}</p>' if reason else ''
        approval = html.escape(request.query_params.get('approval', ''), quote=True)
        return HTMLResponse('''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Sign in · Dirigentenstab</title>
<link rel="icon" href="/signet.svg" type="image/svg+xml">
''' + MANIFEST_HEAD + THEME_HEAD + '''<style>body{font:16px system-ui,sans-serif;background:#f5f5f4;color:#292524;margin:0;display:grid;
min-height:100vh;place-items:center}main{background:white;border:1px solid #e7e5e4;border-radius:12px;
padding:2rem;max-width:26rem;margin:1rem}h1{font-size:1.8rem;margin-top:0}form,label{display:flex;
flex-direction:column;gap:.5rem}form{gap:1.2rem}input,button{font:inherit;padding:.8rem;border:1px solid
#a8a29e;border-radius:6px}button{background:#324B3F;color:white;cursor:pointer}small{display:block;
margin-top:1.5rem;color:#78716c}[role=alert]{color:#b91c1c}
body.body--dark{background:#1c1d19;color:#e7e5e4}.body--dark main{background:#25261f;border-color:#44403c}
.body--dark input{background:#1c1d19;color:#e7e5e4;border-color:#78716c}.body--dark button{background:#8DB5A0;color:#1c1d19}
.body--dark small{color:#b5b0aa}.body--dark [role=alert]{color:#f87171}</style></head><body><main>
<h1><img src="/signet.svg" alt="" style="height:1.2em;vertical-align:-.25em;margin-right:.4rem">Dirigentenstab</h1><p>Sign in with your CloudStack account.</p>''' + error + '''
<form action="/auth/login" method="post"><input type="hidden" name="approval" value="''' + approval + '''">
<label>Username<input name="username" autocomplete="username" autofocus required maxlength="255"></label>
<label>Password<input name="password" type="password" autocomplete="current-password" required maxlength="1024"></label>
<label>CloudStack domain<input name="domain" value="/" required maxlength="1024"></label>
<button type="submit">Sign in</button></form>
<small>Accounts are managed in CloudStack. Public registration is disabled.</small>
</main></body></html>''', headers={'Cache-Control': 'no-store'})

    @ui.page('/', response_timeout=30)
    async def workspace(request: Request):
        client = ui.context.client
        token = request.cookies.get('ds_session', '')

        try:
            identity = await auth.identity(token)
            data = await service.hierarchy(identity)
        except Exception as exc:
            if transient(exc):  # The session is still valid; only CloudStack is unreachable.
                ui.add_head_html(THEME_HEAD + '<meta http-equiv="refresh" content="5">')
                ui.add_css('body.body--dark{background:#1c1d19;color:#e7e5e4}')
                ui.label('CloudStack unreachable, retrying').props('role=status').classes('text-lg p-6')
                return
            if not isinstance(exc, (PermissionError, CloudError)):
                raise
            ui.navigate.to('/login')
            return

        ui.add_head_html(MANIFEST_HEAD + THEME_HEAD)
        ui.colors(primary='#324B3F', secondary='#BB7D65', accent='#324B3F')

        async def actor(renew=True):
            try:
                current = await auth.identity(token, renew)
                if not current:
                    raise PermissionError('Session expired')
                state['session_expired'] = False
                return current
            except Exception as exc:
                if transient(exc):
                    raise CloudError('CloudStack unreachable, retrying') from None
                if not state.get('session_expired'):
                    state['session_expired'] = True
                    ui.navigate.to('/login')
                raise PermissionError('Session expired') from None

        async def protect(action):
            # Callbacks outlive rebuilt detail cards; use the stable page slot for dialogs and notifications.
            with client:
                try:
                    await action()
                except Exception as exc:
                    error = diagnose(exc, agent_id=state['agent'])
                    ui.notify(str(error), type='negative', timeout=15000, close_button=True)

        agents = {row['id']: row for row in data.get('agents', [])}
        state = {'agent': None, 'conversation': None, 'busy': False, 'indicator': 'Thinking…', 'data': data, 'imported': False, 'active_operation': None, 'submitting': False, 'activity_token': None, 'drafts': {}, 'attachments': {}}
        ctx = SimpleNamespace(service=service, auth=auth, runtime=runtime, console_proxy=console_proxy,
                             vm_files=vm_files, client=client, token=token, identity=identity, data=data,
                             state=state, agents=agents, actor=actor, protect=protect)
        autoscroll_key = f'chat_autoscroll:{identity["userid"]}'
        ctx.autoscroll_setting = service.store.one('SELECT value FROM platform_settings WHERE name=?', (autoscroll_key,))

        async def save_autoscroll():
            await actor()
            save_setting(service.store, autoscroll_key, 'true' if ctx.autoscroll.value else 'false')
        ctx.save_autoscroll = save_autoscroll
        queue_key = f'queue_messages:{identity["userid"]}'
        ctx.queue_setting = service.store.one('SELECT value FROM platform_settings WHERE name=?', (queue_key,))

        async def save_queue_messages():
            await actor()
            save_setting(service.store, queue_key, 'true' if ctx.queue_messages.value else 'false')
        ctx.save_queue_messages = save_queue_messages

        dashboard_url = service.dashboard_url(identity) if identity.get('type') == 1 else ''
        ctx.dashboard_links = []

        def dashboard_link(classes):
            link = ui.link('CloudStack Dashboard', dashboard_url or '#', new_tab=True).props(
                'rel="noopener noreferrer"').classes(classes)
            link.set_visibility(bool(dashboard_url))
            ctx.dashboard_links.append(link)
        ctx.dashboard_link = dashboard_link

        with ui.header().classes('bg-white text-stone-800 border-b items-center px-5 py-3 gap-3'):
            ui.button(icon='account_tree', on_click=lambda: ctx.drawer.run_method('toggle')).props(
                'outline round aria-label="Open agent hierarchy"').classes('text-primary').mark('hierarchy_toggle')
            with ui.button('Select an agent').props(
                    'flat no-caps icon-right=expand_more aria-label="Agent details" aria-haspopup="menu"').classes(
                        'agent-details-toggle flex-1 min-w-0').mark('agent_details_toggle') as ctx.agent_heading:
                with ui.menu().props('anchor="bottom left" self="top left"').classes(
                        'agent-details-menu bg-white p-4').mark('agent_details_menu').style(
                            'width:min(520px,calc(100vw - 24px));max-height:calc(var(--viewport-height,100dvh) - 84px);overflow-y:auto') as ctx.details_menu:
                    ctx.details = ui.column().classes('agent-details w-full gap-3').mark('agent_details')
            ctx.agent_heading.disable()
            if identity.get('type') == 1:
                ctx.dashboard_link('dashboard-header text-primary')
            ui.label(identity.get('username', 'CloudStack administrator')).classes('text-sm brand-user')
            ui.button(icon='search', color=None, on_click=lambda: ctx.open_switcher()).props(
                'flat round aria-label="Quick switcher (Ctrl+K)"').classes('quick-switcher-button text-stone-600 flex-shrink-0')
            ctx.escalation_button = ui.button(icon='approval', color=None, on_click=lambda: protect(ctx.open_escalations)).props(
                'flat round aria-label="Escalation requests: 0 pending"').classes('escalation-requests').mark('escalation_requests')
            with ctx.escalation_button:
                ctx.escalation_badge = ui.badge('0', color='secondary').props('floating').mark('escalation_badge')
                ctx.escalation_badge.set_visibility(False)
                ui.tooltip().bind_text_from(ctx.escalation_badge, 'text',
                                            lambda count: f'Approvals (escalation requests) · {count} pending')
            ctx.escalation_button.set_visibility(identity.get('type') == 1)

        ui.add_css(DARK_CSS)
        ui.add_css("""
            html,body{overscroll-behavior:none;overflow:hidden}
            .nicegui-content{padding:0;height:calc(var(--viewport-height,100dvh) - 65px);min-height:0}
            .agent-details-toggle{font-size:20px;padding:0 4px}
            .agent-details-toggle .q-btn__content{justify-content:space-between;flex-wrap:nowrap}
            .agent-details-toggle .q-btn__content>span{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
            .escalation-summary .q-btn__content{display:block;width:100%;min-width:0;text-align:left}
            .escalation-requests{color:#78716c;flex-shrink:0}
            .escalation-requests.pending{animation:escalation-pulse 2s ease-in-out infinite alternate}
            @keyframes escalation-pulse{from{color:#ea580c}to{color:#dc2626}}
            @media(prefers-reduced-motion:reduce){.escalation-requests.pending{animation:none;color:#ea580c}}
            .workspace{height:100%;min-height:0;width:100%;padding:12px;gap:10px;flex-wrap:nowrap}
            .conversation{flex:1;min-height:0;width:100%;overflow:hidden;gap:8px}
            .terminal-pane{flex:1;min-height:0;width:100%;max-width:100%;overflow:hidden;gap:6px}
            .terminal-container{flex:1;min-height:0;width:100%;max-width:100%;overflow:hidden}
            .terminal-container .xterm{width:100%!important;height:100%!important;min-width:0;max-width:100%}
            .nicegui-row.key-bar{display:none;overflow-x:auto;flex-shrink:0;max-width:100%}
            .key-bar .q-btn{min-height:36px;min-width:36px;padding:0 8px}
            @media(pointer:coarse),(max-width:900px){.nicegui-row.key-bar{display:flex}}
            .console-frame{flex:1;min-height:0;height:100%;width:100%;max-width:100%;border:0}
            .messages{flex:1;min-height:0;width:100%;overflow:hidden}
            .messages .q-scrollarea__container{overflow-x:hidden!important}
            .messages .q-scrollarea__content{width:100%!important;max-width:100%!important;min-width:0!important;box-sizing:border-box}
            .messages .q-message,.messages .q-message-container,.messages .q-message-container>div,.messages .q-message-text,.messages .q-message-text-content,.messages .q-expansion-item{max-width:100%;min-width:0;overflow-wrap:anywhere}
            .composer{width:100%;flex-shrink:0;align-items:end;flex-wrap:nowrap}
            .composer textarea{max-height:120px;overflow:auto!important}
            .composer .q-field__control{min-height:44px}
            .composer .q-btn{width:44px;min-width:44px;min-height:44px;padding:0}
            .thinking-dot{width:5px;height:5px;border-radius:50%;background:currentColor;animation:thinking-pulse 1s infinite alternate}
            @keyframes thinking-pulse{from{opacity:.25}to{opacity:1;transform:translateY(-2px)}}
            @media(prefers-reduced-motion:reduce){.thinking-dot{animation:none}}
            .markdown{max-width:100%;overflow-wrap:anywhere;min-width:0}
            .markdown table,.markdown pre{display:block;max-width:100%;overflow-x:auto}
            .markdown h1,.markdown h2{font-size:1.4rem;line-height:1.3;margin:.6rem 0}
            .markdown h3{font-size:1.15rem}
            .markdown pre{padding:12px;background:#f5f5f4;border-radius:6px}
            .q-message-text{background:#f5f5f4!important;color:#292524!important;max-width:100%}
            .q-message-container,.q-message-text-content{min-width:0;max-width:100%}
            .q-dialog__inner{height:var(--viewport-height,100dvh);bottom:auto}
            .q-dialog__inner>.q-card{max-height:calc(var(--viewport-height,100dvh)*.85);overflow-y:auto}
            .q-drawer .q-scrollarea__content{width:100%!important;min-width:0!important}
            .q-tree__node-header{min-height:44px}
            .q-tree__node-header.q-tree__node--selected{background:#e4e8e6;font-weight:600}
            .q-tree__node-header-content{min-width:0;overflow:hidden;white-space:nowrap}
            .q-tree__node-header-content .q-tree__node-label{overflow:hidden;text-overflow:ellipsis}
            .sidebar-tabs .q-btn{min-width:44px;padding:0 4px;font-size:13px;border-bottom:2px solid transparent;border-radius:4px 4px 0 0}
            .sidebar-tabs .q-btn[aria-pressed=true],.sidebar-revoked[aria-pressed=true]{background:#e4e8e6;border-bottom-color:currentColor;font-weight:700}
            /* The hierarchy keeps three rows: an open Resources panel gives up height first and scrolls inside. Only on
               a screen too low for both does the sidebar scroll as a whole. */
            .sidebar-column>*{flex-shrink:0}
            .sidebar-column>.q-scrollarea{flex-shrink:1;min-height:132px}
            .sidebar-column>.q-expansion-item,.sidebar-column>.q-expansion-item .q-expansion-item__container,
            .sidebar-column>.q-expansion-item .q-expansion-item__container>div:last-child,
            .sidebar-column>.q-expansion-item .q-expansion-item__content,
            .sidebar-column>.q-expansion-item .nicegui-expansion-content{display:flex;flex-direction:column;min-height:0}
            .sidebar-column [role=region]{min-height:0}
            .sidebar-column>.q-expansion-item--expanded{flex-shrink:1;min-height:128px}
            button,.q-btn{min-height:44px}
            @media(pointer:coarse){.gpu-action{min-width:44px!important;min-height:44px!important}}
            .dashboard-mobile{display:none;min-height:44px}
            @media(max-width:900px){.dashboard-header{display:none}.dashboard-mobile{display:flex;align-items:center}}
            .msg-actions{height:18px;color:#78716c;font-size:12px;line-height:18px}
            .msg-actions .q-btn{min-height:18px;height:18px;width:18px;color:#78716c}
            .msg-actions .msg-time{margin-right:4px}
            @media(hover:hover){.msg-actions .q-btn{opacity:0}.q-message:hover .msg-actions .q-btn,.msg-actions .q-btn:focus-visible{opacity:1}}
            @media(hover:none){.msg-actions .q-btn{opacity:.6}}
            /* Fingers need 44x44 px. The message buttons reach into the bubble's padding and the gap below, so the
               row stays 18 px high and the icons stay where they were. */
            @media(pointer:coarse){.q-btn--round{min-width:44px}
            .msg-actions .q-btn{width:44px;min-width:44px;height:44px;min-height:44px;margin:-6px 0 -20px;padding:0 0 14px;border-radius:0}
            .q-drawer__opener{width:6px}  /* the swipe strip at the screen edge took taps from the buttons next to it */
            .q-drawer .q-tree{padding-left:14px}.q-drawer .q-tree__arrow{position:relative;z-index:1;width:44px;height:44px;margin:0 -13px 0 -14px}
            .attachment .q-chip__icon--remove{position:relative}.attachment .q-chip__icon--remove::after{content:'';position:absolute;inset:-14px;width:auto;height:auto}}
            .markdown pre{position:relative}
            .code-copy{position:absolute;top:4px;right:4px;min-height:0;padding:2px;border:0;border-radius:4px;background:#e7e5e4;color:#57534e;cursor:pointer;line-height:1;opacity:.6}
            .code-copy:hover,.code-copy:focus-visible{opacity:1}
            .code-copy .q-icon{font-size:16px}
            @media(pointer:coarse){.markdown pre{min-height:44px}.code-copy{top:0;right:0;width:44px;height:44px;padding:4px;display:flex;justify-content:flex-end;align-items:flex-start;background:transparent!important;opacity:1}
            .code-copy .q-icon{padding:2px;border-radius:4px;background:#e7e5e4}body.body--dark .code-copy .q-icon{background:#44403c}}
            @media(max-width:600px){.workspace{padding:6px;gap:6px}
            .brand-user{display:none}.q-header{padding:8px!important}.nicegui-content{height:calc(var(--viewport-height,100dvh) - 61px)}
            .q-message-name{font-size:12px}.q-message{margin-bottom:6px}}
        """)
        ui.add_body_html(IMAGE_HELPER_JS)
        ui.add_body_html(DRAFT_JS)
        # Code-block copy buttons and relative message times (absolute time as tooltip).
        ui.add_body_html("""<script>
            (() => { const ago = ts => { const s = Math.max(0, (Date.now() - Date.parse(ts)) / 1000);
                    return s < 60 ? 'just now' : s < 3600 ? Math.floor(s / 60) + ' min ago' : s < 86400 ? Math.floor(s / 3600) + ' h ago'
                        : new Date(ts).toLocaleDateString(); };
                window.dsCopy = async (btn, text) => {
                    if (!navigator.clipboard?.writeText) return;
                    try { await navigator.clipboard.writeText(text); } catch (_) { return; }
                    const icon = btn?.querySelector('.q-icon');
                    if (!icon) return;
                    clearTimeout(btn._copyTimer);
                    icon.textContent = 'check';
                    btn._copyTimer = setTimeout(() => { icon.textContent = 'content_copy'; }, 1500); };
                const sweep = () => { for (const el of document.querySelectorAll('.messages .msg-time[data-ts]')) {
                        if (!el.dataset.ts || isNaN(Date.parse(el.dataset.ts))) continue;
                        el.textContent = ago(el.dataset.ts); el.title = new Date(el.dataset.ts).toLocaleString(); }
                    for (const pre of document.querySelectorAll('.messages .markdown pre')) {
                        if (pre.querySelector('.code-copy')) continue;
                        const b = document.createElement('button'); b.type = 'button'; b.className = 'code-copy';
                        b.setAttribute('aria-label', 'Copy code'); b.innerHTML = '<i class="q-icon material-icons">content_copy</i>';
                        b.onclick = () => window.dsCopy(b, pre.querySelector('code')?.textContent
                            ?? [...pre.childNodes].filter(n => n !== b).map(n => n.textContent).join(''));
                        pre.appendChild(b); } };
                setInterval(sweep, 2000); window.dsSweep = sweep; })();
        </script>""")
        # Resize the bounded workspace with the mobile visual viewport (including the virtual keyboard).
        ui.add_body_html("""<script>
            (() => { const fit = () => { const el=document.querySelector('.workspace');
                const header=document.querySelector('.q-header');
                const height=window.visualViewport?.height || innerHeight;
                document.documentElement.style.setProperty('--viewport-height',height+'px');
                if(el) { el.style.height=Math.max(100,height-(header?.getBoundingClientRect().height || 65))+'px'; } };
                window.visualViewport?.addEventListener('resize',fit); window.addEventListener('resize',fit);
                fit(); setTimeout(fit,500); })();
        </script>""")

        build_sidebar(ctx)
        with ui.column().classes('workspace'):
            build_chat_view(ctx)
            build_vm_view(ctx)
            if identity.get('type') == 1:
                banner_cls = 'w-full rounded shadow px-3 py-1 text-sm whitespace-pre-line shrink-0 '
                platform_banner = ui.label().classes(banner_cls).style(
                    'order:-1;max-height:min(96px,calc(var(--viewport-height,100dvh)*0.22));overflow-y:auto'
                ).mark('platform_banner')

                def refresh_platform_banner():
                    shown = banner(service.platform_status())
                    platform_banner.set_visibility(bool(shown))
                    if shown:
                        platform_banner.set_text(shown[0])
                        platform_banner.classes(replace=banner_cls + (
                            'bg-orange-100 text-orange-900' if shown[1] else 'bg-stone-100 text-stone-600'))
                refresh_platform_banner()
                ui.timer(5.0, refresh_platform_banner)
            first_run(ctx)
        setup_admin_dialogs(ctx)
        setup_agent_dialogs(ctx)
        setup_vm(ctx)
        setup_chat(ctx)
        setup_sidebar(ctx)
        setup_switcher(ctx)

        default_agent = next((a for a in agents.values() if a.get('is_main')), None) or next(iter(agents.values()), None)
        query = request.query_params
        requested = query.get('agent')

        if requested in agents or any(row['id'] == requested for row in data.get('revoked', [])):
            try:
                await ctx.show_agent(requested, close_navigation=False)
            except Exception:
                pass  # Unavailable ids fall back to the default below.

        if default_agent and not state['agent']:
            await ctx.show_agent(default_agent['id'], close_navigation=False)

        if state['agent'] == requested and query.get('view') == 'terminal' and ctx.view_toggle.visible:
            ctx.view_toggle.set_value('terminal')  # restores the toggle; the open itself runs below
            await ctx.show_agent_terminal(requested, restored=True)

        vm_id, skill_id = query.get('vm'), query.get('skill')

        if vm_id and any(v['id'] == vm_id for v in state['data'].get('vms', [])):
            await ctx.show_vm(vm_id, mode=query.get('mode'))
        elif skill_id and any(s['id'] == skill_id for s in state['data'].get('skills', [])):
            try:
                await ctx.open_skill(skill_id)
            except Exception:
                pass
        elif 'approval' in query and identity.get('type') == 1:  # a tapped push notification
            await protect(lambda: ctx.open_escalations(query['approval']))

    return runtime


def configure_logging():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    # These log full request URLs at INFO, which carry CloudStack apiKey/signature and provider keys.
    for name in ('httpx', 'httpcore', 'openai', 'anthropic', 'asyncssh', 'mcp', 'pydantic_ai'):
        logging.getLogger(name).setLevel(logging.WARNING)


def main():
    from . import health
    from .auth import Auth, attach
    from .service import Service

    configure_logging()
    settings = Settings.load()
    use_spool_dir(os.path.join(os.path.dirname(settings.database), '.dirigentenstab-upload-spool'))
    service = Service(Store(settings.database, settings.key_file), settings)
    auth = Auth(service)
    attach(app, auth, settings)
    health.attach(app, service.store, settings, os.getenv('METRICS_TOKEN', ''))
    app.on_startup(build_ui(service, auth).start)
    app.on_startup(lambda: setattr(service, 'reconciler', asyncio.create_task(service.reconcile_periodically())))
    app.on_startup(lambda: setattr(service, 'pusher', asyncio.create_task(push.deliver_periodically(service))))

    async def start_shell_tunnel():
        await service.shell_tunnel.start(app)
    app.on_startup(start_shell_tunnel)
    app.on_shutdown(service.shell_tunnel.stop)
    app.on_startup(lambda: setattr(auth, 'keepalive_task', asyncio.create_task(auth.keepalive_periodically())))

    async def shutdown():
        tasks = [t for t in (getattr(service, 'reconciler', None), getattr(service, 'pusher', None),
                              getattr(auth, 'keepalive_task', None)) if t]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        service.close_all_terminal_sessions()
        await service.close()
    app.on_shutdown(shutdown)
    tls = {}
    if os.getenv('APP_TLS_CERT') or os.getenv('APP_TLS_KEY'):
        tls = {'ssl_certfile': os.environ['APP_TLS_CERT'], 'ssl_keyfile': os.environ['APP_TLS_KEY']}
    ui.run(host=os.getenv('APP_HOST', '0.0.0.0'), port=int(os.getenv('APP_PORT', '8088')),
           title='Dirigentenstab', favicon=SIGNET.read_text(), reload=False, show=False, show_welcome_message=False, **tls)


if __name__ == '__main__':
    main()

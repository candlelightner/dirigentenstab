import asyncio
import json
import re
import time
from urllib.parse import urlencode

from nicegui import ui

from .images import ACCEPT, MAX_IMAGE_BYTES, MEDIA_TYPES, data_url, validate_images
from .diagnostics import diagnose
from .runtime import MAX_MESSAGE, clip_middle, deletion_block, export_conversation, iter_history_items
from .web_resources import ago
from .web_agent_dialogs import settings_tab
from .web_sidebar import MARKERS, agent_label


def tool_label(event):
    name = event.get('name', 'Tool')
    content = event.get('content', {})
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            content = {}
    target = event.get('target') or next((str(content[k])[:80] for k in ('command', 'name', 'vm_id', 'agent_id') if content.get(k)), '') \
        if isinstance(content, dict) else ''
    status = 'Failed' if event.get('failed') else 'Running' if event['type'] == 'tool_call' else 'Completed'
    mode = 'Read' if name in {'search_api', 'describe_api'} or (name == 'execute_api' and
                    target.startswith(('list', 'query', 'get'))) else 'Action'
    duration = f" · {event['duration']}s" if event.get('duration') is not None else ''
    return f'{name} · {status} · {mode}' + (f' · {target}' if target else '') + duration + (
        ' · ' + event['summary'] if event.get('summary') else '')


def tool_icon(event):
    return 'error_outline' if event.get('failed') else 'check_circle' if event['type'] == 'tool_result' else 'terminal'


def trace_rows(run):
    """(failed, text) per model request and finished tool call of a run, in recorded order."""
    rows = []
    for e in run.get('events', []):
        if e['type'] == 'model_request':
            tokens = f" · {e.get('input_tokens', 0):,} in / {e.get('output_tokens', 0):,} out" if 'input_tokens' in e else ''
            rows.append((bool(e.get('error')), f"Model {e.get('model', '')} · {e['duration']}s{tokens}" + (
                f" · {e['error']}" if e.get('error') else '')))
        elif e['type'] == 'tool_result':
            rows.append((bool(e.get('failed')), f"{e['name']} · {e.get('duration', 0)}s" + (
                f" · {e['category']}" if e.get('category') else '')))
    return rows


def trace_header(run):
    end = next((e for e in run.get('events', []) if e['type'] == 'run_end'), None)
    if not end:
        return (run['status'].capitalize())
    return (f"{end['status'].capitalize()} · {end['duration']}s · {end['input_tokens']:,} in / {end['output_tokens']:,} out"
            + (f" · {end['reason']}" if end.get('reason') else ''))


def pause_reason(*sources):
    for source in sources:
        if not source:
            continue
        if isinstance(source, str):
            try:
                source = json.loads(source)
            except (ValueError, TypeError):
                if stripped := source.strip():
                    return stripped
        if isinstance(source, dict) and source.get('reason'):
            if val := str(source['reason']).strip():
                return val.encode(errors='replace').decode()  # Markdown cannot render half of a surrogate pair
    return None


URLSAFE_TO_STANDARD = str.maketrans('-_', '+/')  # saved binary payloads are URL-safe base64; data URLs need the standard alphabet


def history_parts(history, stamps=None):
    """Keep chronological messages and correlated tools, including pre-v0.1.3 histories.

    When `stamps` is a list, the stored ISO timestamp (or None) of each human/agent item is appended in order."""
    for kind, payload, ts in iter_history_items(history):
        if kind == 'notice':
            yield 'notice', payload
        elif kind in {'user-prompt', 'text'}:
            text, items = payload
            images = [(item['media_type'], item['data'].translate(URLSAFE_TO_STANDARD)) for item in (items or ())
                      if isinstance(item, dict) and item.get('kind') == 'binary' and item.get('media_type') in MEDIA_TYPES]
            if text or kind == 'user-prompt' and not images:
                if stamps is not None:
                    stamps.append(ts)
                yield 'human' if kind == 'user-prompt' else 'agent', text
            if images:
                yield 'images', images
        elif kind in {'activity', 'unmatched'}:
            event, part = payload
            yield 'activity', event
            if (part and part.get('part_kind') == 'tool-call'
                    and (part.get('tool_name') == 'pause_work' or event.get('name') == 'pause_work')):
                if reason := pause_reason(part.get('args'), event.get('content')):
                    if stamps is not None:
                        stamps.append(ts)
                    yield 'agent', reason
            elif kind == 'unmatched' and event.get('type') == 'tool_call' and event.get('name') == 'pause_work':
                if reason := pause_reason(event.get('content')):
                    if stamps is not None:
                        stamps.append(None)
                    yield 'agent', reason


ESCALATION_NOTICES = {
    'approved': 'Escalation approved', 'applying': 'Escalation approved, applying…',
    'failed': 'Escalation approved, but the command failed',
    'uncertain': 'Escalation approved, outcome uncertain', 'deferred': 'Escalation declined',
}


def with_escalation_notices(parts, requests):
    """Place each decided escalation's notice right after its request's tool activity, keyed by request id."""
    parts = [(kind, content, None) for kind, content in parts]
    for request in requests:
        if not (text := ESCALATION_NOTICES.get(request['status'])):
            continue
        ends = [i for i, (kind, content, _) in enumerate(parts)
                if kind == 'activity' and content.get('operation_id') == request['run_id']]
        exact = [i for i in ends if parts[i][1].get('call_id') == request['call_id']]
        at = (exact or ends or [len(parts) - 1])[-1] + 1
        while at < len(parts) and parts[at][2]:
            at += 1
        parts.insert(at, ('notice', text, ('escalation', request['id'])))
    return parts


PAGE = 60  # transcript blocks a conversation opens with, and that each request for earlier messages adds
CONTEXT = 5  # blocks kept above a search hit


def one_card_per_call(parts):
    """Put each tool result into its call's block, so one card is one block and a page never splits the pair.

    `parts` are tuples starting with (kind, content); whatever follows them stays with the call's block."""
    merged, at = [], {}
    for kind, content, *rest in parts:
        if kind == 'activity':
            key = content.get('operation_id'), content.get('call_id', content.get('name'))
            if key in at:
                previous = merged[at[key]][1]
                if previous['type'] == 'tool_call' and previous.get('content') and content['type'] == 'tool_result':
                    content = content | {'content': {'request': previous['content'], 'result': content.get('content')}}
                merged[at[key]] = (kind, content, *merged[at[key]][2:])
                continue
            at[key] = len(merged)
        merged.append((kind, content, *rest))
    return merged


def page_start(keys, shown_keys, target=None):
    """Index of the first block to show: what is loaded stays loaded, and a search hit before it is included."""
    if shown_keys and shown_keys[0] in keys:
        start = keys.index(shown_keys[0])
    else:
        start = max(0, len(keys) - max(PAGE, len(shown_keys)))
    return start if target is None else min(start, max(0, target - CONTEXT))


def search_hit(parts, query):
    """Index of the oldest message holding the query: the one the search result's snippet quotes."""
    needle = query.strip().casefold()
    return next((index for index, (kind, content) in enumerate(parts)
                 if kind in ('human', 'agent') and needle in content.casefold()), None)


# Browser side of earlier messages. dsKeepPlace runs before the server is asked: when the button is replaced, the
# blocks added above are scrolled past, so what was on screen stays put. Scrolling near the top presses the button.
# dsHold keeps the place a conversation opened at while its content still grows (styles that load with the first
# message), until the reader touches it.
EARLIER_JS = """<script>(() => {
  window.dsHold = (box, go) => {
    box.dsStop?.();  // one hold at a time: an older one would move the view a second time
    const content = box.querySelector('.q-scrollarea__content'), observer = new ResizeObserver(go);
    const stop = box.dsStop = () => observer.disconnect();
    for (const name of ['wheel', 'touchstart', 'pointerdown', 'keydown']) box.addEventListener(name, stop, {once: true, passive: true});
    go();
    observer.observe(content);
    setTimeout(stop, 1000);
  };
  window.dsKeepPlace = button => {
    const box = button.closest('.q-scrollarea__container'), anchor = button.nextElementSibling;
    if (!box || !anchor || button.dsKept) return;
    button.dsKept = true;
    clearTimeout(box.dsAnchoring);  // the page before must not turn anchoring back on while this one is on its way
    let seen = anchor.offsetTop;
    box.style.overflowAnchor = 'none';  // the browser's own anchoring would move it a second time
    new MutationObserver((_, observer) => {
      if (button.isConnected) return;
      observer.disconnect();
      dsHold(box, () => {  // by what was added above, also what only takes its height a moment later
        if (anchor.isConnected) { box.scrollTop += anchor.offsetTop - seen; seen = anchor.offsetTop; } });
      box.dsAnchoring = setTimeout(() => box.style.overflowAnchor = '', 1000);
    }).observe(button.parentElement, {childList: true});
  };
  document.addEventListener('scroll', e => {
    const box = e.target;
    if (!box.matches?.('.messages .q-scrollarea__container') || box.scrollTop > 200 || box.dsAsking) return;
    box.dsAsking = setTimeout(() => {  // not at once: opening a conversation passes the top before it goes to the end
      box.dsAsking = 0;
      if (box.scrollTop <= 200) box.querySelector('.earlier-messages')?.click();
    }, 250);
  }, true); })();</script>"""


# Browser side: window.dsDraft keeps the composer text in localStorage per conversation (text only, 64 KiB cap, 30 days).
# keep() puts back what was typed while the connection was lost, after the page has caught up (see web.resend_missed).
DRAFT_JS = """<script>(() => { const P = 'dirigentenstab.draft.', MAX = 65536, TTL = 30 * 864e5;
  let key = null, timer = null, typed = null;
  const safe = f => { try { return f(); } catch (_) {} };
  const save = (k, text) => safe(() => {
    if (!text) localStorage.removeItem(k);
    else if (new Blob([text]).size <= MAX) localStorage.setItem(k, JSON.stringify({t: text, ts: Date.now()})); });
  const flush = () => { if (timer) { clearTimeout(timer.id); timer.run(); } };
  window.dsDraft = {
    open(k) { flush(); key = k; safe(() => { for (const n of Object.keys(localStorage)) if (n.startsWith(P)) {
      let d; try { d = JSON.parse(localStorage.getItem(n)); } catch (_) {}
      if (!d || !(Date.now() - d.ts < TTL)) localStorage.removeItem(n); } });
      return safe(() => JSON.parse(localStorage.getItem(k)).t) || ''; },
    clear(k) { if (timer && key === k) { clearTimeout(timer.id); timer = null; } safe(() => localStorage.removeItem(k)); },
    keep() { const el = typed !== null && document.querySelector('.composer textarea'), field = el && getElement(el);
      if (!field) return;
      field.inputValue = typed; field.$emit('update:value', typed);
      if (key) save(key, typed); },
  };
  // typed: the composer text while typing is the last thing its owner did. Any later action, such as sending, may change it.
  const composer = e => e.target instanceof Element && e.target.matches('.composer textarea');
  addEventListener('click', e => { if (!composer(e)) typed = null; }, true);
  addEventListener('keydown', e => { if (!composer(e) || (e.key === 'Enter' && (e.ctrlKey || e.metaKey))) typed = null; }, true);
  document.addEventListener('input', e => { if (!composer(e)) return;
    typed = e.target.value;
    if (!key) return;
    if (timer) { clearTimeout(timer.id); timer = null; }
    const k = key, text = e.target.value;
    const run = () => { timer = null; save(k, text); };
    timer = {id: setTimeout(run, 500), run}; });
  addEventListener('pagehide', flush); })();</script>"""


def conversation_activity(store, human_id, agent_ids):
    if not agent_ids:
        return []
    placeholders = ','.join('?' for _ in agent_ids)
    return store.all(
        'SELECT c.id,c.agent_id,c.title,r.id AS operation_id,r.status,r.updated,s.seen FROM conversations c JOIN chat_runs r '
        'ON r.id=(SELECT id FROM chat_runs WHERE conversation_id=c.id ORDER BY created DESC LIMIT 1) '
        'LEFT JOIN conversation_seen s ON s.conversation_id=c.id AND s.human_id=c.human_id '
        f'WHERE c.human_id=? AND c.agent_id IN ({placeholders}) ORDER BY r.updated DESC',
        (human_id, *agent_ids))


LIST_SECONDS = 30  # an unchanged conversation list is read again this often, for its relative times


def relative_date(timestamp):
    age = max(0, time.time() - timestamp)
    return ago(age, zero='now') if age < 30 * 86400 else time.strftime('%d %b %Y', time.localtime(timestamp))


def activity_marker(row, queued=()):
    """Marker key for a conversation's latest run; blocked and finished runs clear once the conversation is seen."""
    status, unseen = row.get('status'), (row.get('updated') or 0) > (row.get('seen') or 0)
    if status == 'running':
        return 'queued' if row.get('operation_id') in queued else 'running'
    if unseen and status in ('interrupted', 'reconciliation'):
        return 'blocked'
    if unseen and status in ('completed', 'failed'):
        return 'unread'


NOTIFY_JS = """((events, unread) => {
  const base = document.title.replace(/^\\(\\d+\\) /, '');
  document.title = (unread ? '(' + unread + ') ' : '') + base;
  let on = false, seen = [];
  try { on = localStorage.getItem('dirigentenstab.notifications') === '1'; seen = JSON.parse(localStorage.getItem('dirigentenstab.notified') || '[]'); } catch (_) {}
  if (!on || !document.hidden || !window.Notification || Notification.permission !== 'granted') return;
  for (const e of events) {
    if (seen.includes(e.tag)) continue;  // another tab already notified
    seen = seen.concat(e.tag).slice(-50);
    try { localStorage.setItem('dirigentenstab.notified', JSON.stringify(seen)); } catch (_) {}
    const n = new Notification(e.title, {body: e.body, tag: e.tag});
    n.onclick = () => { window.focus(); n.close(); emitEvent('notification_open', {agent: e.agent, conversation: e.conversation}); };
  }
})"""


def save_setting(store, name, value):
    store.execute(
        'INSERT INTO platform_settings(name,value) VALUES(?,?) '
        'ON CONFLICT(name) DO UPDATE SET value=excluded.value',
        (name, value),
    )


def build_chat_view(ctx):
    protect, state = ctx.protect, ctx.state

    with ui.row().classes('conversation-controls w-full items-center no-wrap gap-2') as ctx.conversation_controls:
        ctx.history_select = ui.select({}, label='Conversation', with_input=True).props('dense').classes('flex-1 min-w-0')
        # A marked title starts with its glyph and a space; the option slot renders the glyph as a labelled marker.
        glyphs = repr(dict(MARKERS.values()))  # a JS object literal in single quotes, safe inside attributes
        ctx.history_select.add_slot('option', '''<q-item v-bind="props.itemProps"><q-item-section side v-if="%s[props.opt.label[0]]">
            <span role="img" class="text-primary" :title="%s[props.opt.label[0]]" :aria-label="%s[props.opt.label[0]]">{{ props.opt.label[0] }}</span></q-item-section>
            <q-item-section><q-item-label class="ellipsis">{{ %s[props.opt.label[0]] ? props.opt.label.slice(2) : props.opt.label }}
            </q-item-label></q-item-section></q-item>''' % (glyphs, glyphs, glyphs, glyphs))
        ctx.view_toggle = ui.toggle({'chat': 'Chat', 'terminal': 'Terminal'}, value='chat').props(
            'dense no-caps aria-label="Agent view"').mark('agent_view')
        ctx.view_toggle.set_visibility(False)
        ctx.new_button = ui.button(icon='add').props('flat round aria-label="New conversation"').mark('New conversation')
        with ui.button(icon='info_outline').props(
                'flat round aria-label="Run details" aria-haspopup="menu"').mark('run_details_toggle') as ctx.run_details_button:
            with ui.menu().props('anchor="bottom right" self="top right"').classes(
                    'run-details-menu bg-white p-4').mark('run_details_menu').style(
                        'width:min(360px,calc(100vw - 24px));max-width:calc(100vw - 24px)') as ctx.run_details_menu:
                with ui.column().classes('run-details w-full gap-2').mark('run_details'):
                    ctx.run_details_fallback = ui.label('No run details yet.').classes('text-xs text-stone-500')
                    ctx.status_label = ui.label('').classes('text-xs text-stone-600 run-status').props('role=status')
                    with ctx.status_label:
                        ctx.reference = ui.tooltip('')
                    ctx.budget_label = ui.label('').classes('text-xs text-stone-600').props('role=status')
                    ctx.context_label = ui.label('').classes('text-xs text-stone-600').props('role=status').mark('context_usage')
                    ctx.compaction_status = ui.label('').classes('text-xs text-stone-600').props('role=status').mark('compaction_status')
                    with ui.expansion('Compaction summary').props('dense').classes('w-full text-xs').mark(
                            'compaction_summary') as ctx.compaction_summary_box:
                        ctx.compaction_summary_meta = ui.label('').classes('text-xs text-stone-600')
                        ctx.compaction_summary_text = ui.label('').classes(
                            'w-full whitespace-pre-wrap break-words text-xs max-h-48 overflow-auto')
                    ctx.trace = ui.column().classes('w-full gap-1 max-h-72 overflow-auto').mark('run_trace')
                    with ui.row().classes('w-full flex-wrap gap-0'):
                        ctx.rename_button = ui.button('Rename', icon='edit').props('flat no-caps align=left').mark('rename_conversation')
                        ctx.pin_button = ui.button('Pin', icon='push_pin').props('flat no-caps align=left').mark('pin_conversation')
                        ctx.search_button = ui.button('Search messages', icon='search').props(
                            'flat no-caps align=left').mark('search_messages')
                        ctx.export_md_button = ui.button('Export Markdown', icon='download').props(
                            'flat no-caps align=left').mark('export_markdown')
                        ctx.export_json_button = ui.button('Export JSON', icon='download').props(
                            'flat no-caps align=left').mark('export_json')
                        ctx.compact_button = ui.button('Compact now', icon='compress').props(
                            'flat no-caps align=left').mark('compact_now')
                    ctx.delete_hint = ui.label('').classes('text-xs text-stone-600').props('role=status')
                    ctx.delete_button = ui.button('Delete conversation', icon='delete').props(
                        'flat no-caps color=negative align=left').classes('w-full').mark('delete_conversation')

    with ui.card().classes('conversation') as ctx.conversation_card:
        with ui.scroll_area().classes('messages') as ctx.transcript_scroll:
            ctx.transcript = ui.column().classes('w-full min-w-0 gap-3 p-2')
        with ui.row().classes('thinking-indicator items-center gap-2 text-sm text-stone-600').props(
                'role=status aria-live=polite').bind_visibility_from(state, 'busy').mark('thinking_indicator'):
            ui.label().bind_text_from(state, 'indicator')
            with ui.row().classes('items-center gap-1').props('aria-hidden=true').bind_visibility_from(
                    state, 'indicator', lambda text: text == 'Thinking…'):
                for dot in range(3):
                    ui.element('span').classes('thinking-dot').style(f'animation-delay:{dot * .15}s')
        ctx.queue_column = ui.column().classes('w-full gap-1')
        ctx.queue_column.shown = None
        ctx.attachment_row = ui.row().classes('w-full items-center gap-1')
        ctx.attachment_row.shown = None
        ctx.image_upload = ui.upload(multiple=True, auto_upload=True, max_file_size=MAX_IMAGE_BYTES,
                                     on_multi_upload=lambda e: ctx.attach_images(e.files),
                                     on_rejected=lambda: ui.notify('Image too large (limit 5 MiB)', type='negative'),
                                     ).props(f'accept="{ACCEPT}"').classes('hidden')
        ctx.image_upload.on('failed', lambda: ui.notify('Image upload failed', type='negative'))
        with ui.row().classes('composer gap-2').props(f'data-ds-upload={ctx.image_upload.id}'):
            ctx.attach_button = ui.button(icon='image').props('flat round aria-label="Attach image"').mark('attach_image')
            ctx.attach_button.on('click', js_handler=f'() => dsImages.pick({ctx.image_upload.id})')
            ctx.prompt = ui.textarea(label='Message', placeholder='Give this agent a task').props(
                f'outlined autogrow rows=1 maxlength={MAX_MESSAGE} dense').classes('flex-1 min-w-0')
            ctx.send_button = ui.button(icon='send').props('aria-label="Send"').mark('Send')
            ctx.stop_button = ui.button(icon='stop', color='negative',
                                    on_click=lambda: protect(ctx.stop_agent)).props('outline aria-label="Stop conversation"').mark('Stop conversation')


def setup_chat(ctx):
    actor, agents, client, identity, protect, runtime, service, state = ctx.actor, ctx.agents, ctx.client, ctx.identity, ctx.protect, ctx.runtime, ctx.service, ctx.state

    def sync_run_details():
        ctx.status_label.set_visibility(bool(ctx.status_label.text))
        ctx.budget_label.set_visibility(bool(ctx.budget_label.text))
        ctx.context_label.set_visibility(bool(ctx.context_label.text))
        ctx.compaction_status.set_visibility(bool(ctx.compaction_status.text))
        has_summary = bool(ctx.compaction_summary_text.text)
        ctx.compaction_summary_box.set_visibility(has_summary)
        ctx.run_details_fallback.set_visibility(not bool(
            ctx.status_label.text or ctx.budget_label.text or ctx.context_label.text or ctx.compaction_status.text
            or has_summary or ctx.trace.default_slot.children
        ))
        has_conv = bool(state['conversation'])
        writable = has_conv and not state.get('revoked')
        blocked = writable and deletion_block(service.store, state['conversation'])
        ctx.delete_button.set_visibility(writable)
        for button in (ctx.rename_button, ctx.pin_button, ctx.compact_button):
            button.set_visibility(writable)
        for button in (ctx.export_md_button, ctx.export_json_button):
            button.set_visibility(has_conv)
        ctx.compact_button.set_enabled(
            has_conv and not state.get('busy') and not state.get('readonly')
            and not state.get('imported') and not state.get('compacting')
        )
        ctx.pin_button.set_text('Unpin' if state['conversation'] in state.get('pinned', ()) else 'Pin')
        ctx.delete_button.set_enabled(not blocked)
        ctx.delete_hint.set_text(blocked or '')
        ctx.delete_hint.set_visibility(bool(blocked))
    ctx.sync_run_details = sync_run_details

    def sync_composer():
        images = state['attachments'].get((state['agent'], state['conversation']), [])
        has_text = bool((ctx.prompt.value or '').strip() or images)
        readonly = bool(state.get('readonly'))
        show_stop = bool(state['busy']) and not has_text and not readonly
        ctx.stop_button.set_visibility(show_stop)
        ctx.send_button.set_visibility(not show_stop)
        ctx.send_button.set_enabled(has_text and not state['submitting'] and not readonly)
        ctx.prompt.set_enabled(not readonly)
        ctx.attach_button.set_enabled(not readonly)
        shown = [id(item) for item in images]
        if shown != ctx.attachment_row.shown:
            ctx.attachment_row.shown = shown
            ctx.attachment_row.clear()
            with ctx.attachment_row:
                for number, item in enumerate(images, 1):
                    with ui.chip(removable=True).props(f'remove-aria-label="Remove image {number}"').on(
                            'remove', lambda _, item=item: remove_image(item)).classes('attachment'):
                        ui.element('img').props(f'src="{data_url(item["media_type"], item["data"])}" alt="Image {number}"').classes(
                            'w-8 h-8 object-cover rounded')
        ctx.attachment_row.set_visibility(bool(images))
        placeholder = ('Agent revoked: read-only' if state.get('revoked') else
                       'Read-only log of MCP calls' if readonly else 'Give this agent a task')
        ctx.prompt.props(f'placeholder="{placeholder}"')
    ctx.sync_composer = sync_composer

    def render_queue():
        items = runtime.queue(state['conversation']) if state['conversation'] else []
        shown = [(item['id'], item['text'], item['images']) for item in items]
        if shown != ctx.queue_column.shown:
            ctx.queue_column.shown = shown
            ctx.queue_column.clear()
            with ctx.queue_column:
                for item in items:
                    with ui.row().classes('queued-message w-full items-center no-wrap gap-1 pl-3 pr-1 rounded bg-stone-50 text-stone-600 text-sm'):
                        ui.label(item['text'].strip() or 'Image').classes('flex-1 min-w-0 ellipsis')
                        if item['images']:
                            ui.label(f'{item["images"]} image{"s" * (item["images"] > 1)}').classes('shrink-0')
                        ui.button('Send now', on_click=lambda _, item=item: protect(lambda: queued_now(item))).props(
                            'flat dense no-caps size=sm').mark('send_queued')
                        ui.button(icon='close', on_click=lambda _, item=item: protect(lambda: remove_queued(item))).props(
                            'flat round dense size=sm aria-label="Remove queued message"').mark('remove_queued')
        ctx.queue_column.set_visibility(bool(items))

    async def remove_queued(item):
        runtime.dequeue(await actor(), item['id'])
        render_queue()

    async def queued_now(item):
        agent_id, conversation_id = state['agent'], state['conversation']
        current = await actor()
        await runtime.send_now(current, agent_id, conversation_id, item['id'])
        state['activity_token'] = None
        await redraw(current, conversation_id)
        await histories()

    def remove_image(item):
        images = state['attachments'].get((state['agent'], state['conversation']), [])
        if item in images:
            images.remove(item)
        sync_composer()

    async def attach_images(files):
        if state.get('readonly'):
            ctx.image_upload.reset()
            return
        images = state['attachments'].setdefault((state['agent'], state['conversation']), [])
        for file in files:
            data = await file.read()
            try:
                validate_images([*((i['media_type'], i['data']) for i in images), (file.content_type, data)])
            except ValueError as exc:
                ui.notify(str(exc), type='negative')
                continue
            images.append({'media_type': file.content_type, 'data': data})
        ctx.image_upload.reset()
        sync_composer()
    ctx.attach_images = attach_images

    ctx.prompt.on_value_change(lambda _: sync_composer())
    sync_composer()
    ctx.sync_run_details()
    rendered_parts = []
    rendered_conversation = None
    render_generation = 0
    history_generation = 0
    picked = None  # (history_generation, conversation) of the pick being read; outdated once the generation moves on
    ctx.selection_lock = asyncio.Lock()
    # The whole history of the shown conversation; rendered_parts holds the blocks from window_start to its end.
    history_blocks = []  # (kind, content), their keys, their message times
    window_start = 0
    settled_generation = 0  # the last render that ran to its end: earlier messages wait while one is running
    earlier_button = None
    ui.add_body_html(EARLIER_JS)

    def card_content(card):
        # Only an open card has content: closed ones would send up to 16 KB each that nobody reads.
        card.clear()
        if card.value:
            with card:
                ui.label(clip_middle(json.dumps(card.tool_event.get('content'), ensure_ascii=False, default=str))).classes(
                    'whitespace-pre-wrap font-mono text-xs break-all')

    def activity(event, card=None):
        if card is None:
            with ctx.transcript:
                card = ui.expansion(tool_label(event), icon=tool_icon(event)).classes(
                    'w-full min-w-0 bg-stone-50 rounded')
            card.on_value_change(lambda e: e.value and card_content(e.sender))
        else:
            card.set_text(tool_label(event))
            card.props(f'icon={tool_icon(event)}')
        card.tool_event = event
        card_content(card)
        return card

    def build_block(index):
        (kind, content), stamp = history_blocks[0][index], history_blocks[2][index]
        return activity(content) if kind == 'activity' else message(kind, content, stamp)

    def message_actions():
        # Edit only on the last human message, Retry only on the last message when it is an agent reply.
        readonly = bool(state.get('readonly'))
        parts = history_blocks[0]
        spoken = [index for index, (kind, _) in enumerate(parts) if kind in ('human', 'agent')]
        last_human = next((index for index in reversed(spoken) if parts[index][0] == 'human'), None)
        for index, (_, _, element) in enumerate(rendered_parts, window_start):
            if parts[index][0] not in ('human', 'agent'):
                continue
            if parts[index][0] == 'human':
                element.edit.set_visibility(not readonly and index == last_human)
            else:
                element.retry_text = parts[last_human][1] if last_human is not None and last_human < index else next(
                    (parts[i][1] for i in reversed(spoken) if i < index and parts[i][0] == 'human'), '')
                element.retry.set_visibility(not readonly and index == spoken[-1] and bool(element.retry_text))

    def show_earlier_button(replace=False):
        nonlocal earlier_button
        if earlier_button and not earlier_button.is_deleted and (replace or not window_start):
            earlier_button.delete()
        if window_start and (not earlier_button or earlier_button.is_deleted):
            with ctx.transcript:
                earlier_button = ui.button('Show earlier messages', icon='expand_less').props('flat no-caps').classes(
                    'earlier-messages w-full').mark('earlier_messages')
            earlier_button.move(target_index=0)
            earlier_button.on('click', lambda: protect(load_earlier),
                              js_handler='(e) => { dsKeepPlace(e.currentTarget); emit(); }')

    async def load_earlier():
        nonlocal window_start
        await actor()
        if not window_start or settled_generation != render_generation or state['conversation'] != rendered_conversation:
            return
        start = max(0, window_start - PAGE)
        children = ctx.transcript.default_slot.children
        count = len(children)
        older = [(history_blocks[1][index], history_blocks[0][index][1], build_block(index))
                 for index in range(start, window_start)]
        for position, element in enumerate(children[count:]):  # built at the end, shown above the loaded ones
            element.move(target_index=position)
        rendered_parts[:0] = older
        window_start = start
        show_earlier_button(replace=True)
        message_actions()
        ui.run_javascript('setTimeout(() => window.dsSweep?.(), 50)')

    def show_image(url):
        with client:
            with ui.dialog() as dialog, ui.card().style('width:900px;max-width:90vw'):
                ui.element('img').props(f'src="{url}" alt="Image"').classes('chat-image-large w-full')
                with ui.row().classes('w-full justify-end'):
                    ui.button('Close', on_click=dialog.close).props('flat')
            dialog.on('hide', lambda: not dialog.is_deleted and dialog.delete())
            dialog.open()

    def edit(text):
        # Fill the composer; the input event lets the draft saver store it like typed text.
        ctx.prompt.set_value(text)
        ui.run_javascript('const t = document.querySelector(".composer textarea"); if (t) { t.focus(); t.dispatchEvent(new Event("input", {bubbles: true})); }')

    async def retry_run(operation_id):
        current = await actor()
        conversation_id = state['conversation']
        await runtime.resume(current, operation_id, wait=False)
        state['activity_token'] = None
        if state['conversation'] == conversation_id:
            await redraw(current, conversation_id)
            await histories()

    async def open_settings(target, message=''):
        # Provider credentials and addresses are root-only; everyone else can still pick another provider or model.
        if target == 'provider' and identity.get('type') == 1:
            await ctx.provider_dialog()
        else:
            await ctx.configure_agent(settings_tab(message))

    def failure(run):
        with ui.column().classes('w-full min-w-0 gap-1 rounded bg-red-1 text-red-10 p-3').props('role=alert').mark(
                'run_failure') as card:
            ui.label('This run failed. ' + run['message']).classes('text-sm whitespace-pre-wrap break-words')
            with ui.row().classes('items-center gap-2'):
                if not state.get('readonly') and not state.get('imported'):
                    ui.button('Retry', icon='refresh', on_click=lambda: protect(lambda: retry_run(run['id']))).props(
                        'flat dense no-caps').mark('retry_run')
                if run['settings'] and not state.get('revoked'):
                    ui.button('Open settings', icon='tune', on_click=lambda: protect(
                        lambda: open_settings(run['settings'], run['message']))).props('flat dense no-caps').mark('open_settings')
        return card

    def message(kind, content, stamp=None):
        if kind == 'failure':
            with ctx.transcript:
                return failure(content)
        with ctx.transcript:
            if kind == 'notice':
                return ui.label(content).classes('w-full text-center text-sm text-stone-500').props('role=status')
            if kind == 'images':
                with ui.chat_message(name='You', sent=True).classes('w-full max-w-full'):
                    with ui.row().classes('gap-2') as row:
                        for media_type, encoded in content:
                            url = f'data:{media_type};base64,{encoded}'
                            thumb = ui.element('img').props(f'src="{url}" alt="Open image" role="button" tabindex="0"').classes(
                                'chat-image w-28 h-28 object-cover rounded cursor-pointer')
                            thumb.on('click', lambda _, url=url: show_image(url))
                            thumb.on('keydown.enter', lambda _, url=url: show_image(url))
                            thumb.on('keydown.space.prevent', lambda _, url=url: show_image(url))
                return row
            with ui.chat_message(name='You' if kind == 'human' else 'Agent', sent=kind == 'human').classes(
                    'w-full max-w-full') as chat:
                if kind == 'agent':
                    element = ui.markdown(content, extras=['tables', 'fenced-code-blocks'], sanitize=True).classes(
                        'markdown w-full')
                else:
                    element = ui.label(content).classes('whitespace-pre-wrap break-words')
                # The stamp slot renders inside the same bubble as one trailing line.
                with chat.add_slot('stamp'), ui.row().classes('msg-actions items-center gap-0 no-wrap'):
                    element.time = ui.label().classes('msg-time text-xs').props(f'data-ts="{stamp or ""}"')
                    element.copy = ui.button(icon='content_copy', color=None).props(
                        'flat dense round size=xs aria-label="Copy message"').on(
                        'click', js_handler='(e) => window.dsCopy?.(e.currentTarget, e.currentTarget.dataset.raw)')
                    element.copy._props['data-raw'] = content
                    if kind == 'human':
                        element.edit = ui.button(icon='edit', color=None, on_click=lambda: edit(element.copy._props['data-raw'])).props(
                            'flat dense round size=xs aria-label="Edit message"')
                    else:
                        element.retry = ui.button(icon='refresh', color=None, on_click=lambda: protect(
                            lambda: send(element.retry_text))).props('flat dense round size=xs aria-label="Retry reply"')
                return element

    def reset_run_details():
        ctx.conversation_card.props(remove='data-operation-id')
        ctx.status_label.set_text('')
        ctx.status_label.props(remove='data-operation-id')
        ctx.reference.set_text('')
        ctx.budget_label.set_text('')
        ctx.context_label.set_text('')
        ctx.compaction_status.set_text('')
        ctx.compaction_summary_meta.set_text('')
        ctx.compaction_summary_text.set_text('')
        ctx.trace.clear()

    def show_trace(runs):
        def run_rows(run):
            ui.label(trace_header(run)).classes('text-xs font-medium')
            for failed, text in trace_rows(run):
                with ui.row().classes('items-center gap-1 no-wrap'):
                    ui.icon('error_outline' if failed else 'check_circle', color='negative' if failed else 'positive').classes('text-sm')
                    ui.label(text).classes('text-xs min-w-0 break-words')
        with ctx.trace:
            run_rows(runs[-1])
            if runs[:-1]:
                with ui.expansion('Previous runs').props('dense').classes('w-full text-xs'):
                    for run in reversed(runs[:-1]):
                        ui.label(time.strftime('%d %b %H:%M', time.localtime(run['created']))).classes('text-xs text-stone-500')
                        run_rows(run)

    def reading():
        # Extra read permission only while a revoked agent's conversations are shown.
        return {'revoked': True} if state.get('revoked') else {}

    def chosen():
        """What the conversation select stands for: the picked one while it is being read, else the shown one."""
        return picked[1] if picked and picked[0] == history_generation else state['conversation']

    async def redraw(current, conversation_id):
        """Read the shown conversation again and draw it, unless another one is shown by the time it is read."""
        restored = await runtime.restore(current, conversation_id, **reading())
        if not client.is_deleted and state['conversation'] == conversation_id:
            await ctx.render_history(restored)

    listed = {'token': None, 'at': 0}  # what the last poll compared its list with

    async def histories(renew=True):
        current = await actor(renew=renew)
        if state['agent']:
            rows = await runtime.conversations(current, state['agent'], **reading())
            listed['token'] = None  # this may be a state that no poll has seen: the next one compares anew
            options = {row['id']: (MARKERS[key][0] + ' ' if (key := activity_marker(row, runtime.queued)) else '') + row['title']
                       + (' · Pinned' if row['pinned'] else '') + ' · ' + relative_date(row['activity']) for row in rows}
            state['pinned'] = {row['id'] for row in rows if row['pinned']}
            ctx.pin_button.set_text('Unpin' if state['conversation'] in state['pinned'] else 'Pin')
            # Keep numeric select values stable when only activity ordering changes.
            if ctx.history_select.options != options:
                ctx.history_select.set_options(options, value=chosen() if chosen() in options else state['conversation'])

    async def show_agent(agent_id, *, close_navigation=True):
        state['requested_agent'] = agent_id
        async with ctx.selection_lock:
            if state['requested_agent'] != agent_id:
                return
            ctx.details_menu.close()
            ctx.run_details_menu.close()
            ctx.agent_heading.disable()
            ctx.tree.classes('pointer-events-none opacity-50').props('aria-disabled=true')
            try:
                gone = next((row for row in state['data'].get('revoked', []) if row['id'] == agent_id), None)
                if gone:
                    await render_revoked(gone, close_navigation=close_navigation)
                else:
                    await render_agent(agent_id, close_navigation=close_navigation)
            finally:
                ctx.agent_heading.set_enabled(bool(state['agent']) and not state.get('revoked'))
                ctx.tree.classes(remove='pointer-events-none opacity-50').props(remove='aria-disabled')
    ctx.show_agent = show_agent

    def draft_key(conversation_id=None, agent_id=None):
        return f'dirigentenstab.draft.{identity["userid"]}.{conversation_id or "agent:" + str(agent_id or state["agent"]) + ":new"}'

    async def restore_draft():
        # Apply the browser-stored draft for this conversation unless the composer already has text or the target moved on.
        key = draft_key(state['conversation'])
        try:
            text = await ui.run_javascript(f'dsDraft.open({json.dumps(key)})')
        except TimeoutError:
            return
        if text and key == draft_key(state['conversation']) and not ctx.prompt.value:
            ctx.prompt.set_value(text)

    async def open_conversation(agent_id, conversation_id):
        save_setting(service.store, f'last_conversation:{identity["userid"]}:{agent_id}', conversation_id)
        await show_agent(agent_id)
    ctx.open_conversation = open_conversation

    def remember_conversation(conversation_id):
        save_setting(service.store, f'last_conversation:{identity["userid"]}:{state["agent"]}', conversation_id or '')

    def sync_url(skill_id=None):
        # Keep the main pane target in the query string so a reload restores it; ids only, never secrets.
        query = ({'skill': skill_id} if skill_id else {'vm': state['current_vm'], 'mode': ctx.terminal_mode.value}
                 if state.get('current_vm') else {'agent': state['agent']} | ({'view': 'terminal'} if state.get('terminal_agent') else {})
                 if state['agent'] else {})
        ui.run_javascript('history.replaceState(null, "", ' + json.dumps('?' + urlencode(query)) + ')')
    ctx.sync_url = sync_url

    async def render_revoked(row, *, close_navigation=True):
        """Read-only conversations of a revoked agent: no agent menu, composer, terminal or new conversation."""
        nonlocal history_generation
        current = await actor()
        await service.authorize(current, row['id'], include_disabled=True)
        ctx.leave_agent_terminal()
        ctx.set_console_src()
        ctx.terminal_pane.set_visibility(False)
        ctx.conversation_controls.set_visibility(True)
        ctx.conversation_card.set_visibility(True)
        state['drafts'][(state['agent'], state['conversation'])] = ctx.prompt.value or ''
        history_generation += 1
        state.update(agent=row['id'], conversation=None, current_vm=None, imported=False, readonly=True, revoked=True,
                     active_operation=None, busy=False, activity_token=None)
        ctx.prompt.set_value('')
        ctx.sync_url()
        ctx.view_toggle.set_visibility(False)
        ctx.new_button.set_visibility(False)
        ctx.agent_heading.set_text('Revoked · ' + agent_label(row))  # first, so a phone still shows it
        ctx.details.clear()
        ctx.tree.props['selected'] = 'revoked:' + row['id']
        ctx.tree.update()
        if close_navigation:
            ctx.close_drawer()
        sync_composer()
        render_queue()
        reset_run_details()
        ctx.sync_run_details()
        ctx.transcript.clear()
        await histories()
        remembered = service.store.one('SELECT value FROM platform_settings WHERE name=?',
                                       (f'last_conversation:{identity["userid"]}:{row["id"]}',))
        conversation_id = remembered['value'] if remembered else None
        if conversation_id not in ctx.history_select.options:
            conversation_id = next(iter(ctx.history_select.options), None)
        if conversation_id:
            generation = history_generation
            restored = await runtime.restore(current, conversation_id, revoked=True)
            if generation == history_generation:
                await ctx.render_history(restored)
        ctx.history_select.set_value(chosen())

    async def render_agent(agent_id, *, close_navigation=True):
        nonlocal history_generation
        ctx.leave_agent_terminal()
        ctx.set_console_src()
        state['revoked'] = False
        ctx.new_button.set_visibility(True)
        state['current_vm'] = None
        ctx.terminal_pane.set_visibility(False)
        ctx.conversation_controls.set_visibility(True)
        ctx.conversation_card.set_visibility(True)
        state['drafts'][(state['agent'], state['conversation'])] = ctx.prompt.value or ''
        ctx.prompt.disable()
        try:
            current = await actor()
            agent = await service.authorize(current, agent_id)
        finally:
            sync_composer()
        ctx.prompt.set_value(state['drafts'].get((agent_id, None), ''))
        history_generation += 1  # what was still being read belongs to the view that is left
        state.update(agent=agent_id, conversation=None, imported=False, readonly=False, active_operation=None, busy=False, indicator='Thinking…', activity_token=None)
        ctx.sync_url()
        ctx.refresh_resources()
        await ctx.refresh_shell_toggle()
        sync_composer()
        render_queue()
        reset_run_details()
        ctx.sync_run_details()
        ctx.transcript.clear()
        ctx.agent_heading.set_text(agent_label(agents.get(agent_id, agent)))
        ctx.tree.props['selected'] = 'agent:' + agent_id
        ctx.tree.update()
        if close_navigation:
            ctx.close_drawer()
        ctx.details.clear()
        domain = next((d for d in state['data'].get('domains', []) if d['id'] == agent['domain_id']), {})
        with ctx.details:
            with ui.row().classes('w-full min-w-0 items-center gap-3'):
                ui.label(agent_label(agents.get(agent_id, agent))).classes('text-xl font-semibold break-words')
                ui.badge('Root administrator' if agents.get(agent_id, agent).get('is_global')
                         else 'Domain administrator', color='primary')
                ui.space()
                ui.button(icon='history', on_click=lambda: protect(ctx.activity_dialog)).props('flat round aria-label="Activity"')
                ui.button(icon='ios_share', on_click=lambda: protect(ctx.export_dialog)).props(
                    'flat round aria-label="Export agent setup"').tooltip('Export agent setup')
                ui.button(icon='close', on_click=ctx.details_menu.close).props('flat round aria-label="Close agent details"')
            with ui.row().classes('w-full items-center justify-end gap-2 no-wrap'):
                ui.button('Configure', icon='tune', on_click=lambda: protect(ctx.configure_agent)).props('flat')
                if await service.subgroup_capability(agent_id):
                    ui.button('Create subgroup', icon='create_new_folder',
                              on_click=lambda: protect(ctx.subgroup_dialog)).props('outline')
            provider = next((p for p in await service.providers(current) if p['id'] == agent.get('provider_id')), {})
            ui.label('Model: ' + provider.get('name', 'No provider') + ' / ' +
                     (agent.get('model') or provider.get('default_model') or 'not configured')).classes('text-sm')
            with ui.expansion('Domain details', icon='info').classes('w-full text-sm'):
                ui.label(domain.get('path', domain.get('name', agent['domain_id']))).classes('break-all')
                ui.label('CloudStack domain: ' + agent['domain_id']).classes('break-all')
                ui.label('Administrator account: ' + agent['account_id']).classes('break-all')
                ui.label('Original agent name: ' + agent['name'])
                for user in state['data'].get('users', []):
                    if user.get('domainid') == agent['domain_id'] and user['id'] != agent.get('user_id'):
                        ui.label('Administrator: ' + user.get('username', user['id']))
            for operation in state['data'].get('pending_provisioning', []):
                if operation['parent_id'] == agent_id:
                    ui.label(f"Requires reconciliation: {operation['name']} · {operation['phase']} · "
                             f"Reference: {operation['id']}").classes('text-amber-900 break-all')
                    ui.label('Use Create subgroup with this same name to resume, or ask an administrator '
                             'to use scripts/admin.py repair-provisioning.').classes('text-sm')
        await histories()
        remembered = service.store.one('SELECT value FROM platform_settings WHERE name=?',
                                       (f'last_conversation:{identity["userid"]}:{agent_id}',))
        conversation_id = remembered['value'] if remembered else None
        if (not remembered or conversation_id) and conversation_id not in ctx.history_select.options:
            # Prefer the latest conversation a human can continue; MCP logs stay selectable but are not the default.
            logs = {row['id'] for row in service.store.all(
                'SELECT id FROM conversations WHERE agent_id=? AND mcp_key_id IS NOT NULL', (agent_id,))}
            conversation_id = next((key for key in ctx.history_select.options if key not in logs), None)
        if conversation_id:
            generation = history_generation
            restored = await runtime.restore(current, conversation_id)
            if generation == history_generation:
                await ctx.render_history(restored)
                ctx.prompt.set_value(state['drafts'].get((agent_id, conversation_id), ''))
        ctx.history_select.set_value(chosen())
        await restore_draft()
        if not state['conversation']:
            await show_recent()
        with ctx.details:
            vm_box = ui.expansion('Virtual machines', icon='dns').classes('w-full')
            with vm_box:
                ui.label('Loading…').classes('text-sm text-stone-500')

        async def load_vms():
            try:
                vms = await service.vm_overview(current, agent_id)
            except Exception as exc:
                if client.is_deleted or vm_box.is_deleted or state['agent'] != agent_id or state.get('current_vm'):
                    return
                vm_box.clear()
                with vm_box:
                    ui.label(str(diagnose(exc, agent_id=agent_id))).classes('text-sm text-amber-900')
                return
            if client.is_deleted or vm_box.is_deleted or state['agent'] != agent_id or state.get('current_vm'):
                return
            vm_box.clear()
            with vm_box:
                if not vms:
                    ui.label('No virtual machines in this scope.').classes('text-sm')
                for vm in vms:
                    ui.label(f"{vm.get('name', vm.get('id', 'VM'))} · {vm.get('state', 'Unknown')}").classes('font-medium')
                    if vm.get('address'):
                        target = (vm['username'] + '@' if vm.get('username') else '') + vm['address']
                        ui.label(f"SSH: {target} · Port {vm.get('port', 22)}").classes('text-sm break-all')
                    if vm.get('cloudstack_url'):
                        ui.link('Open VM in CloudStack', vm['cloudstack_url'], new_tab=True).props('rel="noopener noreferrer"')
        asyncio.create_task(load_vms())

    async def choose_history(event):
        nonlocal history_generation, picked
        if not event.value or event.value == chosen():
            return
        history_generation += 1  # a conversation that is still being read is no longer wanted
        if event.value == state['conversation']:  # back to the one still shown: there is nothing to read
            sync_composer()
            return
        generation, agent_id = history_generation, state['agent']
        picked = (generation, event.value)
        ctx.prompt.disable()
        try:
            restored = await runtime.restore(await actor(), event.value, **reading())
        finally:
            if picked and picked[0] == generation:
                picked = None  # read, or it failed: the select stands for what is shown again
            sync_composer()
        if generation != history_generation or agent_id != state['agent'] or client.is_deleted:
            return
        if restored['agent_id'] != state['agent']:
            raise PermissionError('Conversation belongs to another agent')
        state['drafts'][(state['agent'], state['conversation'])] = ctx.prompt.value or ''
        ctx.prompt.set_value(state['drafts'].get((state['agent'], restored['id']), ''))
        await ctx.render_history(restored)
        await restore_draft()

    async def render_history(restored):
        nonlocal rendered_conversation, render_generation, window_start, settled_generation
        render_generation += 1
        generation = render_generation
        if state['conversation'] != restored['id']:
            remember_conversation(restored['id'])
        state['conversation'] = restored['id']
        state['imported'] = bool(restored.get('imported'))
        state['readonly'] = bool(restored.get('mcp') or state.get('revoked'))
        state['active_operation'] = None
        state['busy'] = False
        state['indicator'] = 'Thinking…'
        service.store.execute(
            'INSERT INTO conversation_seen(human_id,conversation_id,seen) SELECT human_id,id,? FROM conversations WHERE id=? '
            'ON CONFLICT(human_id,conversation_id) DO UPDATE SET seen=excluded.seen', (time.time(), restored['id']))
        reset_run_details()
        if restored.get('runs'):
            run = restored['runs'][-1]
            state['active_operation'] = run['id'] if run['status'] == 'running' else None
            state['busy'] = bool(state['active_operation'])
            waiting = state['busy'] and service.store.one(
                "SELECT 1 FROM escalation_requests WHERE run_id=? AND status='pending'", (run['id'],))
            queued = run['id'] in runtime.queued
            retrying = state['busy'] and (run.get('budget') or {}).get('waiting')
            state['indicator'] = ('Queued · waiting for a free run slot' if queued else
                                  'Waiting for your decision on an escalation request' if waiting else
                                  f"Model provider unavailable · waiting to retry (attempt {retrying['attempt']})"
                                  if retrying else 'Thinking…')
            reason = (run.get('budget') or {}).get('reason')
            label = ('Blocked / paused' if run['status'] == 'reconciliation' else 'Stopped' if reason == 'stopped' else 'Blocked / paused' if run['status'] == 'interrupted'
                     else 'Queued' if queued else run['status'].capitalize())
            pause_reason = (run.get('budget') or {}).get('pause_reason')
            ctx.status_label.set_text(label + (' · ' + str(pause_reason) if pause_reason else ''))
            ctx.status_label.props(f'data-operation-id="{run["id"]}"')
            ctx.conversation_card.props(f'data-operation-id="{run["id"]}"')
            ctx.reference.set_text('Reference: ' + run['id'])
            if run.get('budget'):
                show_budget(run['budget'])
                if run['budget'].get('compactions'):
                    ctx.compaction_status.set_text('Context compacted.')
            show_trace(restored['runs'])
        elif state['imported']:
            ctx.status_label.set_text('Imported history is read-only. Sending starts a new conversation.')
        if compaction := restored.get('compaction'):
            ctx.compaction_summary_meta.set_text(f"Covered {compaction['covered_messages']} messages")
            ctx.compaction_summary_text.set_text(compaction['summary'])
        sync_composer()
        render_queue()
        ctx.sync_run_details()
        requests = service.store.all(
            'SELECT id,run_id,call_id,status FROM escalation_requests WHERE conversation_id=? ORDER BY created',
            (restored['id'],))
        parts, keys, count, times, stamps = [], [], 0, [], []
        stamped = iter(stamps)
        blocks = one_card_per_call(
            (kind, content, key, next(stamped) if kind in ('human', 'agent') else None)
            for kind, content, key in with_escalation_notices(history_parts(restored, stamps), requests))
        for kind, content, key, stamp in blocks:
            parts.append((kind, content))
            times.append(stamp)
            if kind == 'activity':
                key = (kind, content.get('operation_id'), content.get('call_id', content.get('name')))
            elif not key:
                key, count = (kind, count), count + 1
            keys.append(key)
        run = restored['runs'][-1] if restored.get('runs') else None
        if run and run['status'] == 'failed' and (error := (run.get('budget') or {}).get('error')):
            parts.append(('failure', error | {'id': run['id']}))
            times.append(None)
            keys.append(('failure', run['id'], error['message']))
        same = rendered_conversation == restored['id'] and bool(ctx.transcript.default_slot.children)
        needle = target = None
        if (jump := state.get('jump')) and jump[0] == restored['id']:
            needle = jump[1]
            if needle.strip().casefold() not in restored['title'].casefold():  # a title hit opens at the end
                target = search_hit(parts, needle)
        history_blocks[:] = parts, keys, times
        first = page_start(keys, [part[0] for part in rendered_parts] if same else [], target)
        rendered_keys = [part[0] for part in rendered_parts]
        common = next((i for i, pair in enumerate(zip(rendered_keys, keys[first:], strict=False)) if pair[0] != pair[1]),
                      min(len(keys) - first, len(rendered_keys)))
        rebuild = not same or common < len(rendered_parts)
        offset = None
        if rebuild:
            if rendered_conversation == restored['id'] and not ctx.autoscroll.value:
                try:
                    offset = await ui.run_javascript(
                        f'getHtmlElement({ctx.transcript_scroll.id})?.querySelector(".q-scrollarea__container")?.scrollTop')
                except TimeoutError:
                    offset = None
                if client.is_deleted or generation != render_generation or state['conversation'] != restored['id']:
                    return
            ctx.transcript.clear()
            rendered_parts.clear()
        window_start = first
        rendered_conversation = restored['id']
        show_earlier_button()
        changed = rebuild
        for index, ((kind, content), key) in enumerate(zip(parts[first:], keys[first:], strict=True)):
            if index < len(rendered_parts):
                _, previous, element = rendered_parts[index]
                if previous == content:
                    continue
                if kind == 'activity':
                    activity(content, element)
                elif kind == 'agent':
                    element.set_content(content)
                else:
                    element.set_text(content)
                if kind in ('human', 'agent'):
                    element.copy._props['data-raw'] = content
                    element.copy.update()
                rendered_parts[index] = (key, content, element)
            else:
                rendered_parts.append((key, content, build_block(first + index)))
            changed = True
            if index % 20 == 0:
                await asyncio.sleep(0)
                if client.is_deleted or generation != render_generation or state['conversation'] != restored['id']:
                    return
        message_actions()
        settled_generation = generation
        box = f'getHtmlElement({ctx.transcript_scroll.id})?.querySelector(".q-scrollarea__container")'
        if needle is not None:
            state.pop('jump', None)
        if target is not None:
            hit = rendered_parts[target - first][2]
            ui.run_javascript(
                f'requestAnimationFrame(() => {{ const c = {box}, e = getHtmlElement({hit.id}); if (c && e) dsHold(c, () =>'
                ' c.scrollTop += (e.closest(".q-message") || e).getBoundingClientRect().top - c.getBoundingClientRect().top); })'
            )
        elif not same:  # an opened conversation shows its newest messages
            ui.run_javascript(
                f'requestAnimationFrame(() => {{ const c = {box}; if (c) dsHold(c, () => c.scrollTop = c.scrollHeight); }})')
        elif ctx.autoscroll.value:
            # A redraw that changed nothing only follows someone who is still at the end: not someone reading a
            # search hit or earlier messages.
            stay = '' if changed else ' && c.scrollHeight - c.clientHeight - c.scrollTop < 200'
            ui.run_javascript(f'requestAnimationFrame(() => {{ const c = {box}; if (c{stay}) c.scrollTop = c.scrollHeight; }})')
        elif offset:
            ui.run_javascript(f'requestAnimationFrame(() => {{ const c = {box}; if (c) c.scrollTop = {offset}; }})')
        ui.run_javascript('setTimeout(() => window.dsSweep?.(), 50)')  # fill new times and code-copy buttons now
        state['activity_token'] = None
    ctx.render_history = render_history
    ctx.redraw = redraw

    notified = {'runs': None, 'pending': None, 'unread': None}
    ui.add_body_html("<script>document.addEventListener('visibilitychange', () => emitEvent('tab_hidden', document.hidden));</script>")
    ui.on('tab_hidden', lambda event: state.update(hidden=event.args is True))

    async def poll_activity():
        if client.is_deleted or not state['agent'] or state['submitting']:
            return
        agent_id, conversation_id = state['agent'], state['conversation']
        try:
            current = await actor(renew=False)
            await ctx.refresh_escalations(current)
            rows = conversation_activity(service.store, current['userid'], list(agents))
            selected = next((row for row in rows if row['id'] == conversation_id), None)
            if selected:
                # Nobody sees the progress of a run in a hidden tab: redraw it rarely there. Its end, and the tab
                # becoming visible again, still count at once.
                unseen = state.get('hidden') and selected['status'] == 'running'
                decisions = tuple((row['id'], row['status'], row['updated']) for row in ctx.escalation_rows
                                  if row['conversation_id'] == conversation_id)
                activity_token = (selected['operation_id'], selected['status'],
                                  selected['updated'] // LIST_SECONDS if unseen else selected['updated'], decisions,
                                  selected['operation_id'] in runtime.queued,
                                  tuple(item['id'] for item in runtime.queue(conversation_id)))
                if activity_token != state['activity_token']:
                    restored = await runtime.restore(current, conversation_id)
                    if state['agent'] == agent_id and state['conversation'] == conversation_id:
                        await ctx.render_history(restored)
                        state['activity_token'] = activity_token
                        selected['seen'] = time.time()  # drawing it marked it so
            # Asking CloudStack for the list again is only worth it when it would show something else, or for its
            # relative times. Everything new still passes that permission check before it is shown or notified.
            titles = service.store.all('SELECT id,title,pinned FROM conversations WHERE human_id=? AND agent_id=? ORDER BY id',
                                       (current['userid'], agent_id))
            token = (agent_id, titles, sorted((row['id'], row['operation_id'], row['status'], activity_marker(row, runtime.queued))
                                              for row in rows))
            outdated = token != listed['token'] or time.monotonic() - listed['at'] >= LIST_SECONDS
            if outdated and not selected and conversation_id and conversation_id not in {row['id'] for row in await runtime.conversations(
                    current, agent_id, **reading())} and state['conversation'] == conversation_id:
                await leave_deleted(renew=False)  # deleted from another browser session
                return
            if outdated:
                await histories(renew=False)
                listed.update(token=token, at=time.monotonic())
            markers = [(row['agent_id'], activity_marker(row)) for row in rows if row['id'] != conversation_id]
            attention = {agent: 'blocked' if (agent, 'blocked') in markers else 'unread'
                         for agent, marker in markers if marker in ('blocked', 'unread')}
            activity = {agent: {'updated': max(row['updated'] or 0 for row in rows if row['agent_id'] == agent),
                                'attention': attention.get(agent)} for agent in {row['agent_id'] for row in rows}}
            changed_activity = activity != state.get('activity')
            state['activity'] = activity
            ctx.sync_tree_activity(attention, changed_activity)
            runs = {row['id']: (row['operation_id'], row['status']) for row in rows}
            pending = sorted(row['id'] for row in ctx.escalation_rows if row['status'] == 'pending')
            events = []
            if notified['runs'] is not None:
                events = [{'tag': f'run:{row["operation_id"]}:{row["status"]}', 'title': 'Run ' + ('paused' if row['status'] == 'interrupted' else row['status']),
                           'body': row['title'], 'agent': row['agent_id'], 'conversation': row['id']}
                          for row in rows if row['status'] in ('completed', 'failed', 'interrupted') and runs[row['id']] != notified['runs'].get(row['id'])]
                if len(pending) > len(notified['pending']) and not ctx.push_device:  # push already tells this device
                    events.append({'tag': 'escalation:' + ','.join(pending), 'title': 'Escalation request waiting',
                                   'body': f'{len(pending)} pending', 'agent': None, 'conversation': None})
            unread = sum(activity_marker(row) in ('unread', 'blocked') for row in rows)
            if events or unread != notified['unread']:
                ui.run_javascript(f'{NOTIFY_JS}({json.dumps(events)}, {unread})')
            notified.update(runs=runs, pending=pending, unread=unread)
        except Exception:
            # Authentication redirects through actor; transient refresh failures retry next tick.
            return

    async def delete_conversation():
        conversation_id = state['conversation']
        if not conversation_id:
            return
        title = next((row['title'] for row in await runtime.conversations(await actor(), state['agent'])
                      if row['id'] == conversation_id), 'this conversation')
        with ui.dialog() as dialog, ui.card():
            ui.label(f'Permanently delete "{title}" and its history? This cannot be undone.').classes('break-words')
            with ui.row().classes('w-full justify-end'):
                ui.button('Cancel', on_click=lambda: dialog.submit(False)).props('flat')
                ui.button('Delete', color='negative', on_click=lambda: dialog.submit(True)).mark('confirm_delete')
        confirmed = await dialog
        if not dialog.is_deleted:
            dialog.delete()
        if not confirmed:
            return
        ctx.run_details_menu.close()
        try:
            await runtime.delete_conversation(await actor(), conversation_id)
        except (ValueError, PermissionError) as exc:
            ui.notify(str(exc), type='negative')
            return
        state['drafts'].pop((state['agent'], conversation_id), None)
        state['attachments'].pop((state['agent'], conversation_id), None)
        if state['conversation'] == conversation_id:
            await leave_deleted()

    async def rename_conversation():
        conversation_id = state['conversation']
        if not conversation_id:
            return
        title = next((row['title'] for row in await runtime.conversations(await actor(), state['agent'])
                      if row['id'] == conversation_id), '')
        with ui.dialog() as dialog, ui.card().classes('w-full'):
            field = ui.input('Title', value=title).props('autofocus maxlength=80').classes('w-full').mark('rename_title')
            field.on('keydown.enter', lambda: dialog.submit(field.value))
            with ui.row().classes('w-full justify-end'):
                ui.button('Cancel', on_click=lambda: dialog.submit(None)).props('flat')
                ui.button('Rename', on_click=lambda: dialog.submit(field.value)).mark('confirm_rename')
        new_title = await dialog
        if not dialog.is_deleted:
            dialog.delete()
        if new_title is None:
            return
        ctx.run_details_menu.close()
        try:
            await runtime.rename_conversation(await actor(), conversation_id, new_title)
        except (ValueError, PermissionError) as exc:
            ui.notify(str(exc), type='negative')
            return
        await histories()

    async def pin_conversation():
        conversation_id = state['conversation']
        if not conversation_id:
            return
        ctx.run_details_menu.close()
        await runtime.pin_conversation(await actor(), conversation_id, conversation_id not in state['pinned'])
        await histories()
        ctx.sync_run_details()

    async def export_history(fmt):
        conversation_id = state['conversation']
        if not conversation_id:
            return
        ctx.run_details_menu.close()
        restored = await runtime.restore(await actor(), conversation_id, **reading())
        agent = agents.get(restored['agent_id']) or next(
            (row for row in state['data'].get('revoked', []) if row['id'] == restored['agent_id']), None)
        content = export_conversation(restored, fmt=fmt, agent_name=agent_label(agent) if agent else None,
                                      redact_fn=service.redact)
        slug = re.sub(r'[^a-zA-Z0-9._-]+', '-', (restored.get('title') or 'conversation').strip().lower()).strip('.-')[:60]
        ext = 'md' if fmt == 'markdown' else 'json'
        ui.download(content.encode(), f'{slug or "conversation"}.{ext}')

    async def compact_conversation():
        conversation_id, agent_id, generation = state['conversation'], state['agent'], history_generation
        if not conversation_id or state.get('compacting'):
            return
        state['compacting'] = True
        ctx.sync_run_details()
        try:
            result = await runtime.compact_now(await actor(), conversation_id)
            if client.is_deleted:
                return
            ui.notify(f"Compacted {result['covered_messages']} of {result['total_messages']} messages.", type='positive')
            if (generation == history_generation and state['agent'] == agent_id
                    and state['conversation'] == conversation_id):
                restored = await runtime.restore(await actor(), conversation_id)
                if (not client.is_deleted and generation == history_generation
                        and state['agent'] == agent_id and state['conversation'] == conversation_id):
                    await ctx.render_history(restored)
        finally:
            state['compacting'] = False
            if not client.is_deleted:
                ctx.sync_run_details()

    async def search_messages(initial_query='', all_agents=False):
        ctx.run_details_menu.close()
        agent_id = state['agent']
        with ui.dialog() as dialog, ui.card().classes('w-full max-w-xl min-w-0'):
            field = ui.input('Search messages', value=initial_query or '').props('autofocus clearable').classes('w-full').mark('search_query')
            all_switch = ui.checkbox('All visible agents', value=bool(all_agents or not agent_id)).props('dense').mark('search_all_agents')
            if not agent_id:
                all_switch.disable()
            progress = ui.label('').classes('text-sm text-stone-600').props('role=status').mark('search_progress')
            results = ui.list().props('dense').classes('w-full min-w-0 max-h-96 overflow-y-auto overflow-x-hidden').mark('search_results')
            search_state = {'task': None, 'shown': 0}

            def add_result(row, use_all):
                with ui.item(on_click=lambda row=row: dialog.submit((row['agent_id'], row['id']))).props('clickable').classes('min-w-0').mark('search_result'):
                    with ui.item_section().classes('min-w-0'):
                        with ui.row().classes('w-full min-w-0 items-center gap-2 no-wrap'):
                            ui.item_label(row['title']).classes('min-w-0 flex-1 truncate')
                            if use_all:
                                agent = agents.get(row['agent_id']) or next(
                                    (a for a in state['data'].get('revoked', []) if a['id'] == row['agent_id']), None)
                                ui.item_label(agent_label(agent) if agent else row['agent_id']).props('caption').classes('min-w-0 max-w-[45%] truncate')
                        ui.item_label(row['snippet']).props('caption').classes('ellipsis')

            def cancel():
                if task := search_state['task']:
                    search_state['task'] = None
                    task.cancel()

            def changed():
                cancel()
                results.clear()
                progress.set_text('')

            async def run():
                changed()
                query, use_all = field.value or '', bool(all_switch.value or not agent_id)
                if not query.strip():
                    return
                current = await actor()
                search_state['shown'] = 0

                def show(found, searched, total):
                    if dialog.is_deleted or search_state['task'] is not task:
                        return
                    with results:
                        for row in found[search_state['shown']:]:
                            add_result(row, use_all)
                    search_state['shown'] = len(found)
                    progress.set_text(f'Searching… {searched} of {total} conversations')

                async def search():
                    searched = [0, 0]

                    def step(found, done, total):
                        searched[:] = done, total
                        show(found, done, total)

                    found = await runtime.search_messages(current, agent_id, query, all_agents=use_all, on_progress=step)
                    if dialog.is_deleted or search_state['task'] is not task:
                        return
                    done, total = searched
                    progress.set_text(f'Searched {total} conversations.' if done >= total else
                                      f'Showing the first {len(found)} matches from {done} of {total} conversations; '
                                      'narrow the query to search further.')
                    if not found:
                        with results:
                            ui.label('No matches.').classes('text-sm text-stone-600')

                cancel()  # another run may have started while the session was checked
                progress.set_text('Searching…')
                task = search_state['task'] = asyncio.create_task(search())
                try:
                    await task
                except asyncio.CancelledError:
                    if not task.cancelled() or asyncio.current_task().cancelling():
                        raise

            field.on_value_change(changed)
            field.on('keydown.enter', lambda: protect(run))
            all_switch.on_value_change(lambda: protect(run))
            with ui.row().classes('w-full justify-end'):
                ui.button('Close', on_click=lambda: dialog.submit(None)).props('flat')
                ui.button('Search', on_click=lambda: protect(run)).mark('run_search')
        dialog.on('hide', cancel)
        if (initial_query or '').strip():
            ui.timer(0.01, lambda: protect(run), once=True)
        picked = await dialog
        cancel()
        if not dialog.is_deleted:
            dialog.delete()
        if picked:
            target_agent, conv_id = picked
            state['jump'] = (conv_id, field.value or '')  # render_history loads and shows the matching message
            if (target_agent == state['agent'] and not state.get('current_vm')
                    and not state.get('terminal_agent') and conv_id in ctx.history_select.options):
                shown = conv_id == state['conversation']
                ctx.history_select.set_value(conv_id)  # also drops another one that is still being read
                if shown:  # picking the shown one draws nothing
                    await redraw(await actor(), conv_id)
            else:
                await ctx.open_conversation(target_agent, conv_id)
    ctx.search_messages = search_messages

    async def show_recent(renew=True):
        """Empty new conversation: the agent's five latest conversations as quick links."""
        nonlocal rendered_conversation
        agent_id, generation = state['agent'], history_generation
        rendered_conversation = None
        rows = (await runtime.conversations(await actor(renew=renew), agent_id))[:5]
        if client.is_deleted or generation != history_generation or state['agent'] != agent_id or state['conversation'] or state['submitting']:
            return
        with ctx.transcript:
            for row in rows:
                ui.button(f"{row['title']} · {relative_date(row['activity'])}",
                          on_click=lambda row=row: ctx.history_select.set_value(row['id'])
                          ).props('flat no-caps align=left').classes('w-full').mark('recent_conversation')

    async def leave_deleted(renew=True):
        """Switch to another remaining conversation of this agent, else the new-conversation state."""
        await new_conversation(renew)
        await histories(renew)
        rows = await runtime.conversations(await actor(renew=renew), state['agent'])
        logs = {row['id'] for row in service.store.all(
            'SELECT id FROM conversations WHERE agent_id=? AND mcp_key_id IS NOT NULL', (state['agent'],))}
        if remaining := next((row['id'] for row in rows if row['id'] not in logs), None):
            ctx.history_select.set_value(remaining)

    async def new_conversation(renew=True):
        nonlocal history_generation
        history_generation += 1
        generation, agent_id = history_generation, state['agent']
        remember_conversation(None)
        state['drafts'][(state['agent'], state['conversation'])] = ctx.prompt.value or ''
        ctx.prompt.set_value(state['drafts'].get((state['agent'], None), '') if state['conversation'] else '')
        state.update(conversation=None, active_operation=None, busy=False, imported=False,
                     readonly=False, activity_token=None)
        sync_composer()
        render_queue()
        reset_run_details()
        ctx.sync_run_details()
        ctx.history_select.set_value(None)
        ctx.transcript.clear()
        await restore_draft()
        if generation == history_generation and agent_id == state['agent'] and not state['conversation'] and not state['submitting']:
            await show_recent(renew)

    def show_context(context):
        estimate = context.get('estimated_tokens')
        usable = context.get('usable_tokens')
        window, reserve = context.get('context_window'), context.get('response_reserve')
        if (type(estimate) is not int or estimate < 0
                or usable is not None and (type(usable) is not int or usable <= 0)
                or usable and (type(window) is not int or type(reserve) is not int)):
            ctx.context_label.set_text('Context usage unavailable for this activity.')
            ctx.sync_run_details()
            return
        if usable:
            usage = f'Context: ~{estimate:,} / {usable:,} usable tokens ({100 * estimate / usable:.1f}%)'
            usage += f' · Window {window:,} − response reserve {reserve:,}'
        else:
            usage = f'Context: ~{estimate:,} tokens · model context limit unavailable'
        if context.get('threshold_percent') is not None:
            usage += f" · Auto-compact at {context['threshold_percent']}%"
        ctx.context_label.set_text(usage + (' · ' + context['source'] if context.get('source') else ''))
        ctx.sync_run_details()

    def show_budget(budget):
        if budget.get('context'):
            show_context(budget['context'])
        ctx.budget_label.set_text(f"Requests: {budget.get('requests', 0)} · Tools: {budget.get('tool_calls', 0)}")
        ctx.sync_run_details()

    async def stop_agent():
        operation_id = state['active_operation']
        if not operation_id:
            return
        ctx.stop_button.disable()
        try:
            current = await actor()
            result = await runtime.stop(current, operation_id)
            if state['active_operation'] != operation_id:
                return
            if result['status'] == 'running':
                state['indicator'] = 'Stopping…'
                ctx.status_label.set_text('Stop requested · waiting for active work to finish')
                ctx.sync_run_details()
                return
            restored = await runtime.restore(current, state['conversation'])
            if state['active_operation'] == operation_id:
                await ctx.render_history(restored)
        finally:
            ctx.stop_button.enable()
    ctx.stop_agent = stop_agent

    async def send(retry_text=None):
        text = (retry_text if retry_text is not None else ctx.prompt.value or '').strip()
        text = text.encode(errors='replace').decode()  # half of a surrogate pair can be neither saved nor sent
        images = [] if retry_text is not None else list(state['attachments'].get((state['agent'], state['conversation']), []))
        if state['submitting'] or not state['agent'] or state.get('readonly') or not (text or images):
            return
        state['submitting'] = True
        sync_composer()
        agent_id, conversation_id = state['agent'], state['conversation']
        try:
            current = await actor()
            await service.authorize(current, agent_id)
            queueing = state['busy'] and conversation_id and ctx.queue_messages.value
            result = await (runtime.enqueue if queueing else runtime.submit)(
                current, agent_id, conversation_id, text, images=[(i['media_type'], i['data']) for i in images])
            if retry_text is None:
                state['attachments'].pop((agent_id, conversation_id), None)
                state['drafts'].pop((agent_id, conversation_id), None)
                ui.run_javascript(f'dsDraft.clear({json.dumps(draft_key(conversation_id, agent_id))})')
            if state['agent'] == agent_id and state['conversation'] == conversation_id:
                if retry_text is None:
                    ctx.prompt.set_value('')
                remember_conversation(result['conversation_id'])
                state['conversation'] = result['conversation_id']
                state['activity_token'] = None
                await redraw(current, result['conversation_id'])
                await restore_draft()
                await histories()
        finally:
            state['submitting'] = False
            sync_composer()

    ui.timer(1.0, poll_activity)
    ctx.history_select.on_value_change(lambda e: protect(lambda: choose_history(e)))

    async def open_notification(event):
        target = event.args or {}
        if target.get('agent') in agents:
            save_setting(service.store, f'last_conversation:{identity["userid"]}:{target["agent"]}', target['conversation'])
            await show_agent(target['agent'])
        elif identity.get('type') == 1:
            await ctx.open_escalations()
    ui.on('notification_open', lambda e: protect(lambda: open_notification(e)))
    ctx.new_conversation, ctx.send = new_conversation, send
    ctx.new_button.on_click(lambda: protect(new_conversation))
    ctx.delete_button.on_click(lambda: protect(delete_conversation))
    ctx.rename_button.on_click(lambda: protect(rename_conversation))
    ctx.pin_button.on_click(lambda: protect(pin_conversation))
    ctx.search_button.on_click(lambda: protect(search_messages))
    ctx.export_md_button.on_click(lambda: protect(lambda: export_history('markdown')))
    ctx.export_json_button.on_click(lambda: protect(lambda: export_history('json')))
    ctx.compact_button.on_click(lambda: protect(compact_conversation))
    ctx.send_button.on_click(lambda: protect(send))
    for combo in ('ctrl', 'meta'):
        ctx.prompt.on(f'keydown.{combo}.enter.prevent', lambda: protect(send))

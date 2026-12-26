import asyncio
import json
import re
import time

from nicegui import ui

from .metrics import Ttl, host_usage

ATTENTION = '#BB7D65'
GPU_OPERATION_SECONDS = 660  # the GPU helper ends an operation after this time
DOMAIN_LIMITS = [('VMs', 'vm', ''), ('vCPU', 'cpu', ''), ('RAM', 'memory', 'MB'), ('Primary storage', 'primarystorage', 'GB')]


def ago(seconds, *, minute='min', zero='just now', gap=' '):
    seconds = max(0, int(seconds))
    for unit, size in (('d', 86400), ('h', 3600), (minute, 60)):
        if seconds >= size:
            return f'{seconds // size}{gap}{unit} ago'
    return zero


def duration(seconds):
    return ago(seconds).removesuffix(' ago').replace('just now', '<1 min')


def number(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def size(value, unit):
    return f'{value / 1024:.1f} GB' if unit == 'MB' else f'{value} {unit}'.strip()


def domain_usage(domain):
    """(label, used text, limit text or None, percent or None) per resource; Unlimited/-1/missing limit gives no bar."""
    rows = []
    for label, key, unit in DOMAIN_LIMITS:
        used, limit = number(domain.get(key + 'total')), number(domain.get(key + 'limit'))
        if used is None:
            continue
        capped = limit is not None and limit >= 0
        rows.append((label, size(used, unit), size(limit, unit) if capped else None, min(100, 100 * used / limit) if capped and limit else None))
    return rows


def capacity_bars(status):
    """(label, percent, threshold or None); threshold only where the watchdog reports one."""
    capacity = (status or {}).get('capacity') or {}
    bars = [('CPU', capacity.get('cpu_allocated_pct'), capacity.get('cpu_threshold_pct')),
            ('RAM', capacity.get('memory_allocated_pct'), capacity.get('memory_threshold_pct')),
            ('Disk', capacity.get('local_storage_used_pct'), None)]
    return [(label, float(pct), threshold) for label, pct, threshold in bars if isinstance(pct, (int, float))]


def summary_line(status):
    bars = capacity_bars(status)
    return ' · '.join(f'{label} {pct:.0f}%' for label, pct, _ in bars) if bars else ''


def operation_title(operation):
    """'Start VM web-1' from startVirtualMachine; an older helper names neither the action nor the VM."""
    command = operation['command']
    if not command:
        return 'GPU operation ' + operation['id'][:8]
    action = re.sub(r'(?=[A-Z])', ' ', command.replace('ForVirtualMachine', '').replace('VirtualMachine', '')).capitalize()
    return f"{action} VM {operation['vm'] or '(name hidden)'}"


def build_resources(ctx):
    """Collapsible Resources section; ctx.refresh_resources() re-renders it from the status feed and selected domain."""
    state, platform = ctx.state, ctx.identity.get('type') == 1
    key = json.dumps('dirigentenstab.resources.' + str(ctx.identity.get('userid', '')))

    def bar(label, pct, threshold, text):
        over = threshold is not None and pct >= threshold
        value = max(0, min(100, round(pct)))
        with ui.column().classes('w-full gap-0'):
            ui.label(f'{label} {text}').classes('text-xs')
            with ui.element('div').classes('relative w-full bg-stone-200 rounded').style('height:6px').props(
                    f'role="progressbar" aria-label={json.dumps(label)} aria-valuenow="{value}" aria-valuemin="0" aria-valuemax="100"'):
                ui.element('div').classes('rounded' if over else 'rounded bg-stone-500').style(
                    f'height:6px;width:{min(pct, 100):.0f}%' + (f';background:{ATTENTION}' if over else ''))
                if threshold is not None:
                    ui.element('div').classes('absolute bg-stone-900').style(
                        f'top:-2px;height:10px;width:2px;left:clamp(0px, calc({threshold:.0f}% - 1px), calc(100% - 2px))')

    shown = {}
    cache = Ttl()
    gpu_loading = asyncio.Lock()
    gpu_control = bool(getattr(getattr(ctx.service, 'settings', None), 'gpu_helper_socket', ''))
    gpu_shown = gpu_control or platform  # without the helper, CloudStack shows a platform administrator the whole cards

    def render(force=False):
        status = ctx.service.platform_status() if platform else None
        caption = summary_line(status) if status and not status['stale'] and not panel.value else ''
        if shown.get('caption') != caption:
            shown['caption'] = caption
            panel.props(f'caption="{caption}"')
        if not panel.value:
            return
        agent = ctx.agents.get(state.get('agent'))
        domain = next((d for d in state.get('data', {}).get('domains', []) if agent and d['id'] == agent['domain_id']), None)
        # Rebuild only when something shown changed; relative times change at most once a minute.
        signature = json.dumps([{k: v for k, v in (status or {}).items() if k != 'updated'}, int(time.time() // 60), shown.get('hosts'),
                                domain and [domain['name'], domain_usage(domain)]], sort_keys=True, default=str)
        if not force and shown.get('signature') == signature:
            return
        shown['signature'] = signature
        body.clear()
        with body:
            if status:
                platform_section(status)
            if domain:
                ui.label(f"Domain {domain['name']}").classes('text-xs font-semibold mt-1')
                for label, used, limit, pct in domain_usage(domain):
                    if limit and pct is not None:
                        bar(label, pct, None, f'{used} of {limit}')
                    else:
                        ui.label(f'{label} {used}' + (f' of {limit}' if limit else '')).classes('text-xs')

    def platform_section(status):
        now = time.time()
        if status['stale']:
            ui.label(f"Platform status stale ({ago(now - status['updated'])})").classes('text-xs text-stone-500')
        for label, pct, threshold in capacity_bars(status):
            bar(label, pct, threshold, f'{pct:.0f}%' + (f' (limit {threshold:.0f}%)' if threshold else ''))
        for name, cpu, used, total in shown.get('hosts') or []:
            ui.label(f'{name} CPU ' + (f'{cpu:.0f}%' if cpu is not None else '?') + (
                f' · memory {used / 2**30:.1f}' + (f' of {total / 2**30:.1f}' if total else '') + ' GB' if used is not None else '')
                     ).classes('text-xs').mark('host_usage')
        for host in status.get('hosts') or []:
            up = host.get('status') == 'Up'
            ui.label(f"{'●' if up else '○'} {host.get('name')} {host.get('status')}"
                     + (f" since {duration(now - host['since'])}" if isinstance(host.get('since'), (int, float)) else '')).classes(
                'text-xs').style(f'color:{"inherit" if up else ATTENTION}')
        vms = status.get('system_vms') or []
        if vms:
            ui.label('System VMs: ' + ', '.join(f"{v.get('type')} {v.get('state')}" for v in vms)).classes('text-xs break-words')
        if (status.get('secondary_nfs') or {}).get('stuck'):
            ui.label('Secondary NFS stuck').classes('text-xs').style(f'color:{ATTENTION}')
        for issue in (status.get('issues') or [])[:5]:
            ui.label(str(issue)).classes('text-xs').style(f'color:{ATTENTION}')
        for action in (status.get('actions') or [])[-3:][::-1]:
            ui.label(f"{action.get('action')} · {ago(now - action['at'])}").classes('text-xs text-stone-600 break-words').tooltip(
                str(action.get('result', '')))

    def render_gpus(result):
        now = time.time()
        # The buttons keep their focus: rebuild only when something shown changed.
        signature = json.dumps([result, [duration(now - o['updated']) for o in result.get('operations', [])]])
        if shown.get('gpus') == signature:
            return
        shown['gpus'] = signature
        gpu_box.clear()
        if not gpu_control and not result.get('gpus'):
            return  # Most hosts without the GPU helper have no GPU to show.
        with gpu_box:
            ui.label('GPUs').classes('text-xs font-semibold mt-1').props('role=heading aria-level=3')
            if result.get('error'):
                ui.label(result['error']).classes('text-xs text-stone-600 break-words')
                return
            for operation in result['operations']:
                operation_section(operation, now)
            for gpu in result['gpus']:
                gpu_section(gpu)
            if not result['gpus']:
                ui.label('No GPU slices reported').classes('text-xs text-stone-600')
            if result['outdated']:
                ui.label('The GPU helper is older than the app: total memory and details of operations are missing.').classes(
                    'text-xs text-stone-600 break-words')

    def gpu_section(gpu):
        with ui.column().classes('w-full gap-0').props('role=group').mark('gpu_block') as block:
            title = gpu['name'] + (f" · {gpu['address']}" if gpu['address'] else '')
            block.props(f'aria-label={json.dumps(title, ensure_ascii=False)}')
            ui.label(title).classes('text-xs font-semibold break-words w-full')
            if gpu['memory']:
                bar('Memory', 100 * gpu['used'] / gpu['memory'], None,
                    f"{size(gpu['used'], 'MB')} of {size(gpu['memory'], 'MB')} in use")
            elif not gpu['whole']:  # CloudStack does not say how much memory a whole card has.
                ui.label(f"Memory {size(gpu['used'], 'MB')} in use").classes('text-xs')
            if not gpu['managed']:
                ui.label('Not managed by the GPU helper').classes('text-xs text-stone-600')
            for item in gpu['slices']:
                if item['state'] == 'in use':
                    holder = 'in use' if not item['vm'] else item['vm'] + (f" ({item['agent']})" if item['agent'] else '')
                else:
                    holder = item['state'] + (f" for {item['agent']}" if item['agent'] else '')
                memory = f" · {size(item['memory'], 'MB')}" if item['memory'] else ''
                ui.label(f"{'●' if item['state'] == 'in use' else '○'} {item['profile']}{memory} · {holder}").classes(
                    'text-xs break-words w-full').mark('gpu_slice')
            if not gpu['slices']:
                ui.label('No slices yet').classes('text-xs text-stone-600')

    def operation_section(operation, now):
        title, waited = operation_title(operation), now - operation['updated']
        with ui.column().classes('w-full gap-0 border-l-2 pl-2').style(f'border-color:{ATTENTION}').mark('gpu_operation'):
            ui.label(title + (f" ({operation['agent']})" if operation['agent'] else '')).classes(
                'text-xs font-semibold break-words w-full')
            ui.label(f"{operation['phase']} for {duration(waited)}").classes('text-xs').style(f'color:{ATTENTION}')
            ui.label(('May still be running. ' if waited < GPU_OPERATION_SECONDS else '')
                     + 'Blocks new GPU work and ".venv/bin/dirigentenstab update" until it is closed.').classes('text-xs break-words w-full')
            if not platform:
                ui.label('A platform administrator can close it.').classes('text-xs')
                return
            resumable = operation['phase'] == 'preparing'  # after that, only the outcome can be checked
            ui.label('Reconcile only checks the outcome and closes a proven one.'
                     + (' Resume runs the saved plan.' if resumable else '')).classes('text-xs break-words w-full')
            with ui.row().classes('gap-1 mt-1'):
                ui.button('Reconcile', on_click=lambda: ctx.protect(lambda: recover('reconcile', operation))).props(
                    f'outline no-caps size=sm padding="xs sm" aria-label={json.dumps("Reconcile: " + title, ensure_ascii=False)}').classes('gpu-action')
                if resumable:
                    ui.button('Resume', on_click=lambda: ctx.protect(lambda: resume(operation, title))).props(
                        f'outline no-caps size=sm padding="xs sm" aria-label={json.dumps("Resume: " + title, ensure_ascii=False)}').classes('gpu-action')

    async def resume(operation, title):
        with ui.dialog() as dialog, ui.card().classes('w-full max-w-md'):
            ui.label('Resume the saved GPU plan?').classes('text-lg font-semibold')
            ui.label(f'{title}: this prepares the GPU slices and then sends the action to CloudStack. It can change unused '
                     'slices and the VM. Use Reconcile first if the action may already have happened.').classes('text-sm break-words')
            with ui.row().classes('w-full justify-end'):
                ui.button('Cancel', on_click=lambda: dialog.submit(False)).props('flat')
                ui.button('Resume plan', on_click=lambda: dialog.submit(True))
        confirmed = await dialog
        dialog.delete()
        if confirmed:
            await recover('resume', operation)

    async def recover(action, operation):
        try:
            await ctx.service.gpu_admin(await ctx.actor(), action, operation_id=operation['id'])
            ui.notify('GPU operation closed' if action == 'reconcile' else 'Saved GPU plan completed', type='positive')
        finally:
            async with gpu_loading:  # an answer from before the action must not stay on the card
                cache.items.pop('gpus', None)
            await load_gpus()

    async def load_gpus():
        if not gpu_shown or not panel.value or gpu_loading.locked() or await hidden():
            return

        async def fetch():
            try:
                return await ctx.service.gpu_overview(await ctx.actor(False))
            except TimeoutError:
                return {'error': 'The GPU helper or CloudStack does not answer in time.'}
            except PermissionError:
                return {'error': 'GPU status is not available.' if platform else
                        'GPU status is not available to domain administrators until the GPU helper is updated.'}
            except Exception:
                return {'error': 'The GPU helper or CloudStack is not reachable.'}
        async with gpu_loading:
            render_gpus(await cache.get('gpus', fetch))

    with ui.expansion('Resources', value=False).props('dense dense-toggle').classes('w-full').mark('resources_panel') as panel:
        # Scrolls by itself, so that the hierarchy above keeps most of the sidebar however much there is to show.
        with ui.element('div').classes('w-full overflow-y-auto').style('max-height:35dvh').props(
                'tabindex=0 role=region aria-label="Resource details"').mark('resources_content'):
            body = ui.column().classes('w-full gap-1')
            gpu_box = ui.column().classes('w-full gap-1').mark('gpu_overview')
            if gpu_control:
                with gpu_box:
                    ui.label('Loading GPUs…').classes('text-xs text-stone-600')

    async def hidden():
        try:
            return await ui.run_javascript('document.hidden')
        except TimeoutError:
            return False

    async def tick():
        if platform and panel.value:  # a collapsed panel makes no CloudStack call; the cache allows one per minute
            if not await hidden():
                async def fetch():
                    return await ctx.service.human_call(await ctx.actor(False), 'listHostsMetrics')  # polling must not extend the session
                shown['hosts'] = host_usage(await cache.get('hosts', fetch))
        render()

    async def changed(e):
        ui.run_javascript(f'try {{ localStorage.setItem({key}, {json.dumps("open" if e.value else "closed")}) }} catch (_) {{}}')
        render(True)
        await tick()
        await load_gpus()

    async def restore():
        try:
            panel.set_value(await ui.run_javascript(f'try {{ return localStorage.getItem({key}) === "open" }} catch (_) {{ return false }}') is True)
        finally:
            render(True)
            panel.on_value_change(changed)
    ctx.refresh_resources = lambda: render(True)
    ui.timer(0.01, restore, once=True)
    ui.timer(5.0, tick)
    if gpu_shown:
        ui.timer(5.0, load_gpus)  # its own timer: a slow helper must not hold up the lines above
    render()

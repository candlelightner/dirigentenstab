import json
import time

from nicegui import ui

from .metrics import Ttl, host_usage

ATTENTION = '#BB7D65'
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

    with ui.expansion('Resources', value=False).props('dense dense-toggle').classes('w-full').mark('resources_panel') as panel:
        body = ui.column().classes('w-full gap-1')

    async def tick():
        if platform and panel.value:  # a collapsed panel makes no CloudStack call; the cache allows one per minute
            try:
                hidden = await ui.run_javascript('document.hidden')
            except TimeoutError:
                hidden = False
            if not hidden:
                async def fetch():
                    return await ctx.service.human_call(await ctx.actor(False), 'listHostsMetrics')  # polling must not extend the session
                shown['hosts'] = host_usage(await cache.get('hosts', fetch))
        render()

    async def changed(e):
        ui.run_javascript(f'try {{ localStorage.setItem({key}, {json.dumps("open" if e.value else "closed")}) }} catch (_) {{}}')
        render(True)
        await tick()

    async def restore():
        try:
            panel.set_value(await ui.run_javascript(f'try {{ return localStorage.getItem({key}) === "open" }} catch (_) {{ return false }}') is True)
        finally:
            render(True)
            panel.on_value_change(changed)
    ctx.refresh_resources = lambda: render(True)
    ui.timer(0.01, restore, once=True)
    ui.timer(5.0, tick)
    render()

"""Token-protected deep readiness (`/readyz`) and Prometheus `/metrics`; both are off unless METRICS_TOKEN is set."""
import hmac
import statistics
import time
from collections import Counter
from importlib.metadata import PackageNotFoundError, version

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import platform_status

CLOUD_CACHE_SECONDS = 30
RUN_STATUSES = ('running', 'completed', 'failed', 'interrupted', 'reconciliation')


def label(value):
    return str(value).replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n')
WINDOWS = {'24 h': 86400, '7 d': 7 * 86400}


def provider_usage(runs, now):
    """Per provider and window: model requests, errors, failed-run categories, latency and tokens from run events.

    `runs` are dicts with provider_id (the agent's current one), status, category, updated and decrypted events.
    A request counts for its event's provider_id; older events without one fall back to the run's."""
    out = {}

    def window(provider_id, name):
        return out.setdefault(provider_id, {}).setdefault(name, {
            'requests': 0, 'errors': 0, 'latency': [], 'input': 0, 'cached': 0, 'output': 0, 'categories': Counter()})

    for run in runs:
        for name, span in WINDOWS.items():
            if run['provider_id'] and run['status'] == 'failed' and run['category'] and now - run['updated'] <= span:
                window(run['provider_id'], name)['categories'][run['category']] += 1
            for e in run['events']:
                if e['type'] != 'model_request' or now - e['started'] > span:
                    continue
                if not (provider_id := e.get('provider_id') or run['provider_id']):
                    continue
                stats = window(provider_id, name)
                stats['requests'] += 1
                stats['errors'] += bool(e.get('error'))
                stats['latency'].append(e['duration'])
                stats['input'] += e.get('input_tokens', 0)
                stats['cached'] += e.get('cache_read_tokens', 0)
                stats['output'] += e.get('output_tokens', 0)
    for windows in out.values():
        for stats in windows.values():
            lat = sorted(stats.pop('latency'))
            stats['median'] = statistics.median(lat) if lat else None
            stats['p95'] = lat[min(len(lat) - 1, int(0.95 * len(lat)))] if lat else None
    return out


def usage_rows(stats):
    """One small text line per window; empty windows say so."""
    rows = []
    for name in WINDOWS:
        s = (stats or {}).get(name)
        if not s or not (s['requests'] or s['categories']):
            rows.append(f'{name}: no model requests')
            continue
        line = f"{name}: {s['requests']} requests"
        if s['requests']:
            line += (f" · {s['errors']} errors ({s['errors'] / s['requests']:.1%}) · latency {s['median']:.1f}s median / "
                     f"{s['p95']:.1f}s p95 · {s['input']:,} in / {s['output']:,} out")
            if s['cached']:
                line += f" · {s['cached']:,} in from cache"
        if s['categories']:
            line += ' · failed runs: ' + ', '.join(f'{c} {n}' for c, n in sorted(s['categories'].items()))
        rows.append(line)
    return rows


def load_provider_usage(store, now=None):
    """Decrypt events of runs updated within 7 d (blocking; call in a thread)."""
    now = now or time.time()
    rows = store.all('SELECT a.provider_id, r.status, r.category, r.updated, r.events FROM chat_runs r '
                     'JOIN agents a ON a.id=r.agent_id WHERE r.updated>=?',
                     (now - WINDOWS['7 d'],))
    return provider_usage([{**r, 'events': store.open(r['events'])} for r in rows], now)


class Health:
    def __init__(self, store, settings):
        self.store, self.settings, self._cloud = store, settings, (0.0, False)

    async def cloudstack(self):
        """Any HTTP answer below 500 to an unauthenticated listCapabilities proves the API is reachable (cached 30 s)."""
        checked, ok = self._cloud
        if checked and time.monotonic() - checked < CLOUD_CACHE_SECONDS:
            return ok
        try:
            async with httpx.AsyncClient(timeout=3, follow_redirects=False) as client:
                reply = await client.get(self.settings.cloudstack_url,
                                         params={'command': 'listCapabilities', 'response': 'json'})
            ok = reply.status_code < 500
        except httpx.HTTPError:
            ok = False
        self._cloud = (time.monotonic(), ok)
        return ok

    def database(self):
        try:
            self.store.execute('UPDATE platform_settings SET value=value WHERE 0')  # takes the write lock, changes nothing
            return True
        except Exception:
            return False

    def providers(self):
        """Last completed/failed run time per provider, from existing run data; no live probes."""
        rows = self.store.all(
            "SELECT p.name, MAX(CASE WHEN r.status='completed' THEN r.updated END) AS last_success, "
            "MAX(CASE WHEN r.status='failed' THEN r.updated END) AS last_error, "
            "SUM(r.status='failed') AS errors FROM providers p LEFT JOIN agents a ON a.provider_id=p.id "
            'LEFT JOIN chat_runs r ON r.agent_id=a.id GROUP BY p.id ORDER BY p.name')
        return [{**row, 'errors': row['errors'] or 0} for row in rows]

    async def ready(self):
        db, api = self.database(), await self.cloudstack()
        status = platform_status.read(self.settings.platform_status)
        platform = {'fresh': bool(status) and not status['stale'],
                    'healthy': bool(status) and status.get('healthy') is not False}
        critical = db and api
        checks = {'database_writable': db, 'cloudstack_reachable': api, 'platform_status': platform,
                  'providers': self.providers() if db else []}
        state = ('ok' if platform['fresh'] and platform['healthy'] else 'degraded') if critical else 'fail'
        return {'status': state, 'checks': checks}, 200 if critical else 503

    def metrics(self):
        try:
            build = version('dirigentenstab')
        except PackageNotFoundError:
            build = 'unknown'
        runs = {row['status']: row['n'] for row in self.store.all('SELECT status, COUNT(*) AS n FROM chat_runs GROUP BY status')}
        pending = self.store.one("SELECT COUNT(*) AS n FROM escalation_requests WHERE status='pending'")['n']
        lines = ['# TYPE dirigentenstab_build_info gauge', f'dirigentenstab_build_info{{version="{label(build)}"}} 1',
                 '# TYPE dirigentenstab_active_runs gauge', f'dirigentenstab_active_runs {runs.get("running", 0)}',
                 '# TYPE dirigentenstab_runs gauge']
        lines += [f'dirigentenstab_runs{{status="{s}"}} {runs.get(s, 0)}' for s in RUN_STATUSES]
        lines += ['# TYPE dirigentenstab_escalations_pending gauge', f'dirigentenstab_escalations_pending {pending}',
                  '# TYPE dirigentenstab_provider_errors gauge']
        lines += [f'dirigentenstab_provider_errors{{provider="{label(p["name"])}"}} {p["errors"]}' for p in self.providers()]
        status = platform_status.read(self.settings.platform_status)
        if status and not status['stale']:
            for key in ('cpu', 'memory'):
                value = (status.get('capacity') or {}).get(f'{key}_allocated_pct')
                if isinstance(value, (int, float)):
                    lines += [f'# TYPE dirigentenstab_cluster_{key}_allocated_percent gauge',
                              f'dirigentenstab_cluster_{key}_allocated_percent {value}']
        return '\n'.join(lines) + '\n'


def attach(app, store, settings, token):
    """Register `/readyz` and `/metrics`; without a token they do not exist (404). Access needs `Authorization: Bearer`."""
    if not token:
        return
    health = Health(store, settings)

    def denied(request: Request):
        return not hmac.compare_digest(request.headers.get('authorization', '').encode(), f'Bearer {token}'.encode())

    @app.get('/readyz')
    async def readyz(request: Request):
        if denied(request):
            return JSONResponse({'detail': 'Unauthorized'}, status_code=401)
        body, code = await health.ready()
        return JSONResponse(body, status_code=code)

    @app.get('/metrics')
    async def metrics(request: Request):
        if denied(request):
            return PlainTextResponse('Unauthorized\n', status_code=401)
        return PlainTextResponse(health.metrics(), media_type='text/plain; version=0.0.4')

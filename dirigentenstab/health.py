"""Token-protected deep readiness (`/readyz`) and Prometheus `/metrics`; both are off unless METRICS_TOKEN is set."""
import hmac
import time
from importlib.metadata import PackageNotFoundError, version

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import platform_status

CLOUD_CACHE_SECONDS = 30
RUN_STATUSES = ('running', 'completed', 'failed', 'interrupted', 'reconciliation')


def label(value):
    return str(value).replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n')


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

"""Parsing and sparkline helpers for CloudStack's own usage metrics; nothing is stored hub-side beyond a short TTL."""
import time
from datetime import datetime, timedelta, timezone

TTL = 60.0
HISTORY_HOURS = 6


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def percent(value):
    """CloudStack reports CPU as '12.34%' (or a bare number); None when absent or malformed."""
    return number(str(value).strip().removesuffix('%')) if value is not None else None


def host_usage(response):
    """(name, cpu percent or None, memory used bytes or None, memory total bytes or None) per host from listHostsMetrics."""
    rows = []
    for host in (response or {}).get('host') or []:
        used, total = number(host.get('memoryused')), number(host.get('memorytotal'))
        cpu = percent(host.get('cpuused'))
        if cpu is not None or used is not None:
            rows.append((host.get('name') or host.get('id') or '', cpu, used, total))
    return rows


def history_series(response):
    """{'cpu': [%], 'memory': [%], 'network': [read+write kbs]} from usage-history stats, oldest first; series under two points are dropped."""
    stats = []
    for vm in (response or {}).get('virtualmachine') or []:
        stats += vm.get('stats') or []
    stats.sort(key=lambda s: stamp(s.get('timestamp')))
    cpu, memory, network = [], [], []
    for stat in stats:
        if (value := percent(stat.get('cpuused'))) is not None:
            cpu.append(value)
        total, free = number(stat.get('memorykbs')), number(stat.get('memoryintfreekbs'))
        if total and free is not None:
            memory.append(max(0.0, min(100.0, 100 * (total - free) / total)))
        rx, tx = number(stat.get('networkkbsread')), number(stat.get('networkkbswrite'))
        if rx is not None or tx is not None:
            network.append((rx or 0) + (tx or 0))
    return {name: values for name, values in (('cpu', cpu), ('memory', memory), ('network', network)) if len(values) >= 2}


def sparkline_points(values, width=120, height=24, top=None):
    """SVG polyline points scaled to the box; top fixes the y maximum (100 for percentages), else the series maximum."""
    if len(values) < 2:
        return ''
    ceiling = top or max(values) or 1.0
    step = width / (len(values) - 1)
    return ' '.join(f'{i * step:.1f},{height - min(v, ceiling) / ceiling * (height - 2) - 1:.1f}' for i, v in enumerate(values))


def history_window(now=None):
    """startdate with an explicit UTC offset (a bare timestamp is read in the server's zone); no enddate means up to now."""
    start = datetime.fromtimestamp(now or time.time(), timezone.utc) - timedelta(hours=HISTORY_HOURS)
    return {'startdate': start.strftime('%Y-%m-%dT%H:%M:%S+0000')}


def stamp(value):
    try:
        return datetime.strptime(str(value), '%Y-%m-%dT%H:%M:%S%z').timestamp()
    except ValueError:
        return 0.0


class Ttl:
    """Per-page cache: fetch at most once per TTL per key; a failure is cached as None so a missing API is not retried every tick."""

    def __init__(self, ttl=TTL):
        self.ttl, self.items = ttl, {}

    async def get(self, key, fetch):
        stamp, value = self.items.get(key, (None, None))
        if stamp is not None and time.monotonic() - stamp < self.ttl:
            return value
        try:
            value = await fetch()
        except Exception:
            value = None
        self.items[key] = (time.monotonic(), value)
        return value

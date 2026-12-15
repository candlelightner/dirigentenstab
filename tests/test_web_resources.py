import time

from dirigentenstab.metrics import Ttl, history_series, history_window, host_usage, sparkline_points
from dirigentenstab.web_resources import ago, capacity_bars, domain_usage, summary_line
from dirigentenstab.web_vm import format_size

STATUS = {'capacity': {'cpu_allocated_pct': 31.2, 'memory_allocated_pct': 43.1, 'local_storage_used_pct': 14.8,
                       'cpu_threshold_pct': 85.0, 'memory_threshold_pct': 85.0}}


def test_capacity_summary_and_bars():
    assert summary_line(STATUS) == 'CPU 31% · RAM 43% · Disk 15%'
    assert capacity_bars(STATUS)[0] == ('CPU', 31.2, 85.0) and capacity_bars(STATUS)[2] == ('Disk', 14.8, None)
    assert summary_line(None) == '' and capacity_bars({'capacity': {'local_storage_used_pct': None}}) == []


def test_relative_time():
    assert [ago(s) for s in (5, 120, 7200, 2 * 86400)] == ['just now', '2 min ago', '2 h ago', '2 d ago']
    assert [ago(s, minute='m', gap='') for s in (5, 120, 7200, 2 * 86400)] == ['just now', '2m ago', '2h ago', '2d ago']
    assert ago(5, zero='now') == 'now'
    assert ago(time.time() - time.time() - 5) == 'just now'


def test_format_size():
    assert [format_size(n) for n in (0, 1023, 1024, 1536 * 1024, 2 * 1024 ** 3)] == [
        '0 B', '1023 B', '1.0 KiB', '1.5 MiB', '2.0 GiB']


def test_domain_usage_limits_and_unlimited():
    rows = domain_usage({'vmtotal': '2', 'vmlimit': '10', 'cputotal': 4, 'cpulimit': 'Unlimited',
                         'memorytotal': 2048, 'memorylimit': -1, 'primarystoragetotal': 5, 'primarystoragelimit': 0})
    assert rows == [('VMs', '2', '10', 20.0), ('vCPU', '4', None, None), ('RAM', '2.0 GB', None, None),
                    ('Primary storage', '5 GB', '0 GB', None)]
    assert domain_usage({}) == []


def test_host_usage_parsing():
    rows = host_usage({'host': [{'name': 'kvm1', 'cpuused': '12.5%', 'memoryused': '1024', 'memorytotal': 2048}, {'name': 'x'}]})
    assert rows == [('kvm1', 12.5, 1024.0, 2048.0)] and host_usage(None) == [] and host_usage({'host': [{'cpuused': 'n/a'}]}) == []


def test_history_series_and_sparkline():
    stats = [{'timestamp': '2026-12-05T19:00:00+0100', 'cpuused': '50%', 'memorykbs': 100, 'memoryintfreekbs': 25, 'networkkbsread': 3, 'networkkbswrite': 1},
             {'timestamp': '2026-12-05T17:30:00+0000', 'cpuused': '10%', 'memorykbs': 100, 'memoryintfreekbs': 75}]
    series = history_series({'virtualmachine': [{'stats': stats}]})
    assert series['cpu'] == [10.0, 50.0] and series['memory'] == [25.0, 75.0] and 'network' not in series
    assert history_series({'virtualmachine': [{'stats': stats[:1]}]}) == {} and history_series({}) == {}
    assert sparkline_points([0, 100], width=10, height=11, top=100) == '0.0,10.0 10.0,1.0'
    assert sparkline_points([5]) == '' and sparkline_points([0, 0]).count(',') == 2


def test_history_window_is_six_hours_utc_with_offset():
    assert history_window(86400 * 2) == {'startdate': '1970-01-02T18:00:00+0000'}


async def test_ttl_caches_and_swallows_failures():
    calls = []

    async def fetch():
        calls.append(1)
        raise PermissionError

    cache = Ttl()
    assert await cache.get('k', fetch) is None and await cache.get('k', fetch) is None and len(calls) == 1


async def test_build_resources_handles_zero_domain_quota_without_crashing():
    from types import SimpleNamespace
    from nicegui import ui
    from nicegui.testing.user_simulation import user_simulation
    from dirigentenstab.web_resources import build_resources

    async with user_simulation() as user:
        @ui.page('/')
        def page():
            ctx = SimpleNamespace(
                state={'agent': 'a1', 'data': {'domains': [{
                    'id': 'd1', 'name': 'ZeroQuota', 'vmtotal': 0, 'vmlimit': 0,
                    'primarystoragetotal': 5, 'primarystoragelimit': 0}]}},
                agents={'a1': {'id': 'a1', 'domain_id': 'd1'}},
                identity={'userid': 'u1', 'type': 2},
                service=SimpleNamespace(platform_status=lambda: None),
                actor=lambda: None,
                client=ui.context.client,
            )
            build_resources(ctx)
            next(iter(el for el in ui.context.client.elements.values() if isinstance(el, ui.expansion))).set_value(True)
            ctx.refresh_resources()

        await user.open('/')
        await user.should_see('Domain ZeroQuota')
        await user.should_see('VMs 0 of 0')
        await user.should_see('Primary storage 5 GB of 0 GB')

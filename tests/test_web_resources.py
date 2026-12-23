import re
import time

from dirigentenstab.metrics import Ttl, history_series, history_window, host_usage, sparkline_points
from dirigentenstab.web_resources import ago, capacity_bars, domain_usage, operation_title, summary_line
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


def test_operation_titles():
    def title(command, vm=None):
        return operation_title({'id': '0123456789', 'command': command, 'vm': vm})
    assert title('startVirtualMachine', 'web-1') == 'Start VM web-1'
    assert title('changeServiceForVirtualMachine') == 'Change service VM (name hidden)'
    assert title(None) == 'GPU operation 01234567'


async def gpu_card(user, overview, kind=1, socket='/gpu'):
    """The Resources panel with only the GPU card's service calls."""
    from types import SimpleNamespace
    from nicegui import ui
    from dirigentenstab.web_resources import build_resources
    calls = []

    async def gpu_admin(identity, action, operation_id):
        calls.append((action, operation_id))

    async def actor(renew=True):
        return {'userid': 'u1', 'type': kind}

    async def protect(action):
        await action()

    @ui.page('/')
    def page():
        ctx = SimpleNamespace(state={'agent': 'a1', 'data': {'domains': [{'id': 'd1', 'name': 'Shown'}]}},
                              agents={'a1': {'domain_id': 'd1'}}, identity={'userid': 'u1', 'type': kind}, protect=protect,
                              actor=actor, service=SimpleNamespace(platform_status=lambda: None, gpu_admin=gpu_admin,
                                                                   gpu_overview=overview, settings=SimpleNamespace(gpu_helper_socket=socket)))
        with ui.column():
            build_resources(ctx)
        ui.timer(.2, lambda: next(iter(el for el in ui.context.client.elements.values()
                                       if isinstance(el, ui.expansion))).set_value(True), once=True)
    user.javascript_rules[re.compile('.*')] = lambda _: False
    await user.open('/')
    return calls


STUCK = {'id': 'op-1', 'phase': 'preparing', 'updated': time.time() - 35 * 86400, 'command': 'startVirtualMachine',
         'vm': 'web-1', 'agent': 'Research'}


async def test_gpu_card_asks_before_resume_and_reconciles_directly():
    from nicegui import ui
    from nicegui.testing.user_simulation import user_simulation

    async def overview(identity):
        return {'gpus': [], 'operations': [STUCK], 'outdated': False}
    async with user_simulation() as user:
        calls = await gpu_card(user, overview)
        await user.should_see('Start VM web-1 (Research)', retries=30)
        await user.should_see('preparing for 35 d')
        user.find(kind=ui.button, content='Resume').click()
        await user.should_see('Resume the saved GPU plan?')
        assert calls == []
        user.find(kind=ui.button, content='Cancel').click()
        await user.should_not_see('Resume the saved GPU plan?')
        assert calls == []
        user.find(kind=ui.button, content='Reconcile').click()
        await user.should_see('GPU operation closed')
        assert calls == [('reconcile', 'op-1')]


async def test_gpu_card_offers_no_actions_to_domain_administrators():
    from nicegui.testing.user_simulation import user_simulation

    async def overview(identity):
        return {'gpus': [], 'operations': [{**STUCK, 'vm': None, 'agent': None}], 'outdated': False}
    async with user_simulation() as user:
        await gpu_card(user, overview, kind=2)
        await user.should_see('Start VM (name hidden)', retries=30)
        await user.should_see('A platform administrator can close it.')
        await user.should_not_see('Resume')


async def test_gpu_card_names_an_unreachable_and_an_older_helper():
    from nicegui.testing.user_simulation import user_simulation

    for error, kind, text in ((RuntimeError(), 1, 'The GPU helper or CloudStack is not reachable.'),
                              (TimeoutError(), 1, 'The GPU helper or CloudStack does not answer in time.'),
                              (PermissionError(), 2, 'until the GPU helper is updated')):
        async def overview(identity, error=error):
            raise error
        async with user_simulation() as user:
            await gpu_card(user, overview, kind)
            await user.should_see(text, retries=30)


async def test_slow_gpu_helper_does_not_delay_the_other_resources():
    import asyncio
    from nicegui.testing.user_simulation import user_simulation
    asked = []

    async def overview(identity):
        asked.append(1)
        await asyncio.sleep(3600)
    async with user_simulation() as user:
        await gpu_card(user, overview)
        await user.should_see('Domain Shown', retries=30)
        await user.should_see('Loading GPUs…')
        for _ in range(30):
            if asked:
                break
            await asyncio.sleep(.1)
        assert asked == [1]
        await user.should_see('Domain Shown')


async def test_whole_cards_are_shown_without_the_helper_and_nothing_without_a_card():
    import asyncio
    from nicegui.testing.user_simulation import user_simulation
    whole = {'name': 'RTX A6000', 'address': '08:00.0', 'managed': True, 'memory': None, 'used': 0, 'whole': True,
             'slices': [{'profile': 'Whole GPU', 'memory': None, 'state': 'in use', 'vm': 'web-1', 'agent': 'Research'}]}
    for kind, cards in ((1, [whole]), (1, []), (2, [whole])):
        asked = []

        async def overview(identity, cards=cards, asked=asked):
            asked.append(1)
            return {'gpus': cards, 'operations': [], 'outdated': False}
        async with user_simulation() as user:
            await gpu_card(user, overview, kind, socket='')
            await user.should_see('Domain Shown', retries=30)
            if kind == 1 and cards:
                await user.should_see('RTX A6000 · 08:00.0', retries=30)
                await user.should_see('Whole GPU · web-1 (Research)')
                await user.should_not_see('Memory 0')
                await user.should_not_see('Not managed by the GPU helper')
            else:
                await asyncio.sleep(1)
                await user.should_not_see('GPUs')
            assert asked == ([1] if kind == 1 else [])

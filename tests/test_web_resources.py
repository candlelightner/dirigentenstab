import time

from dirigentenstab.web_resources import ago, capacity_bars, domain_usage, summary_line

STATUS = {'capacity': {'cpu_allocated_pct': 31.2, 'memory_allocated_pct': 43.1, 'local_storage_used_pct': 14.8,
                       'cpu_threshold_pct': 85.0, 'memory_threshold_pct': 85.0}}


def test_capacity_summary_and_bars():
    assert summary_line(STATUS) == 'CPU 31% · RAM 43% · Disk 15%'
    assert capacity_bars(STATUS)[0] == ('CPU', 31.2, 85.0) and capacity_bars(STATUS)[2] == ('Disk', 14.8, None)
    assert summary_line(None) == '' and capacity_bars({'capacity': {'local_storage_used_pct': None}}) == []


def test_relative_time():
    assert [ago(s) for s in (5, 120, 7200, 2 * 86400)] == ['just now', '2 min ago', '2 h ago', '2 d ago']
    assert ago(time.time() - time.time() - 5) == 'just now'


def test_domain_usage_limits_and_unlimited():
    rows = domain_usage({'vmtotal': '2', 'vmlimit': '10', 'cputotal': 4, 'cpulimit': 'Unlimited',
                         'memorytotal': 2048, 'memorylimit': -1, 'primarystoragetotal': 5, 'primarystoragelimit': 0})
    assert rows == [('VMs', '2', '10', 20.0), ('vCPU', '4', None, None), ('RAM', '2.0 GB', None, None),
                    ('Primary storage', '5 GB', '0 GB', None)]
    assert domain_usage({}) == []

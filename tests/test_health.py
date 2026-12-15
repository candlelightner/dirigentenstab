import json
import time
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dirigentenstab import health
from dirigentenstab.store import Store


@pytest.fixture
def env(tmp_path):
    key = tmp_path / 'key'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'db'), str(key))
    settings = SimpleNamespace(cloudstack_url='https://cs.example/client/api', platform_status=str(tmp_path / 'status.json'))
    store.execute("INSERT INTO providers(id,name,protocol,base_url,api_key) VALUES('p1','prov \"x\"','chat','http://x',x'00')")
    store.execute("INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,provider_id) "
                  "VALUES('a1','A','d','ac','u',x'00','p1')")
    return store, settings, tmp_path


def run(store, status, updated, rid):
    with store.connect() as conn:
        conn.execute('PRAGMA foreign_keys=OFF')
        conn.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,x\'00\')',
                     (rid, 'c', status, 'a1', updated, updated))


def fresh_status(path, **extra):
    path.write_text(json.dumps({'updated': time.time(), 'healthy': True,
                                'capacity': {'cpu_allocated_pct': 42.5, 'memory_allocated_pct': 61.0}, **extra}))


def stub_cloud(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(health.httpx, 'AsyncClient', lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def client(store, settings, token='t' * 20):
    app = FastAPI()
    health.attach(app, store, settings, token)
    return TestClient(app), {'Authorization': f'Bearer {token}'}


def test_disabled_without_token(env):
    store, settings, _ = env
    c, _ = client(store, settings, token='')
    assert c.get('/readyz').status_code == 404 and c.get('/metrics').status_code == 404


def test_token_required(env):
    store, settings, _ = env
    c, auth = client(store, settings)
    for path in ('/readyz', '/metrics'):
        assert c.get(path).status_code == 401
        assert c.get(path, headers={'Authorization': 'Bearer wrong'}).status_code == 401


def test_ready_ok_and_cached(env, monkeypatch):
    store, settings, tmp = env
    fresh_status(tmp / 'status.json')
    calls = []
    stub_cloud(monkeypatch, lambda r: calls.append(r) or httpx.Response(401, json={}))
    run(store, 'completed', 100, 'r1')
    run(store, 'failed', 200, 'r2')
    c, auth = client(store, settings)
    for _ in range(2):
        reply = c.get('/readyz', headers=auth)
    body = reply.json()
    assert reply.status_code == 200 and body['status'] == 'ok' and len(calls) == 1
    assert body['checks']['database_writable'] and body['checks']['cloudstack_reachable']
    assert body['checks']['platform_status'] == {'fresh': True, 'healthy': True}
    assert body['checks']['providers'] == [{'name': 'prov "x"', 'last_success': 100, 'last_error': 200, 'errors': 1}]
    assert 'secret' not in reply.text and 'http://x' not in reply.text


def test_ready_degraded_when_status_missing(env, monkeypatch):
    store, settings, _ = env
    stub_cloud(monkeypatch, lambda r: httpx.Response(200, json={}))
    c, auth = client(store, settings)
    reply = c.get('/readyz', headers=auth)
    assert reply.status_code == 200 and reply.json()['status'] == 'degraded'
    assert reply.json()['checks']['platform_status'] == {'fresh': False, 'healthy': False}


def test_ready_503_when_cloudstack_down(env, monkeypatch):
    store, settings, _ = env

    def down(request):
        raise httpx.ConnectError('no')
    stub_cloud(monkeypatch, down)
    c, auth = client(store, settings)
    reply = c.get('/readyz', headers=auth)
    assert reply.status_code == 503 and reply.json()['status'] == 'fail'
    assert reply.json()['checks']['cloudstack_reachable'] is False


def test_ready_503_when_cloudstack_5xx(env, monkeypatch):
    store, settings, _ = env
    stub_cloud(monkeypatch, lambda r: httpx.Response(502))
    c, auth = client(store, settings)
    assert c.get('/readyz', headers=auth).status_code == 503


def test_ready_503_when_database_not_writable(env, monkeypatch):
    store, settings, _ = env
    stub_cloud(monkeypatch, lambda r: httpx.Response(200, json={}))
    monkeypatch.setattr(store, 'execute', lambda *a, **k: (_ for _ in ()).throw(OSError('readonly')))
    c, auth = client(store, settings)
    reply = c.get('/readyz', headers=auth)
    assert reply.status_code == 503 and reply.json()['checks']['database_writable'] is False


def test_metrics_text(env):
    store, settings, tmp = env
    fresh_status(tmp / 'status.json')
    run(store, 'running', 1, 'r1')
    run(store, 'failed', 2, 'r2')
    run(store, 'failed', 3, 'r3')
    c, auth = client(store, settings)
    reply = c.get('/metrics', headers=auth)
    lines = reply.text.splitlines()
    assert reply.headers['content-type'].startswith('text/plain; version=0.0.4')
    assert reply.text.endswith('\n')
    assert any(line.startswith('dirigentenstab_build_info{version="') and line.endswith('} 1') for line in lines)
    for expected in ('dirigentenstab_active_runs 1', 'dirigentenstab_runs{status="failed"} 2',
                     'dirigentenstab_runs{status="completed"} 0', 'dirigentenstab_escalations_pending 0',
                     'dirigentenstab_provider_errors{provider="prov \\"x\\""} 2',
                     'dirigentenstab_cluster_cpu_allocated_percent 42.5',
                     'dirigentenstab_cluster_memory_allocated_percent 61.0'):
        assert expected in lines


def test_metrics_omit_capacity_when_status_missing_or_stale(env):
    store, settings, tmp = env
    c, auth = client(store, settings)
    assert 'allocated_percent' not in c.get('/metrics', headers=auth).text
    (tmp / 'status.json').write_text(json.dumps({'updated': time.time() - 1000, 'capacity': {'cpu_allocated_pct': 1}}))
    assert 'allocated_percent' not in c.get('/metrics', headers=auth).text


def test_provider_usage_windows_latency_and_categories():
    now = 1_000_000.0
    def req(age, d, err=None):
        return {'type': 'model_request', 'started': now - age, 'duration': d,
                'input_tokens': 10, 'output_tokens': 5, **({'error': err} if err else {})}
    runs = [{'provider_id': 'p1', 'status': 'failed', 'category': 'timeout', 'updated': now - 60,
             'events': [req(60, 1.0), req(100, 3.0, 'ReadTimeout'), {'type': 'tool_result'}]},
            {'provider_id': 'p1', 'status': 'completed', 'category': None, 'updated': now - 3 * 86400,
             'events': [req(3 * 86400, 2.0)]}]
    stats = health.provider_usage(runs, now)['p1']
    day, week = stats['24 h'], stats['7 d']
    assert (day['requests'], day['errors'], day['median'], day['input'], day['output']) == (2, 1, 2.0, 20, 10)
    assert dict(day['categories']) == {'timeout': 1} and week['requests'] == 3 and week['p95'] == 3.0
    rows = health.usage_rows(stats)
    assert rows[0].startswith('24 h: 2 requests · 1 errors (50.0%)') and 'failed runs: timeout 1' in rows[0]
    switched = [{**runs[1], 'events': [{**runs[1]['events'][0], 'started': now - 5, 'provider_id': 'old'}]}]
    stats = health.provider_usage(switched, now)
    assert stats['old']['24 h']['requests'] == 1 and 'p1' not in stats
    assert health.usage_rows(None) == ['24 h: no model requests', '7 d: no model requests']


def test_load_provider_usage_bounds_to_seven_days(env):
    store, _, _ = env
    now = time.time()
    for rid, age in (('new', 60), ('old', 8 * 86400)):
        events = store.seal([{'type': 'model_request', 'started': now - age, 'duration': 1.0}])
        with store.connect() as conn:
            conn.execute('PRAGMA foreign_keys=OFF')
            conn.execute("INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)",
                         (rid, 'c', 'completed', 'a1', now - age, now - age, events))
    assert health.load_provider_usage(store, now)['p1']['7 d']['requests'] == 1


def test_load_provider_usage_keeps_event_provider_after_agent_provider_cleared(env):
    store, _, _ = env
    now = time.time()
    events = store.seal([{'type': 'model_request', 'provider_id': 'p1', 'started': now - 30, 'duration': 1.2}])
    with store.connect() as conn:
        conn.execute('PRAGMA foreign_keys=OFF')
        conn.execute("INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)",
                     ('r-cleared', 'c', 'completed', 'a1', now - 30, now - 30, events))
    store.execute("UPDATE agents SET provider_id=NULL WHERE id='a1'")
    stats = health.load_provider_usage(store, now)
    assert stats['p1']['24 h']['requests'] == 1
    assert None not in stats

from types import SimpleNamespace

from cryptography.fernet import Fernet

from dirigentenstab.service import Service, merge_activity
from dirigentenstab.store import Store

EVENTS = [{'type': 'VM.START', 'level': 'INFO', 'description': 'started vm', 'username': 'agent',
           'created': f'2026-11-01T12:0{i}:00+0000'} for i in (1, 3, 5)]


def test_merge_sorts_newest_first_and_marks_more():
    audits = [{'created': 1793534400, 'actor': 'a1', 'operation': 'configure-agent',
               'target': '', 'status': 'ok'}]
    rows, more = merge_activity(EVENTS, audits, 3)
    assert [row['time'] for row in rows] == sorted((row['time'] for row in rows), reverse=True)
    assert len(rows) == 3 and more
    rows, more = merge_activity(EVENTS, [], 3)
    assert len(rows) == 3 and not more
    assert {row['source'] for row in merge_activity(EVENTS, audits, 10)[0]} == {'CloudStack', 'Hub'}


async def test_activity_reads_events_live_scopes_domain_and_redacts(tmp_path):
    key = tmp_path / 'key'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 's.db'), str(key))
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                  ('a1', 'a1', 'dom', 'acc', 'user', store.seal({})))
    store.audit('owner', 'configure-agent', 'a1')
    store.audit('other', 'configure-agent', 'a2')
    service, calls = Service(store, SimpleNamespace()), []
    service._secrets.add('s3cret-value')

    async def authorized(identity, agent_id, **kwargs):
        return store.one('SELECT * FROM agents WHERE id=?', (agent_id,))

    async def human_call(identity, command, params=None):
        calls.append((command, params))
        return {'event': [{**EVENTS[0], 'description': 'key s3cret-value'}]}
    service.authorize, service.human_call = authorized, human_call
    rows, more = await service.activity({}, 'a1', 'ERROR', 50)
    assert calls == [('listEvents', {'domainid': 'dom', 'isrecursive': 'false', 'listall': 'true',
                                     'page': 1, 'pagesize': 51, 'level': 'ERROR'})]
    assert len(rows) == 2 and not more
    assert all('s3cret-value' not in row['text'] for row in rows)

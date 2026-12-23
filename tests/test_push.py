import asyncio
import json
import logging
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dirigentenstab import push
from dirigentenstab.auth import SessionGuard
from dirigentenstab.cloud import CloudError
from dirigentenstab.limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT
from dirigentenstab.service import Service
from dirigentenstab.store import Store
from dirigentenstab.web import configure_logging

OWNER = {'userid': 'owner', 'type': 1, '_session': 'session'}
PUBLIC = '93.184.215.14'


class Browser:
    """A subscribed browser: holds the private key only it knows."""

    def __init__(self, name):
        self.key, self.auth = ec.generate_private_key(ec.SECP256R1()), name.encode().ljust(16, b'.')[:16]
        self.url = 'https://push.example.net/send/' + name
        self.subscription = {'endpoint': self.url, 'expirationTime': None, 'keys': {
            'p256dh': push.b64(push.public_point(self.key)), 'auth': push.b64(self.auth)}}

    def read(self, body):
        salt, size, theirs = body[:16], body[20], body[21:86]
        assert size == 65
        shared = self.key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), theirs))
        secret = HKDF(hashes.SHA256(), 32, self.auth, b'WebPush: info\0' + push.public_point(self.key) + theirs).derive(shared)
        key = HKDF(hashes.SHA256(), 16, salt, b'Content-Encoding: aes128gcm\0').derive(secret)
        nonce = HKDF(hashes.SHA256(), 12, salt, b'Content-Encoding: nonce\0').derive(secret)
        plain = AESGCM(key).decrypt(nonce, body[86:], None)
        assert plain[-1:] == b'\x02'
        return plain[:-1]


@pytest.fixture
def hub(tmp_path, monkeypatch):
    key = tmp_path / 'key'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'state.db'), str(key))
    for aid, name in ((GLOBAL_ADMIN_AGENT, 'Global Admin'), (APP_ROOT_AGENT, 'Agents')):
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                      (aid, name, 'main-domain' if aid == APP_ROOT_AGENT else 'root', 'account', 'user', store.seal({})))
    store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                  ('conversation', APP_ROOT_AGENT, 'owner', 'PRIVATE title', 1, store.seal([])))
    store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                  ('run', 'conversation', 'running', APP_ROOT_AGENT, 1, 1, store.seal([])))
    service = Service(store, SimpleNamespace(origin='https://hub.example:3000'))
    e = SimpleNamespace(store=store, service=service, sent=[], arrived=asyncio.Semaphore(0), answers=[], hosts={'push.example.net': [PUBLIC]},
                        user={'id': 'owner', 'account': 'admin', 'domainid': 'root', 'state': 'enabled'},
                        account={'name': 'admin', 'domainid': 'root', 'state': 'enabled', 'accounttype': 1},
                        domains=['main-domain'])

    async def raw(command, params):
        if command == 'listUsers' and isinstance(e.user, Exception):
            raise e.user
        return {'listUsers': {'user': [e.user]}, 'listAccounts': {'account': [e.account]},
                'listDomains': {'domain': [{'id': i} for i in e.domains]}}[command]

    async def cloud_client(agent):
        assert agent['id'] == GLOBAL_ADMIN_AGENT
        return SimpleNamespace(raw=raw)

    async def chain(agent):
        return [agent]
    service.cloud_client, service.agent_chain = cloud_client, chain

    async def getaddrinfo(self, host, port, **kwargs):
        return [(None, None, None, '', (address, port)) for address in e.hosts[host]]
    monkeypatch.setattr(asyncio.base_events.BaseEventLoop, 'getaddrinfo', getaddrinfo)

    def answer(request):
        e.sent.append(request)
        e.arrived.release()
        result = e.answers.pop(0) if e.answers else 201
        if isinstance(result, Exception):
            raise result
        return result if isinstance(result, httpx.Response) else httpx.Response(result)
    client = httpx.AsyncClient

    def isolated(**kwargs):
        assert kwargs['follow_redirects'] is False and kwargs['trust_env'] is False and kwargs['timeout']
        return client(transport=httpx.MockTransport(answer), **kwargs)
    monkeypatch.setattr(push.httpx, 'AsyncClient', isolated)
    return e


async def ask(e, call='call'):
    return await e.service.request_escalation(
        APP_ROOT_AGENT, 'PRIVATE goal', 'PRIVATE reason', 'updateVirtualMachine', {'name': 'PRIVATE-argument'},
        conversation_id='conversation', run_id='run', call_id=call)


def test_encryption_matches_the_rfc_8291_example():
    def private(text):
        return ec.derive_private_key(int.from_bytes(push.unb64(text)), ec.SECP256R1())
    receiver = push.unb64('BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4')
    body = push.encrypt(b'When I grow up, I want to be a watermelon', receiver, push.unb64('BTBZMqHH6r4Tts7J_aSIgg'),
                        salt=push.unb64('DGv6ra1nlYgDCS1FRnbzlw'), key=private('yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw'))
    assert push.b64(body) == (
        'DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_y'
        'l95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN')


def test_vapid_token_is_signed_by_the_sealed_hub_key(hub):
    key = push.vapid_key(hub.store)
    stored = hub.store.one("SELECT value FROM platform_settings WHERE name='push_vapid_key'")['value']
    number = key.private_numbers().private_value
    assert hub.store.open(stored) == number and str(number) not in stored
    assert push.vapid_key(hub.store).private_numbers().private_value == number  # stable: subscriptions depend on it
    scheme, token, public = push.authorization(key, 'https://push.example.net').split(' ')
    assert scheme == 'vapid' and public == 'k=' + push.b64(push.public_point(key))
    unsigned, signature = token.removeprefix('t=').removesuffix(',').rsplit('.', 1)
    header, claims = (json.loads(push.unb64(part)) for part in unsigned.split('.'))
    assert header == {'typ': 'JWT', 'alg': 'ES256'}
    assert claims.pop('exp') - time.time() <= 86400
    assert claims == {'aud': 'https://push.example.net', 'sub': 'https://github.com/candlelightner/dirigentenstab'}
    raw = push.unb64(signature)
    assert len(raw) == 64
    der = encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:]))
    key.public_key().verify(der, unsigned.encode(), ec.ECDSA(hashes.SHA256()))
    with pytest.raises(InvalidSignature):
        key.public_key().verify(der, unsigned.encode() + b'x', ec.ECDSA(hashes.SHA256()))


def test_topics_are_stable_per_agent_and_differ_between_hubs(hub, tmp_path):
    (tmp_path / 'other').mkdir()
    other = Store(str(tmp_path / 'other' / 'state.db'), str(tmp_path / 'key'))
    topics = [push.topic(push.vapid_key(store), agent) for store in (hub.store, other)
              for agent in (APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT)]
    assert len(set(topics)) == 4 and all(len(topic) == 32 for topic in topics)
    assert push.topic(push.vapid_key(hub.store), APP_ROOT_AGENT) == topics[0]


async def test_push_names_only_the_agent_and_is_sent_once_per_device_across_restarts(hub):
    e, phone, laptop = hub, Browser('phone'), Browser('laptop')
    for browser in (phone, laptop):
        await push.subscribe(e.service, OWNER, browser.subscription)
    sealed = str(e.store.all('SELECT * FROM push_subscriptions'))
    assert 'push.example.net' not in sealed and phone.subscription['keys']['p256dh'] not in sealed
    assert not e.service.push_wake.is_set()
    await ask(e)
    assert e.service.push_wake.is_set()
    await push.deliver(e.service)
    assert len(e.sent) == 2
    for request in e.sent:
        browser = next(b for b in (phone, laptop) if request.url.path == httpx.URL(b.url).path)
        assert json.loads(browser.read(request.content)) == {'agent': 'Main Agent'}
        token = request.headers['authorization'].split(' ')[1].removeprefix('t=')
        claims = b''.join(push.unb64(part) for part in token.split('.')[:2]).decode()
        visible = str(request.url) + str(request.headers.raw) + str(request.extensions) + claims
        for private in ('PRIVATE', e.service.settings.origin, httpx.URL(e.service.settings.origin).host, 'Main Agent'):
            assert private not in visible and private.encode() not in request.content
        assert request.headers['ttl'] == '3600' and len(request.headers['topic']) == 32
        assert request.headers['content-encoding'] == 'aes128gcm'
        # Connected to the address that was checked, verified as the host that was named.
        assert request.url.host == PUBLIC and request.headers['host'] == 'push.example.net'
        assert request.extensions['sni_hostname'] == 'push.example.net'
    await ask(e)  # the same tool call again
    restarted = Service(Store(str(e.store.path), str(e.store.path.parent / 'key')), e.service.settings)
    restarted.cloud_client = e.service.cloud_client
    await push.deliver(restarted)
    assert len(e.sent) == 2
    await ask(e, 'second')
    await push.deliver(restarted)
    assert len(e.sent) == 4 and e.sent[2].headers['topic'] == e.sent[0].headers['topic']


async def test_a_request_made_while_the_hub_stopped_is_sent_at_startup(hub):
    await push.subscribe(hub.service, OWNER, Browser('phone').subscription)
    await ask(hub)
    hub.service.push_wake.clear()  # a new process starts without the wake-up
    task = asyncio.create_task(push.deliver_periodically(hub.service))
    try:
        async with asyncio.timeout(5):
            await hub.arrived.acquire()
            await ask(hub, 'second')  # and wakes for the next one
            await hub.arrived.acquire()
    finally:
        task.cancel()


async def test_decided_and_earlier_requests_are_not_sent(hub):
    e = hub
    await ask(e, 'before the switch')
    await push.subscribe(e.service, OWNER, Browser('phone').subscription)
    await push.deliver(e.service)
    decided = await ask(e, 'decided')
    e.store.execute("UPDATE escalation_requests SET status='deferred' WHERE id=?", (decided['id'],))
    await push.deliver(e.service)
    assert not e.sent
    late = await ask(e, 'decided during delivery')

    async def getaddrinfo(host, port, **kwargs):
        e.store.execute("UPDATE escalation_requests SET status='approved' WHERE id=?", (late['id'],))
        return [(None, None, None, '', (PUBLIC, port))]
    asyncio.get_running_loop().getaddrinfo = getaddrinfo
    await push.deliver(e.service)
    assert not e.sent and not e.store.all('SELECT * FROM push_deliveries')


async def test_a_revoked_agent_announces_nothing(hub):
    e = hub
    await push.subscribe(e.service, OWNER, Browser('phone').subscription)
    row = await ask(e)
    e.store.execute('UPDATE agents SET enabled=0 WHERE id=?', (APP_ROOT_AGENT,))
    await push.deliver(e.service)
    assert not e.sent and not e.store.all('SELECT * FROM push_deliveries')
    assert e.store.one('SELECT status FROM escalation_requests WHERE id=?', (row['id'],))['status'] == 'pending'


async def test_only_a_current_root_administrator_who_sees_the_domain_is_told(hub):
    e = hub
    for identity in ({**OWNER, 'type': 2}, {**OWNER, '_agent_id': APP_ROOT_AGENT}):
        with pytest.raises(PermissionError):
            await push.subscribe(e.service, identity, Browser('phone').subscription)
    phone = await push.subscribe(e.service, OWNER, Browser('phone').subscription)
    await push.subscribe(e.service, {**OWNER, 'userid': 'other'}, Browser('foreign').subscription)
    assert push.subscribed(e.service, OWNER, Browser('phone').url) == phone
    assert not push.subscribed(e.service, OWNER, Browser('foreign').url)
    assert not push.subscribed(e.service, OWNER, None)
    push.unsubscribe(e.service, {**OWNER, 'userid': 'other'}, phone)  # not theirs
    await ask(e)
    e.domains = ['elsewhere']
    await push.deliver(e.service)
    assert not e.sent and len(e.store.all('SELECT * FROM push_subscriptions')) == 2
    e.domains = ['main-domain']
    await push.deliver(e.service)
    assert [request.url.path for request in e.sent] == ['/send/phone']


@pytest.mark.parametrize('change', ['disabled user', 'disabled account', 'role', 'deleted'])
async def test_revoked_access_removes_the_subscriptions(hub, change):
    e = hub
    await push.subscribe(e.service, OWNER, Browser('phone').subscription)
    await ask(e)
    e.user = CloudError('CloudStack unreachable')
    with pytest.raises(CloudError):
        await push.deliver(e.service)
    assert e.store.all('SELECT * FROM push_subscriptions')  # an outage says nothing about access
    e.user = {'id': 'owner', 'account': 'admin', 'domainid': 'root', 'state': 'enabled'}
    if change == 'disabled user':
        e.user['state'] = 'disabled'
    elif change == 'disabled account':
        e.account['state'] = 'disabled'
    elif change == 'role':
        e.account['accounttype'] = 2
    else:
        e.user = CloudError('CloudStack error 431: entity does not exist', rejected=True)
    await push.deliver(e.service)
    assert not e.sent and not e.store.all('SELECT * FROM push_subscriptions')


@pytest.mark.parametrize('answer,kept,again', [
    (404, 0, 0), (410, 0, 0), (403, 1, 0), (302, 1, 0), (429, 1, 1), (503, 1, 1),
    (httpx.ConnectError('refused'), 1, 1), (httpx.ReadTimeout('late'), 1, 0)])
async def test_answers_of_the_push_service(hub, caplog, monkeypatch, answer, kept, again):
    e = hub
    await push.subscribe(e.service, OWNER, Browser('phone').subscription)
    row = await ask(e)
    e.answers = [httpx.Response(302, headers={'location': 'https://127.0.0.1/'}) if answer == 302 else answer]
    monkeypatch.setattr(logging, 'basicConfig', lambda **kwargs: None)
    configure_logging()
    await push.deliver(e.service)
    await push.deliver(e.service)
    assert len(e.store.all('SELECT * FROM push_subscriptions')) == kept
    assert len(e.sent) == 1 + again
    assert '/send/' not in caplog.text  # the address is a capability
    assert e.store.one('SELECT status FROM escalation_requests WHERE id=?', (row['id'],))['status'] == 'pending'


@pytest.mark.parametrize('address', [
    '127.0.0.1', '10.0.0.1', '172.16.0.1', '192.168.1.1', '169.254.169.254', '100.100.100.100', '0.0.0.0', '224.0.0.1',
    '::1', '::', 'fe80::1', 'fd7a:115c:a1e0::1', '::ffff:127.0.0.1', '::10.0.0.1', '64:ff9b::a00:1', '2002:a00:1::1', 'ff0e::1'])
async def test_internal_addresses_are_refused_when_subscribing_and_when_sending(hub, address):
    e, phone = hub, Browser('phone')
    e.hosts['push.example.net'] = [PUBLIC, address]
    with pytest.raises(ValueError, match='public'):
        await push.subscribe(e.service, OWNER, phone.subscription)
    e.hosts['push.example.net'] = [PUBLIC]
    await push.subscribe(e.service, OWNER, phone.subscription)
    await ask(e)
    e.hosts['push.example.net'] = [address]  # the name changed its answer afterwards
    await push.deliver(e.service)
    assert not e.sent


@pytest.mark.parametrize('url', [
    'http://push.example.net/x', 'https://push.example.net:8443/x', 'https://user@push.example.net/x', 'https:///x',
    'https://push.example.net/x#y', pytest.param('https://push.example.net/' + 'x' * 2048, id='too-long'), 'file:///etc/passwd', '', None, 5, ['x']])
async def test_other_endpoint_forms_are_refused(hub, url):
    with pytest.raises(ValueError, match='invalid push subscription'):
        await push.subscribe(hub.service, OWNER, {**Browser('phone').subscription, 'endpoint': url})
    assert not hub.store.all('SELECT * FROM push_subscriptions')


@pytest.mark.parametrize('keys', [{}, None, {'p256dh': 'AAAA', 'auth': 'AAAA'},
                                  {'p256dh': push.b64(b'\x04' + b'\x01' * 64), 'auth': push.b64(b'a' * 16)}])
async def test_invalid_browser_keys_are_refused(hub, keys):
    with pytest.raises(ValueError, match='invalid push subscription'):
        await push.subscribe(hub.service, OWNER, {**Browser('phone').subscription, 'keys': keys})


async def test_the_oldest_device_gives_way_past_the_limit_and_a_browser_has_one_owner(hub):
    for index in range(push.DEVICES_PER_HUMAN + 1):
        await push.subscribe(hub.service, OWNER, Browser(f'device-{index}').subscription)
    assert len(hub.store.all('SELECT * FROM push_subscriptions')) == push.DEVICES_PER_HUMAN
    assert not push.subscribed(hub.service, OWNER, Browser('device-0').url)
    device = push.subscribed(hub.service, OWNER, Browser('device-1').url)
    await push.subscribe(hub.service, {**OWNER, 'userid': 'other'}, Browser('device-1').subscription)
    assert not push.subscribed(hub.service, OWNER, Browser('device-1').url)
    push.unsubscribe(hub.service, {**OWNER, 'userid': 'other'}, device)
    assert len(hub.store.all('SELECT * FROM push_subscriptions')) == push.DEVICES_PER_HUMAN - 1


def test_a_tapped_notification_survives_the_sign_in_redirect():
    async def identity(token):
        raise PermissionError('Login required')
    app = FastAPI()
    app.add_middleware(SessionGuard, auth=SimpleNamespace(identity=identity), origin='https://hub.example')
    with TestClient(app, base_url='https://hub.example', follow_redirects=False) as client:
        target = '/?' + urlencode({'approval': 'Main & "Agent"', 'other': '1'})
        assert client.get(target).headers['location'] == '/login?' + urlencode({'approval': 'Main & "Agent"'})
        assert client.get('/').headers['location'] == '/login'
        assert client.get('/sw.js').status_code == 401



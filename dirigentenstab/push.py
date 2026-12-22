"""Web Push (RFC 8030/8291/8292): tell the owner's devices that an agent needs a decision, naming only the agent."""

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import time
from contextlib import suppress

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .cloud import CloudError
from .limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT

DEVICES_PER_HUMAN = 10
TTL_SECONDS = 3600  # an unreachable phone hears about it for this long
RETRY_SECONDS = 60
GIVE_UP_SECONDS = 86400  # an approval this old is no longer announced
SEND_SECONDS = 15
# The contact VAPID asks for: the same for every installation, so it tells a push service nothing about this one.
CONTACT = 'https://github.com/candlelightner/dirigentenstab'
GLOBAL_UNICAST = ipaddress.ip_network('2000::/3')


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def public_point(key):
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def vapid_key(store):
    """The hub's signing key, created on first use. Every subscription is bound to it."""
    sql = "SELECT value FROM platform_settings WHERE name='push_vapid_key'"
    row = store.one(sql)
    if not row:
        fresh = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
        store.execute("INSERT OR IGNORE INTO platform_settings VALUES('push_vapid_key',?)", (store.seal(fresh).decode(),))
        row = store.one(sql)
    return ec.derive_private_key(store.open(row['value']), ec.SECP256R1())


def authorization(key, audience):
    """VAPID header (RFC 8292): an ES256 JWT for one push service."""
    unsigned = '.'.join(b64(json.dumps(part, separators=(',', ':')).encode()) for part in (
        {'typ': 'JWT', 'alg': 'ES256'}, {'aud': audience, 'exp': int(time.time()) + 12 * 3600, 'sub': CONTACT}))
    r, s = decode_dss_signature(key.sign(unsigned.encode(), ec.ECDSA(hashes.SHA256())))
    return f'vapid t={unsigned}.{b64(r.to_bytes(32) + s.to_bytes(32))}, k={b64(public_point(key))}'


def topic(key, agent_id):
    """Stable per agent, so a newer message replaces the older one; keyed, because the root agents' ids are the same everywhere."""
    return hmac.new(key.private_numbers().private_value.to_bytes(32), agent_id.encode(), hashlib.sha256).hexdigest()[:32]


def encrypt(plaintext, p256dh, auth, *, salt=None, key=None):
    """One aes128gcm record (RFC 8188) only the subscribed browser can read (RFC 8291)."""
    salt, key = salt or os.urandom(16), key or ec.generate_private_key(ec.SECP256R1())
    ours = public_point(key)

    def derive(secret, salt, info, length):
        return HKDF(hashes.SHA256(), length, salt, info).derive(secret)
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh))
    secret = derive(shared, auth, b'WebPush: info\0' + p256dh + ours, 32)
    content_key = derive(secret, salt, b'Content-Encoding: aes128gcm\0', 16)
    nonce = derive(secret, salt, b'Content-Encoding: nonce\0', 12)
    return (salt + (4096).to_bytes(4) + bytes([len(ours)]) + ours
            + AESGCM(content_key).encrypt(nonce, plaintext + b'\x02', None))


def endpoint(value):
    """The browser names this URL and the server requests it: HTTPS on the default port only."""
    try:
        url = httpx.URL(value)
    except (TypeError, httpx.InvalidURL):
        raise ValueError('Invalid push service address') from None
    if (len(value) > 2048 or url.scheme != 'https' or not url.host or url.port or url.userinfo or url.fragment):
        raise ValueError('Invalid push service address')
    return url


def is_public(address):
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    # is_global alone accepts multicast and IPv6 forms that embed a private IPv4 address (NAT64, IPv4-compatible).
    return ip.is_global and not ip.is_multicast and (ip.version == 4 or ip in GLOBAL_UNICAST)


async def resolve(host):
    """The addresses to connect to. One internal address refuses the host; the name is never resolved again."""
    async with asyncio.timeout(5):
        found = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(entry[4][0] for entry in found))
    if not addresses or not all(is_public(address) for address in addresses):
        raise ValueError('The push service address is not a public internet address')
    return addresses


async def post(url, addresses, headers, content):
    """Send to the checked addresses themselves; TLS still verifies the host name. Only the status is read."""
    async with asyncio.timeout(SEND_SECONDS), httpx.AsyncClient(
            timeout=httpx.Timeout(10, connect=4), follow_redirects=False, trust_env=False) as client:  # a proxy would resolve the name again
        for address in addresses[:3]:  # three connect timeouts fit into SEND_SECONDS
            try:
                async with client.stream('POST', url.copy_with(host=address), content=content,
                                         headers={**headers, 'Host': url.raw_host.decode()},
                                         extensions={'sni_hostname': url.raw_host.decode()}) as response:
                    return response.status_code
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if address == addresses[:3][-1]:
                    raise


def _owner(identity):
    if identity.get('_agent_id') or identity.get('type') != 1:
        raise PermissionError('Escalation decisions require the human platform administrator')
    return identity['userid']


async def subscribe(service, identity, subscription):
    """Remember this browser for this human; past the limit the oldest device is dropped."""
    human = _owner(identity)
    try:
        url, keys = endpoint(subscription['endpoint']), subscription['keys']
        saved = {'endpoint': str(url), 'p256dh': keys['p256dh'], 'auth': keys['auth']}
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(saved['p256dh']))
        if len(unb64(saved['p256dh'])) != 65 or len(unb64(saved['auth'])) != 16:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError('The browser returned an invalid push subscription') from None
    try:
        await resolve(url.raw_host.decode())
    except OSError:
        raise ValueError('The hub cannot find the push service of this browser') from None
    device = hashlib.sha256(saved['endpoint'].encode()).hexdigest()
    with service.store.connect() as conn:
        conn.execute('INSERT INTO push_subscriptions(id,human_id,sealed,created) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE '
                     'SET human_id=excluded.human_id,sealed=excluded.sealed,created=excluded.created',
                     (device, human, service.store.seal(saved), time.time()))
        conn.execute('DELETE FROM push_subscriptions WHERE human_id=? AND id NOT IN (SELECT id FROM push_subscriptions '
                     'WHERE human_id=? ORDER BY created DESC LIMIT ?)', (human, human, DEVICES_PER_HUMAN))
    service.store.audit(human, 'push-subscribe', device)
    return device


def subscribed(service, identity, address):
    """This browser's device id while the hub still holds it for this human."""
    row = service.store.one('SELECT id FROM push_subscriptions WHERE id=? AND human_id=?',
                            (hashlib.sha256(str(address).encode()).hexdigest(), identity['userid']))
    return row and row['id']


def unsubscribe(service, identity, device):
    if service.store.execute('DELETE FROM push_subscriptions WHERE id=? AND human_id=?', (device, identity['userid'])):
        service.store.audit(identity['userid'], 'push-unsubscribe', device)


async def decidable_domains(service, human):
    """Domains whose approvals this human may decide right now, or None once CloudStack no longer lets them.

    Phones are locked and browser sessions expire, so CloudStack is asked through Global Admin, not the human's session.
    """
    cloud = await service.cloud_client(await service.agent(GLOBAL_ADMIN_AGENT))
    try:
        users = (await cloud.raw('listUsers', {'id': human, 'listall': True})).get('user', [])
    except CloudError as exc:
        if exc.rejected and ' 431:' in str(exc):  # CloudStack's answer to the id of a deleted user
            return None
        raise
    user = next((row for row in users if row['id'] == human), None)
    if not user or user.get('state') != 'enabled':
        return None
    accounts = (await cloud.raw('listAccounts', {'name': user['account'], 'domainid': user['domainid'],
                                                 'listall': True})).get('account', [])
    account = next((row for row in accounts if row['name'] == user['account'] and row['domainid'] == user['domainid']), None)
    if not account or account.get('state') != 'enabled' or int(account.get('accounttype', -1)) != 1:
        return None
    return {row['id'] for row in (await cloud.raw('listDomains', {'listall': True})).get('domain', [])}


async def _send(service, key, row):
    from .web_sidebar import agent_label  # the name the hub shows; that module imports this one
    store, claim = service.store, (row['request_id'], row['device'])
    saved = store.open(row['sealed'])
    url = endpoint(saved['endpoint'])
    host = url.raw_host.decode()
    try:
        addresses = await resolve(host)
        body = encrypt(json.dumps({'agent': agent_label(row)}).encode(), unb64(saved['p256dh']), unb64(saved['auth']))
        # Claimed before sending: a crash can lose this message but never repeat it. Decided requests are not claimed.
        if not store.execute("INSERT OR IGNORE INTO push_deliveries SELECT r.id,s.id,? FROM escalation_requests r "
                             "JOIN push_subscriptions s ON s.id=? AND s.human_id=r.human_id WHERE r.id=? AND r.status='pending'",
                             (time.time(), claim[1], claim[0])):
            return
        status = await post(url, addresses, {
            'Authorization': authorization(key, 'https://' + host),
            'Content-Encoding': 'aes128gcm', 'Content-Type': 'application/octet-stream', 'TTL': str(TTL_SECONDS),
            'Urgency': 'high', 'Topic': topic(key, row['agent_id'])}, body)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        status = type(exc).__name__
    except (OSError, ValueError, httpx.HTTPError) as exc:  # not claimed yet, or possibly delivered
        logging.getLogger(__name__).warning('Push through %s failed: %s', host, type(exc).__name__)
        return
    if status in {404, 410}:
        store.execute('DELETE FROM push_subscriptions WHERE id=?', (claim[1],))
    elif not isinstance(status, int) or status == 429 or status >= 500:  # certainly not delivered: try again later
        store.execute('DELETE FROM push_deliveries WHERE request_id=? AND subscription_id=?', claim)
    if not isinstance(status, int) or status >= 300:
        logging.getLogger(__name__).warning('Push through %s failed: %s', host, status)


async def deliver(service):
    """Send every pending approval once to each device of the human who may decide it."""
    rows = service.store.all(
        'SELECT r.id AS request_id,r.human_id,r.agent_id,a.name,a.id=? AS is_main,a.domain_id,s.id AS device,s.sealed '
        'FROM escalation_requests r JOIN agents a ON a.id=r.agent_id AND a.enabled=1 '
        'JOIN push_subscriptions s ON s.human_id=r.human_id AND s.created<=r.created '
        'LEFT JOIN push_deliveries d ON d.request_id=r.id AND d.subscription_id=s.id '
        "WHERE r.status='pending' AND r.created>? AND d.request_id IS NULL ORDER BY r.created",
        (APP_ROOT_AGENT, time.time() - GIVE_UP_SECONDS))
    devices = {}
    for human in {row['human_id'] for row in rows}:
        domains = await decidable_domains(service, human)
        if domains is None:
            service.store.execute('DELETE FROM push_subscriptions WHERE human_id=?', (human,))
            service.store.audit(human, 'push-revoked')
            continue
        for row in rows:
            if row['human_id'] == human and row['domain_id'] in domains:
                devices.setdefault(row['device'], []).append(row)
    if not devices:
        return
    key = vapid_key(service.store)

    async def send_all(waiting):
        for row in waiting:
            await _send(service, key, row)
    for result in await asyncio.gather(*map(send_all, devices.values()), return_exceptions=True):
        if isinstance(result, Exception):
            logging.getLogger(__name__).warning('Push delivery failed: %s', type(result).__name__)


async def deliver_periodically(service, interval=RETRY_SECONDS):
    """Runs beside the agents: woken by a new request, and at intervals for what a restart or an outage left."""
    while True:
        service.push_wake.clear()
        try:
            await deliver(service)
        except Exception as exc:
            logging.getLogger(__name__).warning('Push delivery failed: %s', type(exc).__name__)
        with suppress(TimeoutError):
            async with asyncio.timeout(interval):
                await service.push_wake.wait()

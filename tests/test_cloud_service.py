import asyncio
import base64
import collections
from datetime import datetime, timezone
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from dirigentenstab import cloud as cloud_module
from dirigentenstab import service as service_module
from dirigentenstab.cloud import Cloud, CloudError, redact, validate
from dirigentenstab.gpu import GPU_COMMANDS, GPU_CONTEXT
from dirigentenstab.limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT
from dirigentenstab.service import Service
from dirigentenstab.signing import sign
from dirigentenstab.store import Store


NATIVE_APIS = frozenset('listApis listDomains listAccounts listUsers listVirtualMachines listServiceOfferings '
                        'listVolumes listOsTypes deployVirtualMachine destroyVirtualMachine createTemplate '
                        'changeServiceForVirtualMachine futureNativeOperation'.split())


@pytest.fixture
def store(tmp_path):
    master = tmp_path / 'master'
    master.write_bytes(Fernet.generate_key())
    return Store(str(tmp_path / 'state.db'), str(master))


def add_parent(store):
    store.execute('INSERT INTO providers(id,name,protocol,base_url,api_key,default_model) VALUES(?,?,?,?,?,?)',
                  ('provider', 'Local', 'chat', 'http://inference/v1', store.seal('provider-secret'), 'default'))
    credentials = {'id': 'old-key', 'apikey': 'parent-api', 'secretkey': 'parent-secret'}
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,provider_id,'
                  'model,instructions) VALUES(?,?,?,?,?,?,?,?,?)',
                  ('parent', 'Parent', 'parent-domain', 'parent-account', 'parent-user',
                   store.seal(credentials), 'provider', 'parent-model', 'Parent instructions'))
    return credentials


async def test_agent_thinking_configuration_is_persistent_and_older_callers_preserve_it(store):
    credentials = add_parent(store)
    service = Service(store, SimpleNamespace())

    async def authorize(identity, agent_id):
        if identity['userid'] != 'owner' or agent_id != 'parent':
            raise PermissionError('Agent outside your CloudStack domain')
        return await service.agent(agent_id)

    async def chain(agent):
        return [agent]
    service.authorize, service.agent_chain = authorize, chain
    identity = {'userid': 'owner', 'type': 2}
    assert (await service.agent('parent'))['thinking'] == 'default'
    await service.update_agent(identity, 'parent', 'provider', 'parent-model', 'Updated prompt', thinking='high')
    await service.update_agent(identity, 'parent', 'provider', 'parent-model', 'Another prompt')
    agent = await service.agent('parent')
    assert agent['thinking'] == 'high' and agent['instructions'] == 'Another prompt'
    assert store.open(agent['credentials']) == credentials
    with pytest.raises(PermissionError):
        await service.update_agent({'userid': 'other', 'type': 2}, 'parent', 'provider', '', '', thinking='off')
    assert (await service.agent('parent'))['thinking'] == 'high'
    # Providers may advertise new effort names without an application release.
    await service.update_agent(identity, 'parent', 'provider', 'parent-model', '', thinking='provider-level')
    assert (await service.agent('parent'))['thinking'] == 'provider-level'


@pytest.mark.parametrize('thinking', ['', 'High', 'high\n', 'a' * 33, False, {'effort': 'high'}])
async def test_invalid_thinking_level_cannot_partially_change_agent_configuration(store, thinking):
    add_parent(store)
    service = Service(store, SimpleNamespace())

    async def authorize(identity, agent_id):
        return await service.agent(agent_id)

    service.authorize = authorize
    before = await service.agent('parent')
    with pytest.raises(ValueError, match='Invalid thinking level'):
        await service.update_agent({'userid': 'owner', 'type': 1}, 'parent', 'provider', 'changed', 'changed', thinking=thinking)
    assert await service.agent('parent') == before


def java_reference_request():
    return {'command': 'deployVirtualMachine', 'response': 'json', 'name': 'A b+c*~d/e=f&g%\u00e4\u20ac\U0001f648\n"\'()!',
            'tags[0].key': 'Owner', 'tags[0].value': 'x', 'tags[10].key': 'T', 'id': ''}


def test_signature_equals_the_one_cloudstacks_java_code_computes():
    # The value comes from running the statements of ApiServer.verifyRequest (4.23.0.0) in Java 17.
    signed = sign(java_reference_request(), {'apikey': 'Test-Key_1', 'secretkey': 'Test-Secret'},
                  now=datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc))
    assert signed['expires'] == '2026-12-22T10:10:00Z' and signed['signatureversion'] == '3'
    assert signed['signature'] == 'xZUptVTICu0aijgOTsOJgPH5XTc='


async def test_request_is_a_signed_post_with_literal_values_and_no_secret_in_the_url(cloudstack, tmp_path, caplog):
    caplog.set_level('DEBUG')
    cloud = Cloud(cloudstack.settings, cloudstack.credentials)
    marker = tmp_path / 'shell-was-invoked'
    values = {'name': f'$(touch {marker}) | cat; printf ~*+ä€\n&x=1', 'tags[0].key': 'k', 'tags[10].key': 'l',
              'password': 'guest-password', 'empty': ''}
    assert await cloud.raw('listVirtualMachines', {**values, 'listall': True, 'page': 2}) == {'success': True}
    request, = cloudstack.requests
    assert request.path == '/client/api'
    assert {**values, 'listall': 'true', 'page': '2'}.items() <= request.values.items()
    assert 'unit-secret-key' not in str(request.values) and not marker.exists()
    assert all(secret not in caplog.text for secret in ('unit-api-key', 'unit-secret-key', 'guest-password'))


async def test_connections_are_reused_within_bounds_and_cookies_are_not_kept(cloudstack):
    cloud = Cloud(cloudstack.settings, cloudstack.credentials)
    for _ in range(3):
        await cloud.raw('listZones')
    assert len({request.connection for request in cloudstack.requests}) == 1
    assert not any('Cookie' in request.headers for request in cloudstack.requests)
    busy, peak = 0, 0

    def slow(values):
        nonlocal busy, peak
        busy += 1
        peak = max(peak, busy)
        time.sleep(0.05)
        busy -= 1
        return 200, {'listzonesresponse': {}}
    cloudstack.answer = slow
    await asyncio.gather(*(cloud.raw('listZones') for _ in range(12)))
    assert 1 < peak <= 4
    other = Cloud(cloudstack.settings, cloudstack.credentials)
    await other.raw('listZones')
    assert cloudstack.requests[-1].connection not in {request.connection for request in cloudstack.requests[:-1]}


@pytest.mark.parametrize('answer', [
    (None, None), (502, b'<html>Bad gateway</html>'), (403, b'<html>proxy</html>'), (200, b''), (200, b'{"cut'), (200, b'[]'),
    (302, b''), (503, {'message': 'proxy'}), (530, {'deployvirtualmachineresponse': {'errorcode': 530, 'errortext': 'x'}}),
])
async def test_a_lost_or_unclear_answer_is_uncertain_and_never_sent_again(cloudstack, answer):
    cloud = Cloud(cloudstack.settings, cloudstack.credentials)
    await cloud.raw('listZones')  # the change then uses a connection that is already open
    cloudstack.answer = lambda values: answer
    with pytest.raises(CloudError) as error:
        await cloud.raw('deployVirtualMachine', {'name': 'vm'})
    assert not error.value.rejected
    assert [request.values['command'] for request in cloudstack.requests] == ['listZones', 'deployVirtualMachine']


async def test_connections_close_at_shutdown_and_after_a_key_change_but_never_under_a_request(store, cloudstack):
    add_parent(store)
    native = ProvisioningCloud()
    service = rotation_service(store, native)
    del service.client, service.cloud_client  # the real clients, with real connections
    service.settings = cloudstack.settings

    async def client():
        """The agent's client after one request, and what it has open."""
        cloud = await service.cloud_client(store.one("SELECT * FROM agents WHERE id='parent'"))
        await cloud.raw('listZones')
        return cloud, cloud._http

    def use(pair):
        cloudstack.credentials.update({key: pair[key] for key in ('apikey', 'secretkey')})

    async def validated(call, agent, credentials):
        return credentials
    service._validate_credentials = validated
    use(store.open(store.one('SELECT credentials FROM agents')['credentials']))
    old, http = await client()

    started, finish = threading.Event(), threading.Event()

    def slow(values):
        started.set()
        finish.wait(10)
        return 200, {'deployvirtualmachineresponse': {'id': 'vm'}}
    cloudstack.answer = slow
    request = asyncio.create_task(old.raw('deployVirtualMachine'))
    await asyncio.to_thread(started.wait, 10)
    await service.close()
    assert not http.is_closed
    finish.set()
    assert await request == {'id': 'vm'}

    cloudstack.answer = lambda values: (200, {'listzonesresponse': {}})
    await service.rotate_credentials({'userid': 'human'}, 'parent')
    assert http.is_closed
    use(store.open(store.one('SELECT credentials FROM agents')['credentials']))
    replaced, http = await client()
    assert replaced is not old
    await service.revoke_agent({'userid': 'human'}, 'parent')
    assert http.is_closed
    _, http = await client()  # a late call opens a new one, which the shutdown closes
    await service.close()
    await service.close()
    assert http.is_closed


async def test_unreachable_cloudstack_is_an_uncertain_error():
    cloud = Cloud(SimpleNamespace(cloudstack_url='http://127.0.0.1:9/client/api'), {'apikey': 'unit-api-key', 'secretkey': 's'})
    with pytest.raises(CloudError, match='could not be reached') as error:
        await cloud.raw('listZones')
    assert not error.value.rejected


async def test_response_size_is_limited_and_leaves_the_client_usable(cloudstack):
    cloud = Cloud(cloudstack.settings, cloudstack.credentials)
    cloudstack.answer = lambda values: (200, b' ' * 5_000_000 + b'{"listapisresponse":{"count":1}}')
    assert await cloud.raw('listApis') == {'count': 1}  # the API catalogue may be larger
    with pytest.raises(CloudError, match='size limit') as error:
        await cloud.raw('listVirtualMachines')
    assert not error.value.rejected
    cloudstack.answer = lambda values: (200, {'listzonesresponse': {'count': 2}})
    assert await cloud.raw('listZones') == {'count': 2}


async def test_a_request_without_an_answer_times_out(cloudstack, monkeypatch):
    original_timeout = asyncio.timeout
    monkeypatch.setattr(cloud_module.asyncio, 'timeout', lambda seconds: original_timeout(0.2 if seconds == 90 else seconds))
    cloudstack.answer = lambda values: time.sleep(1) or (200, {'x': {}})
    with pytest.raises(TimeoutError):
        await Cloud(cloudstack.settings, cloudstack.credentials).raw('deployVirtualMachine')
    assert len(cloudstack.requests) == 1


async def test_wrong_secret_is_a_definite_rejection(cloudstack):
    with pytest.raises(CloudError, match='401') as error:
        await Cloud(cloudstack.settings, {**cloudstack.credentials, 'secretkey': 'other'}).raw('deployVirtualMachine')
    assert error.value.rejected


@pytest.mark.parametrize('denied', [False, True])
async def test_metadata_denial_cannot_block_or_replace_native_request(cloudstack, denied):
    def answer(values):
        if values['command'] == 'listApis' or values['deny'] == 'true':
            return 403, {'errorresponse': {'errorcode': 403, 'errortext': 'Native account denied unit-api-key'}}
        return 200, {'futurenativeoperationresponse': {'name': values['name']}}
    cloudstack.answer = answer
    cloud = Cloud(cloudstack.settings, cloudstack.credentials)
    params = {'name': 'native caller value', 'deny': denied}
    if denied:
        with pytest.raises(CloudError, match='403') as failure:
            await cloud.execute('futureNativeOperation', params)
        assert failure.value.rejected and 'unit-api-key' not in str(failure.value)
    else:
        assert await cloud.execute('futureNativeOperation', params) == {'name': 'native caller value'}
    assert [request.values['command'] for request in cloudstack.requests] == ['listApis', 'futureNativeOperation']


async def test_native_quota_error_is_useful_and_redacts_credentials_and_userdata(cloudstack):
    cloudstack.answer = lambda values: (535, {'deployvirtualmachineresponse': {
        'uuidList': [], 'errorcode': 535, 'cserrorcode': 4350,
        'errortext': 'GPU limit exceeded unit-api-key unit-secret-key ' + values['userdata']}})
    userdata = 'private-guest-host-key-material' * 4
    with pytest.raises(CloudError, match='GPU limit exceeded') as error:
        await Cloud(cloudstack.settings, cloudstack.credentials).raw('deployVirtualMachine', {'userdata': userdata})
    assert error.value.rejected
    assert '535' in str(error.value)
    assert all(secret not in str(error.value) for secret in ('unit-api-key', 'unit-secret-key', userdata))


def test_redaction_covers_nested_unknown_keys_known_values_and_private_key_blocks():
    secret = 'unit-known-secret'
    result = redact({'apiKey': 'other-user-key', 'nested': [{'sessionkey': 'unknown-session',
                     'output': f'before {secret} after', 'note': '-----BEGIN OPENSSH PRIVATE KEY-----\n'
                     'untrusted private data\n-----END OPENSSH PRIVATE KEY-----'}],
                     'userdata': 'base64-private-hostkey', 'ordinary': 42}, {secret})
    assert result['ordinary'] == 42
    assert result['apiKey'] == result['userdata'] == '[redacted]'
    assert result['nested'][0]['sessionkey'] == '[redacted]'
    assert secret not in str(result) and 'untrusted private data' not in str(result)


@pytest.mark.parametrize('params', [{}, {'id': 'not-a-uuid'}, {'id': '00000000-0000-0000-0000-000000000001',
                                                         'enabled': 'true'}])
def test_discovered_metadata_is_a_real_validation_boundary(params):
    metadata = {'params': [{'name': 'id', 'type': 'uuid', 'required': True},
                           {'name': 'enabled', 'type': 'boolean'}]}
    with pytest.raises(ValueError):
        validate(metadata, params)


async def test_all_native_apis_use_the_same_agent_identity_without_an_app_permission_filter(monkeypatch):
    cloud = Cloud(SimpleNamespace(), {'apikey': 'runtime-api', 'secretkey': 'runtime-secret'})
    calls = []

    async def catalogue(**kwargs):
        return {}

    async def raw(command, params):
        assert cloud.credentials == {'apikey': 'runtime-api', 'secretkey': 'runtime-secret'}
        calls.append(command)
        return {'success': True}

    monkeypatch.setattr(cloud, 'catalogue', catalogue)
    monkeypatch.setattr(cloud, 'raw', raw)
    for command in ('registerUserKeys', 'createStoragePool', 'addHost'):
        assert await cloud.execute(command, {}) == {'success': True}
    with pytest.raises(ValueError, match='Invalid CloudStack command'):
        await cloud.execute('listVirtualMachines;id', {})
    assert calls == ['registerUserKeys', 'createStoragePool', 'addHost']


class ProvisioningCloud:
    def __init__(self, fail_after=None):
        self.calls, self.domains, self.accounts = [], [], []
        self.keys, self.key_number = {}, 0
        self.key_rules = {}
        self.fail_after, self.failed, self.validation_failed = fail_after, False, False
        self.invalid_replacement, self.invalid_user = False, False
        self.parent_domain = {'id': 'parent-domain', 'name': 'Parent', 'path': 'ROOT/Parent', 'level': 1}
        self.parent_account = {'id': 'parent-account', 'name': 'Parent', 'domainid': 'parent-domain',
                               'accounttype': 2, 'state': 'enabled'}
        self.parent_user = {'id': 'parent-user', 'accountid': 'parent-account', 'domainid': 'parent-domain',
                            'username': 'Parent', 'account': 'Parent', 'state': 'enabled', 'accounttype': 2}
        self.extra_users = []

    def users(self):
        return [self.parent_user, *[user for account in self.accounts for user in account['user']], *self.extra_users]

    async def catalogue(self, **kwargs):
        raise AssertionError('Credential issuance must not derive permissions from a Python API catalogue')

    async def raw(self, command, params=None):
        params = params or {}
        self.calls.append((command, params.copy()))
        if command == 'listDomains':
            if params.get('id') == 'parent-domain':
                return {'domain': [self.parent_domain]}
            return {'domain': self.domains}
        if command == 'createDomain':
            result = {'id': 'child-domain', 'name': params['name'], 'parentdomainid': params['parentdomainid']}
            self.domains.append(result)
            response = {'domain': result}
        elif command == 'listAccounts':
            values = [self.parent_account, *self.accounts]
            return {'account': [a for a in values if
                    (not params.get('id') or a['id'] == params['id']) and
                    (not params.get('name') or a['name'] == params['name']) and
                    (not params.get('domainid') or a['domainid'] == params['domainid'])]}
        elif command == 'createAccount':
            suffix = str(len(self.accounts) or '')
            user = {'id': 'child-user' + suffix, 'username': params['username'], 'account': params['account'],
                    'accountid': 'child-account' + suffix, 'domainid': params['domainid'], 'state': 'enabled', 'accounttype': 2}
            result = {'id': 'child-account' + suffix, 'name': params['account'], 'domainid': params['domainid'],
                      'accounttype': params['accounttype'], 'state': 'enabled', 'user': [user]}
            self.accounts.append(result)
            response = {'account': result}
        elif command == 'listUsers':
            return {'user': [u for u in self.users() if
                    (not params.get('id') or u['id'] == params['id']) and
                    (not params.get('account') or u['account'] == params['account']) and
                    (not params.get('domainid') or u['domainid'] == params['domainid'])]}
        elif command == 'listUserKeys':
            return {'userapikey': [key for key in self.keys.values() if key.get('userid') == params['userid']]}
        elif command == 'listUserKeyRules':
            rules = self.key_rules.get(params['keypairid'], [])
            return {'count': len(rules), 'keypermission': rules}
        elif command == 'registerUserKeys':
            assert set(params) == {'id', 'name'}
            self.key_number += 1
            key_id = 'key-' + str(self.key_number)
            user = next(u for u in self.users() if u['id'] == params['id'])
            result = {'id': key_id, 'name': params['name'], 'apikey': key_id + '-api',
                      'secretkey': key_id + '-secret', 'userid': user['id'], 'state': 'Enabled',
                      'accountid': user['accountid'], 'domainid': user['domainid']}
            self.keys[key_id] = result
            response = {'userkeys': result}
        elif command == 'deleteUserKeys':
            del self.keys[params['keypairid']]
            response = {'success': True}
        else:
            raise AssertionError(command)
        if self.fail_after == command and not self.failed:
            self.failed = True
            raise CloudError('Response lost after committed CloudStack operation')
        return response


def provisioning_service(store, cloud):
    service = Service(store, SimpleNamespace(max_output=65536))
    async def chain(agent):
        return [agent]
    service.agent_chain = chain

    class CredentialClient:
        def __init__(self, credentials):
            self.credentials = credentials

        async def raw(self, command, params):
            key = cloud.keys.get(self.credentials.get('id'))
            if not key or any(key[k] != self.credentials.get(k) for k in ('apikey', 'secretkey')):
                raise PermissionError('Invalid signed credential')
            if cloud.fail_after == 'validation' and not cloud.validation_failed:
                cloud.validation_failed = True
                raise CloudError('Temporary validation outage')
            if command == 'listDomains':
                return {'domain': [] if cloud.invalid_replacement else [{'id': params['id']}]}
            if command == 'listUsers' and cloud.invalid_user:
                return {'user': [{**cloud.parent_user, 'id': 'foreign-user'}]}
            return await cloud.raw(command, params)

    async def cloud_client(agent):
        return cloud

    service.cloud_client, service.client = cloud_client, CredentialClient
    return service


def rotation_service(store, cloud):
    service = provisioning_service(store, cloud)
    row = store.one('SELECT * FROM agents WHERE id=?', ('parent',))
    pairs = Service._pairs(store.open(row['credentials']))
    legacy = store.one('SELECT credentials FROM legacy_agent_credentials WHERE agent_id=?', ('parent',))
    if legacy:
        pairs += Service._pairs(store.open(legacy['credentials']))
    for pair in pairs:
        cloud.keys[pair['id']] = {**pair, 'name': 'prior-' + pair['id'], 'userid': 'parent-user',
                                  'accountid': 'parent-account', 'domainid': 'parent-domain', 'state': 'Enabled'}

    async def authorized(identity, agent_id, **kwargs):
        return store.one('SELECT * FROM agents WHERE id=?', (agent_id,))

    async def human_call(identity, command, params=None):
        return await cloud.raw(command, params)

    service.authorize, service.human_call = authorized, human_call
    return service


async def test_key_inventory_pairs_pagesize_with_page_required_by_cloudstack(store):
    add_parent(store)
    cloud = ProvisioningCloud()
    service = rotation_service(store, cloud)
    await service._owned_keys(cloud.raw, await service.agent('parent'))
    paginated = [(command, params) for command, params in cloud.calls if 'pagesize' in params]
    assert {command for command, _ in paginated} == {'listUsers', 'listUserKeys'}
    assert all(params['page'] == 1 for _, params in paginated)


@pytest.mark.parametrize('apis', [[], ['registerUserKeys']])  # registering alone is not enough
async def test_cloudstack_without_native_key_pairs_is_rejected_before_any_provisioning(store, apis):
    service = Service(store, SimpleNamespace())

    class Cloud:
        async def raw(self, command):
            assert command == 'listApis'
            return {'api': [{'name': name} for name in apis]}

    service.client = lambda credentials: Cloud()
    with pytest.raises(RuntimeError, match='lacks the native key-pair API.*listUserKeys'):
        await service.bootstrap({})
    assert not store.all('SELECT id FROM provisioning') and not store.all('SELECT id FROM agents')


async def test_subgroup_checks_actual_generated_native_path_before_cloud_creation(store):
    add_parent(store)
    cloud = ProvisioningCloud()
    cloud.parent_domain.update(name='A' * 220, path='ROOT/' + 'A' * 220)
    service = provisioning_service(store, cloud)
    with pytest.raises(ValueError, match='domain path'):
        await service.create_subgroup('parent', 'Research')
    assert not cloud.domains and not cloud.accounts and not cloud.keys


async def test_retry_keeps_inherited_provider_and_model_together_when_parent_configuration_changes(store):
    add_parent(store)
    cloud = ProvisioningCloud('createDomain')
    with pytest.raises(CloudError):
        await provisioning_service(store, cloud).create_subgroup('parent', 'Research')
    store.execute('INSERT INTO providers(id,name,protocol,base_url,api_key,default_model) VALUES(?,?,?,?,?,?)',
                  ('new-provider', 'New local', 'chat', 'http://other/v1', store.seal('new-key'), 'new-model'))
    store.execute('UPDATE agents SET provider_id=?,model=? WHERE id=?', ('new-provider', 'new-model', 'parent'))
    child = await provisioning_service(store, cloud).create_subgroup('parent', 'Research')
    row = store.one('SELECT provider_id,model FROM agents WHERE id=?', (child['id'],))
    assert row == {'provider_id': 'provider', 'model': 'parent-model'}


@pytest.mark.parametrize('failure', ['createDomain', 'createAccount', 'registerUserKeys', 'validation'])
async def test_provisioning_resumes_with_one_native_pair_and_no_permission_rules(store, failure):
    add_parent(store)
    cloud = ProvisioningCloud(failure)
    with pytest.raises(CloudError):
        await provisioning_service(store, cloud).create_subgroup('parent', 'Research')
    pending = store.one('SELECT * FROM provisioning')
    assert pending['phase'] != 'complete' and pending['error']
    service = provisioning_service(store, cloud)
    child = await service.create_subgroup('parent', 'Research')
    assert child == await service.create_subgroup('parent', 'Research')
    row = store.one('SELECT * FROM agents WHERE id=?', (child['id'],))
    assert row['provider_id'] == 'provider' and row['model'] == 'parent-model'
    assert row['instructions'] == 'Parent instructions'
    assert 'runtime' not in row and 'provisioning' not in row
    assert store.open(row['credentials'])['id'] in cloud.keys
    counts = collections.Counter(command for command, _ in cloud.calls)
    assert counts['createDomain'] == counts['createAccount'] == counts['registerUserKeys'] == 1
    assert len(cloud.domains) == len(cloud.accounts) == len(cloud.keys) == 1
    assert store.one('SELECT * FROM provisioning')['credentials'] is None
    assert 'apikey' not in child and 'secret' not in str(child)
    assert not any(command in {'listApis', 'listUserKeyRules'} for command, _ in cloud.calls)


@pytest.mark.parametrize('invalid', ['domain', 'user'])
async def test_failed_replacement_authentication_retains_previous_keys_and_resumes(store, invalid):
    original = add_parent(store)
    cloud = ProvisioningCloud()
    service = rotation_service(store, cloud)
    cloud.invalid_replacement, cloud.invalid_user = invalid == 'domain', invalid == 'user'
    with pytest.raises(PermissionError, match=invalid + ' validation'):
        await service.rotate_credentials({'userid': 'human'}, 'parent')
    assert store.open(store.one('SELECT credentials FROM agents')['credentials']) == original
    assert original['id'] in cloud.keys
    assert not any(command == 'deleteUserKeys' for command, _ in cloud.calls)
    assert store.one('SELECT phase FROM credential_rotations')['phase'] == 'validating'
    cloud.invalid_replacement = cloud.invalid_user = False
    await service.rotate_credentials({'userid': 'human'}, 'parent')
    assert len(cloud.keys) == 1 and cloud.key_number == 1


async def test_rotation_uses_human_maintenance_when_the_old_signing_key_is_gone(store):
    add_parent(store)
    cloud = ProvisioningCloud()
    service = rotation_service(store, cloud)
    cloud.keys.clear()
    cloud.parent_account['accounttype'] = cloud.parent_user['accounttype'] = 0

    async def no_privileged_fallback(agent):
        raise AssertionError('Maintenance must use human authority directly, never a runtime fallback')

    service.cloud_client = no_privileged_fallback
    await service.rotate_credentials({'userid': 'human', 'type': 2}, 'parent')
    assert len(cloud.keys) == 1 and not store.one('SELECT * FROM credential_rotations')
    assert not any(command in {'listApis', 'listUserKeyRules'} for command, _ in cloud.calls)


@pytest.mark.parametrize('foreign', ['userid', 'accountid', 'domainid'])
async def test_adoption_rejects_foreign_native_key_before_issuance_or_deletion(store, foreign):
    original = add_parent(store)
    cloud = ProvisioningCloud()
    service = rotation_service(store, cloud)
    key = {**cloud.keys[original['id']], 'id': 'selected', 'apikey': 'selected-api', 'secretkey': 'selected-secret'}
    key[foreign] = 'unrelated'
    cloud.keys['selected'] = key
    with pytest.raises(PermissionError, match='ownership|exact native'):
        await service.rotate_credentials({'userid': 'human', 'type': 2}, 'parent', native_key_id='selected')
    assert store.open(store.one('SELECT credentials FROM agents')['credentials']) == original
    assert not any(command in {'registerUserKeys', 'deleteUserKeys'} for command, _ in cloud.calls)


async def test_adoption_validates_native_pair_then_consolidates_all_owned_account_keys(store):
    original = add_parent(store)
    cloud = ProvisioningCloud()
    service = rotation_service(store, cloud)
    selected = {**cloud.keys[original['id']], 'id': 'selected', 'apikey': 'selected-api', 'secretkey': 'selected-secret'}
    cloud.keys['selected'] = selected
    await service.rotate_credentials({'userid': 'human', 'type': 2}, 'parent', native_key_id='selected')
    assert store.open(store.one('SELECT credentials FROM agents')['credentials'])['id'] == 'selected'
    assert set(cloud.keys) == {'selected'}
    assert not any(command == 'registerUserKeys' for command, _ in cloud.calls)


@pytest.mark.parametrize('failure', ['registerUserKeys', 'deleteUserKeys'])
async def test_rotation_recovers_lost_replies_without_issuing_duplicate_keys(store, failure):
    original = add_parent(store)
    cloud = ProvisioningCloud(failure)
    service = rotation_service(store, cloud)
    with pytest.raises(CloudError):
        await service.rotate_credentials({'userid': 'human'}, 'parent')
    journal = store.one('SELECT * FROM credential_rotations')
    assert journal
    if failure == 'deleteUserKeys':
        assert journal['phase'] == 'revoking'
        assert store.open(store.one('SELECT credentials FROM agents')['credentials'])['id'] != original['id']
    await rotation_service(store, cloud).rotate_credentials({'userid': 'human'}, 'parent')
    assert not store.one('SELECT * FROM credential_rotations')
    assert len(cloud.keys) == 1 and cloud.key_number == 1


async def test_rotation_rejects_ambiguous_multiple_users_without_mutating_remote_keys(store):
    original = add_parent(store)
    cloud = ProvisioningCloud()
    service = rotation_service(store, cloud)
    cloud.extra_users.append({**cloud.parent_user, 'id': 'operator-user'})
    with pytest.raises(PermissionError, match='exactly its recorded user'):
        await service.rotate_credentials({'userid': 'human'}, 'parent')
    assert set(cloud.keys) == {original['id']}
    assert not any(command in {'registerUserKeys', 'deleteUserKeys'} for command, _ in cloud.calls)


async def test_rotation_archives_paired_journal_until_verified_single_pair_cleanup_finishes(store):
    original = add_parent(store)
    def pair(name):
        return {'id': name, 'apikey': name + '-api', 'secretkey': name + '-secret'}
    legacy = pair('legacy-provisioning')
    store.execute('INSERT INTO legacy_agent_credentials VALUES(?,?)', ('parent', store.seal(legacy)))
    previous = {'runtime': pair('prior-runtime'), 'provisioning': pair('prior-provisioning')}
    replacements = {'runtime': pair('interrupted-runtime'), 'provisioning': pair('interrupted-provisioning')}
    store.execute('INSERT INTO credential_rotations VALUES(?,?,?,?,?,?)',
                  ('parent', 'old-operation', store.seal(previous), store.seal(replacements), 'validating', 1))
    cloud = ProvisioningCloud('deleteUserKeys')
    service = rotation_service(store, cloud)
    for tracked in Service._pairs(previous) + Service._pairs(replacements):
        cloud.keys[tracked['id']] = {**cloud.keys[original['id']], **tracked}
    with pytest.raises(CloudError):
        await service.rotate_credentials({'userid': 'human'}, 'parent')
    assert store.one('SELECT * FROM legacy_agent_credentials')
    tracked_ids = {p['id'] for p in Service._pairs(store.open(store.one('SELECT previous FROM credential_rotations')['previous']))}
    assert {original['id'], legacy['id'], *[p['id'] for p in Service._pairs(previous)], *[p['id'] for p in Service._pairs(replacements)]} <= tracked_ids
    await service.rotate_credentials({'userid': 'human'}, 'parent')
    assert len(cloud.keys) == 1
    assert not store.one('SELECT * FROM legacy_agent_credentials') and not store.one('SELECT * FROM credential_rotations')


async def test_keys_added_after_rotation_snapshot_are_retained_for_human_review(store, monkeypatch):
    original = add_parent(store)
    cloud = ProvisioningCloud()
    service = rotation_service(store, cloud)
    validate_pair = service._validate_credentials

    async def concurrent(call, agent, credentials):
        result = await validate_pair(call, agent, credentials)
        cloud.keys['concurrent'] = {**cloud.keys[original['id']], 'id': 'concurrent', 'apikey': 'concurrent-api'}
        return result

    monkeypatch.setattr(service, '_validate_credentials', concurrent)
    with pytest.raises(PermissionError, match='New keys appeared'):
        await service.rotate_credentials({'userid': 'human'}, 'parent')
    assert original['id'] in cloud.keys and 'concurrent' in cloud.keys
    assert store.one('SELECT phase FROM credential_rotations')['phase'] == 'revoking'


async def test_revoke_uses_human_authority_and_recovers_after_last_key_reply_is_lost(store):
    add_parent(store)
    cloud = ProvisioningCloud('deleteUserKeys')
    service = rotation_service(store, cloud)
    with pytest.raises(CloudError):
        await service.revoke_agent({'userid': 'human'}, 'parent')
    assert store.one('SELECT enabled FROM agents')['enabled'] == 0 and not cloud.keys
    await service.revoke_agent({'userid': 'human'}, 'parent')
    assert not cloud.keys and not store.one('SELECT * FROM credential_rotations')


def test_single_key_migration_preserves_encrypted_legacy_pair_and_interrupted_journal(store):
    original = add_parent(store)
    archived = store.seal({'id': 'legacy', 'apikey': 'legacy-api', 'secretkey': 'legacy-secret'})
    store.execute('ALTER TABLE agents RENAME COLUMN credentials TO runtime')
    store.execute('ALTER TABLE agents ADD COLUMN provisioning BLOB')
    store.execute('UPDATE agents SET provisioning=?', (archived,))
    store.execute('DROP TABLE legacy_agent_credentials')
    store.execute('DROP TABLE conversation_compactions')
    for column in ('compaction_provider_id', 'compaction_model', 'auto_compact_percent', 'context_window'):
        store.execute('ALTER TABLE agents DROP COLUMN ' + column)
    store.execute('ALTER TABLE agents DROP COLUMN thinking')
    store.execute('ALTER TABLE agents DROP COLUMN enabled_mcp_servers')
    store.execute('ALTER TABLE agents DROP COLUMN enabled_providers')
    store.execute('ALTER TABLE agents DROP COLUMN owner_ssh_key_enabled')
    store.execute('ALTER TABLE agents DROP COLUMN escalation_requests_enabled')
    store.execute('DROP TABLE escalation_requests')
    store.execute('ALTER TABLE agents DROP COLUMN enabled_secrets')
    store.execute('ALTER TABLE agents DROP COLUMN shell_image')
    store.execute('DROP TABLE secrets')
    store.execute('DROP TABLE queued_messages')
    store.execute('DROP TABLE conversation_seen')
    store.execute('DROP INDEX conversations_mcp_key_agent')
    store.execute('ALTER TABLE conversations DROP COLUMN pinned')
    store.execute('ALTER TABLE conversations DROP COLUMN mcp_key_id')
    store.execute('DROP TABLE mcp_export_keys')
    store.execute('ALTER TABLE providers DROP COLUMN extra_headers')
    store.execute('ALTER TABLE providers DROP COLUMN timeout_seconds')
    store.execute('ALTER TABLE skills DROP COLUMN builtin')
    store.execute('DROP TABLE conversation_context_cache')
    store.execute('ALTER TABLE agents DROP COLUMN max_output_tokens')
    store.execute('PRAGMA user_version=11')
    journal = store.seal({'runtime': original, 'provisioning': {'id': 'pending', 'apikey': 'pending-api', 'secretkey': 'pending-secret'}})
    store.execute('INSERT INTO credential_rotations VALUES(?,?,?,?,?,?)', ('parent', 'pending', journal, journal, 'validating', 1))
    reopened = Store(str(store.path), str(store.path.parent / 'master'))
    agent = reopened.one('SELECT * FROM agents')
    assert reopened.open(agent['credentials']) == original
    assert 'runtime' not in agent and 'provisioning' not in agent
    assert reopened.one('SELECT credentials FROM legacy_agent_credentials')['credentials'] == archived
    assert reopened.one('SELECT previous FROM credential_rotations')['previous'] == journal
    restarted = Service(reopened, SimpleNamespace())
    assert restarted.redact('legacy-secret pending-secret') == '[redacted] [redacted]'


@pytest.mark.parametrize('command', sorted(GPU_COMMANDS))
async def test_managed_gpu_lifecycle_uses_authenticated_controller_and_native_calls_stay_native(store, monkeypatch, command):
    add_parent(store)
    service = Service(store, SimpleNamespace(max_output=65536))
    requests, native, local = [], [], []

    class AgentCloud:
        gpu = True
        reads = 0

        async def raw(self, command, params):
            self.reads += 1
            if command == 'listVirtualMachines':
                return {'virtualmachine': [{'id': 'vm', 'serviceofferingid': 'gpu'}]}
            assert command == 'listServiceOfferings'
            return {'serviceoffering': [{'id': params['id'], 'gpucount': int(self.gpu and params['id'] == 'gpu')}]}

        async def execute(self, command, params):
            native.append((command, params))
            return {'path': 'native'}

    cloud = AgentCloud()

    async def client(agent):
        assert agent['id'] == 'parent'
        return cloud

    async def deploy(agent, client, params):
        local.append(params)
        return {'path': 'local'}

    async def helper(settings, action, **request):
        assert action == 'execute'
        requests.append(request)
        return {'path': 'controller'}

    service.cloud_client, service._deploy_managed = client, deploy
    monkeypatch.setattr(service_module, 'helper_call', helper)
    params = {'serviceofferingid': 'gpu'} if command == 'deployVirtualMachine' else {'id': 'vm'}
    context = {'session': 'backend-session', 'run_id': 'durable-run', 'call_id': 'tool-call'}
    for invalid in (None, {key: value for key, value in context.items() if key != 'call_id'}):
        token = GPU_CONTEXT.set(invalid)
        try:
            with pytest.raises(PermissionError, match='authenticated durable'):
                await service.execute('parent', command, params, managed=True)
        finally:
            GPU_CONTEXT.reset(token)
    assert not requests and not native and not local
    token = GPU_CONTEXT.set(context)
    try:
        assert await service.execute('parent', command, params, managed=True) == {'path': 'controller'}
        assert requests[-1] == {'agent_id': 'parent', 'command': command, 'params': params,
                                'session': 'backend-session',
                                'context': {'run_id': 'durable-run', 'call_id': 'tool-call'}}
        if command in {'scaleVirtualMachine', 'changeServiceForVirtualMachine'}:
            await service.execute('parent', command, {**params, 'serviceofferingid': 'cpu'}, managed=True)
            assert requests[-1]['params']['serviceofferingid'] == 'cpu'
    finally:
        GPU_CONTEXT.reset(token)
    reads, routed = cloud.reads, len(requests)
    assert await service.execute('parent', command, params) == {'path': 'native'}
    assert cloud.reads == reads and len(requests) == routed
    cloud.gpu = False
    if command == 'deployVirtualMachine':
        assert await service.execute('parent', command, params, managed=True) == {'path': 'local'}
        service.gpu_local, cloud.gpu = True, True
        assert await service.execute('parent', command, params, managed=True) == {'path': 'local'}
    else:
        with pytest.raises(ValueError, match='GPU lifecycle'):
            await service.execute('parent', command, params, managed=True)
    assert len(requests) == routed


@pytest.mark.parametrize('command', ['deployVirtualMachine', 'startVirtualMachine', 'stopVirtualMachine',
                                     'changeServiceForVirtualMachine', 'destroyVirtualMachine'])
@pytest.mark.parametrize('socket', ['', '/gpu'])
async def test_whole_gpus_take_the_normal_path_after_the_policy_check(store, monkeypatch, command, socket):
    add_parent(store)
    service = Service(store, SimpleNamespace(max_output=65536, gpu_helper_socket=socket))
    done, asked, checked, refusal = [], [], [], []
    whole = {'gpucount': 1, 'gpucardid': 'card', 'vgpuprofileid': 'profile', 'vgpuprofilename': 'passthrough'}
    offers = {'whole': whole, 'cpu': {'gpucount': 0}, 'slice': {**whole, 'vgpuprofilename': 'GRID P40-8Q'}}

    class AgentCloud:
        async def raw(self, name, params):
            if name == 'listVirtualMachines':
                return {'virtualmachine': [{'id': 'vm', 'serviceofferingid': 'whole'}]}
            return {'serviceoffering': [{'id': params['id'], **offers[params['id']]}]}

        async def execute(self, name, params):
            done.append((name, params))
            return {'path': 'native'}

    async def client(agent):
        return AgentCloud()

    async def deploy(agent, client, params):
        done.append(('deployVirtualMachine', params))
        return {'path': 'local'}

    async def limits(service, agent, params, *, command):
        checked.append(command)

    async def helper(settings, action, **request):
        asked.append((action, request))
        if refusal:
            raise PermissionError(refusal[0])

    service.cloud_client, service._deploy_managed = client, deploy
    monkeypatch.setattr(service_module, 'check_vm_policy', limits)
    monkeypatch.setattr(service_module, 'helper_call', helper)
    params = {'serviceofferingid': 'whole'} if command == 'deployVirtualMachine' else {'id': 'vm'}
    if command == 'changeServiceForVirtualMachine':
        params['serviceofferingid'] = 'whole'
    takes = command not in {'stopVirtualMachine', 'destroyVirtualMachine'}
    if socket and takes:
        with pytest.raises(PermissionError, match='authenticated durable'):
            await service.execute('parent', command, params, managed=True)
    checked.clear()
    token = GPU_CONTEXT.set({'session': None, 'run_id': 'run', 'call_id': 'call'})
    try:
        await service.execute('parent', command, params, managed=True)
        assert done == [(command, params)]
        assert checked == ([command] if takes and command != 'deployVirtualMachine' else [])
        assert asked == ([('authorize', {'agent_id': 'parent', 'command': command, 'params': params, 'session': None,
                                         'context': {'run_id': 'run', 'call_id': 'call'}})] if socket and takes else [])
        for reason, text in (('denied by an ancestor domain policy', 'denied by an ancestor'),
                             ('The offering does not reference an actual mediated profile on this physical GPU', 'older than the app')):
            refusal[:] = [reason]
            if socket and takes:
                with pytest.raises(PermissionError, match=text):
                    await service.execute('parent', command, params, managed=True)
                assert len(done) == 1
        refusal.clear()
        if command == 'changeServiceForVirtualMachine':
            asked.clear()
            await service.execute('parent', command, {**params, 'serviceofferingid': 'cpu'}, managed=True)  # gives the GPU back
            assert asked == [] and len(done) == 2
            await service.execute('parent', command, {**params, 'serviceofferingid': 'slice'}, managed=True)
            assert [action for action, _ in asked] == ['execute'] and len(done) == 2  # vGPU work stays with the controller
    finally:
        GPU_CONTEXT.reset(token)


@pytest.mark.parametrize('failure', ['transport', 'async-job', 'http-rejection'])
@pytest.mark.parametrize('guest_admin', [None, 0, 1])
@pytest.mark.parametrize('groups', [{}, {'securitygroupids': 'explicit-group'},
                                   {'securitygroupnames': 'explicit-name'}])
async def test_managed_deploy_classifies_failure_and_reuses_the_prepared_ssh_identity(store, failure, guest_admin, groups):
    add_parent(store)
    template = '00000000-0000-0000-0000-000000000001'
    params = {'templateid': template, 'zoneid': '00000000-0000-0000-0000-000000000002',
              'serviceofferingid': '00000000-0000-0000-0000-000000000003'}
    params.update(groups)
    if guest_admin is not None:
        store.execute('INSERT INTO managed_templates VALUES(?,?,?)', (template, 'Managed Linux', guest_admin))

    class DeploymentCloud(Cloud):
        deployments = 0
        vm = None

        def __init__(self):
            super().__init__(SimpleNamespace(), {'apikey': 'parent-api', 'secretkey': 'parent-secret'})

        async def catalogue(self, *, refresh=False):
            return {'deployVirtualMachine': {'name': 'deployVirtualMachine', 'params': [
                *({'name': name, 'type': 'uuid', 'required': True}
                  for name in ('templateid', 'zoneid', 'serviceofferingid')),
                {'name': 'name', 'type': 'string'}, {'name': 'userdata', 'type': 'string'},
                {'name': 'securitygroupids', 'type': 'string'}, {'name': 'securitygroupnames', 'type': 'string'},
            ]}}

        async def raw(self, command, request):
            if command == 'listServiceOfferings':
                return {'serviceoffering': [{'id': request['id'], 'gpucount': 0}]}
            if command == 'deployVirtualMachine':
                assert {k: v for k, v in request.items() if k.startswith('securitygroup')} == groups
                self.deployments += 1
                self.userdata = request['userdata']
                config = json.loads(base64.b64decode(request['userdata']).decode().split('\n', 1)[1])
                assert config['users'][0]['sudo'] == ['ALL=(ALL) NOPASSWD:ALL']
                pending = store.one('SELECT * FROM vm_deployments WHERE name=?', (request['name'],))
                assert pending['phase'] == 'dispatched' and pending['name'] == request['name']
                assert store.one('SELECT host_key FROM vm_access WHERE vm_id=?',
                                 ('pending-' + pending['id'],))['host_key']
                if failure == 'http-rejection':
                    raise CloudError('Definitive API validation rejection', rejected=True)
                self.vm = {'id': 'actual-vm-id', 'name': request['name'], 'state': 'Stopped',
                           'account': 'parent-service', 'domainid': 'parent-domain'}
                if failure == 'transport':
                    raise CloudError('Connection dropped after deployment was accepted')
                return {'jobid': 'failed-job'}
            if command == 'queryAsyncJobResult':
                return {'jobstatus': 2, 'jobresult': {'errorcode': 533,
                        'errortext': 'No destination found parent-secret ' + self.userdata}}
            if command == 'listAccounts':
                assert request['id'] == 'parent-account'
                return {'account': [{'id': 'parent-account', 'name': 'parent-service', 'domainid': 'parent-domain'}]}
            assert command == 'listVirtualMachines'
            return {'virtualmachine': [self.vm] if self.vm else []}

    cloud = DeploymentCloud()
    service = Service(store, SimpleNamespace(max_output=65536))

    async def client(agent, purpose='runtime'):
        return cloud

    service.cloud_client = client
    with pytest.raises(CloudError) as error:
        await service.execute('parent', 'deployVirtualMachine', params, managed=True)
    if failure == 'async-job':
        assert error.value.public_detail == 'No destination found [redacted] [redacted]'
        assert not error.value.rejected
    operation = store.one('SELECT * FROM vm_deployments')
    if failure == 'http-rejection':
        assert operation['phase'] == 'rejected'
        with pytest.raises(CloudError, match='validation rejection'):
            await service.execute('parent', 'deployVirtualMachine', params, managed=True)
        assert cloud.deployments == 2
        await service.recover_deployments()
        assert all(op['phase'] == 'rejected' for op in store.all('SELECT phase FROM vm_deployments'))
        return
    assert operation['phase'] == ('failed' if failure == 'async-job' else 'dispatched')
    prepared = store.one('SELECT private_key,host_key,owner_agent FROM vm_access')
    cloud.vm['state'] = 'Starting'  # live but not yet bindable: inline reconciliation must leave the row alone
    with pytest.raises(CloudError, match='recovery'):
        await service.execute('parent', 'deployVirtualMachine', params, managed=True)
    assert cloud.deployments == 1
    cloud.vm['state'] = 'Stopped'
    recovered = await service.recover_operation('parent', operation['id'])
    assert recovered['phase'] == 'complete' and 'BEGIN OPENSSH PRIVATE KEY' not in str(recovered)
    with pytest.raises(PermissionError):
        await service.recover_operation('different-agent', operation['id'])
    await service.recover_deployments()
    assert cloud.deployments == 1
    assert store.one('SELECT * FROM vm_deployments')['phase'] == 'complete'
    assert store.one('SELECT vm_id FROM vm_access')['vm_id'] == 'actual-vm-id'
    assert store.one('SELECT private_key,host_key,owner_agent FROM vm_access') == prepared
    assert b'BEGIN OPENSSH PRIVATE KEY' not in store.path.read_bytes()


@pytest.fixture
def failed_deployment(store):
    add_parent(store)
    operation_id, name = 'failed-operation', 'ds-vm-owned-stable-name'
    store.execute('INSERT INTO vm_deployments VALUES(?,?,?,?,NULL,?,?)',
                  (operation_id, 'parent', name, store.seal({'name': name}), 'failed', time.time()))
    store.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key,host_key) VALUES(?,?,?,?,?)',
                  ('pending-' + operation_id, 'parent', 'dirigent', store.seal('synthetic-private-key'), 'synthetic-host-key'))

    class RecoveryCloud:
        def __init__(self):
            self.vms = []
            self.calls = []

        async def raw(self, command, params):
            self.calls.append((command, params.copy()))
            if command == 'listAccounts':
                assert params == {'id': 'parent-account', 'listall': True}
                return {'account': [{'id': 'parent-account', 'name': 'parent-service', 'domainid': 'parent-domain'}]}
            assert command == 'listVirtualMachines', 'Recovery must never create infrastructure or credentials'
            assert params['name'] == name
            return {'virtualmachine': self.vms}

    service, cloud = Service(store, SimpleNamespace()), RecoveryCloud()

    async def client(agent, purpose='runtime'):
        assert agent['id'] == 'parent' and purpose == 'runtime'
        return cloud

    service.cloud_client = client
    return service, cloud, operation_id, name


@pytest.mark.parametrize('phase', ['prepared', 'dispatched', 'failed'])
async def test_missing_or_ambiguous_vm_never_clears_failed_deployment_or_dispatches_again(failed_deployment, phase):
    service, cloud, operation_id, name = failed_deployment
    service.store.execute('UPDATE vm_deployments SET phase=?', (phase,))
    agent = await service.agent('parent')
    for vms in ([], [{'id': 'one', 'name': name, 'account': 'parent-service', 'domainid': 'parent-domain', 'state': 'Running'},
                    {'id': 'two', 'name': name, 'account': 'parent-service', 'domainid': 'parent-domain', 'state': 'Running'}]):
        cloud.vms = vms
        await service.recover_deployments()
        assert service.store.one('SELECT phase,vm_id FROM vm_deployments') == {'phase': phase, 'vm_id': None}
        with pytest.raises(CloudError, match='needs recovery'):
            await service._deploy_managed(agent, cloud, {})
    assert all(command in {'listAccounts', 'listVirtualMachines'} for command, _ in cloud.calls)


@pytest.mark.parametrize('state', ['Error', 'Destroyed', 'Expunging', 'Starting', 'Stopping', 'Migrating', 'Unknown', None])
async def test_failed_vm_in_unusable_or_transient_state_is_never_adopted_or_redeployed(failed_deployment, state):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [{'id': 'unusable-vm', 'name': name, 'account': 'parent-service',
                  'domainid': 'parent-domain', 'state': state}]
    prepared = service.store.one('SELECT * FROM vm_access')
    await service.recover_deployments()
    assert service.store.one('SELECT phase,vm_id FROM vm_deployments') == {'phase': 'failed', 'vm_id': None}
    assert service.store.one('SELECT * FROM vm_access') == prepared
    assert service.store.one('SELECT operation,target FROM audit') == {
        'operation': 'deployment-recovery-needs-review', 'target': operation_id}
    with pytest.raises(CloudError, match='needs recovery'):
        await service._deploy_managed(await service.agent('parent'), cloud, {})
    assert all(command in {'listAccounts', 'listVirtualMachines'} for command, _ in cloud.calls)


@pytest.mark.parametrize('foreign', [
    {'account': 'child-service', 'domainid': 'child-domain'},
    {'account': 'parent-service', 'domainid': 'other-domain'},
    {'account': 'other-service', 'domainid': 'parent-domain'},
])
async def test_recovery_never_adopts_a_parent_visible_child_or_other_account_vm(failed_deployment, foreign):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [{'id': 'foreign-vm', 'name': name, 'state': 'Stopped', **foreign}]
    await service.recover_deployments()
    assert service.store.one('SELECT phase,vm_id FROM vm_deployments') == {'phase': 'failed', 'vm_id': None}
    assert service.store.one('SELECT vm_id FROM vm_access')['vm_id'] == 'pending-' + operation_id
    cloud.vms.append({'id': 'owned-vm', 'name': name, 'account': 'parent-service', 'domainid': 'parent-domain',
                      'state': 'Running'})
    await service.recover_deployments()
    assert service.store.one('SELECT phase,vm_id FROM vm_deployments') == {'phase': 'complete', 'vm_id': 'owned-vm'}
    service._bind_vm(operation_id, 'owned-vm')
    with pytest.raises(CloudError, match='another VM'):
        service._bind_vm(operation_id, 'different-vm')


@pytest.mark.parametrize('problem', ['missing', 'other-owner', 'already-managed'])
async def test_recovery_requires_the_original_ssh_record_and_matching_owner(failed_deployment, problem):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [{'id': 'owned-vm', 'name': name, 'account': 'parent-service', 'domainid': 'parent-domain',
                  'state': 'Stopped'}]
    if problem == 'missing':
        service.store.execute('DELETE FROM vm_access')
    elif problem == 'other-owner':
        service.store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) '
                              "SELECT 'other','Other','other-domain','other-account','other-user',credentials "
                              "FROM agents WHERE id='parent'")
        service.store.execute("UPDATE vm_access SET owner_agent='other'")
    else:
        service.store.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key,host_key) '
                              "SELECT 'owned-vm',owner_agent,username,private_key,host_key FROM vm_access")
    before = service.store.all('SELECT * FROM vm_access ORDER BY vm_id')
    with pytest.raises(CloudError, match='SSH identity'):
        await service.recover_deployments()
    assert service.store.all('SELECT * FROM vm_access ORDER BY vm_id') == before
    assert service.store.one('SELECT phase,vm_id FROM vm_deployments') == {'phase': 'failed', 'vm_id': None}


def _vm(name, state, vm_id='gone-vm'):
    return {'id': vm_id, 'name': name, 'account': 'parent-service', 'domainid': 'parent-domain', 'state': state}


@pytest.mark.parametrize('phase', ['prepared', 'dispatched', 'failed'])
@pytest.mark.parametrize('state', [None, 'Destroyed', 'Expunging', 'Expunged', 'Error'])
async def test_agent_can_abandon_a_deployment_with_no_usable_vm_to_unblock_new_ones(failed_deployment, phase, state):
    service, cloud, operation_id, name = failed_deployment
    service.store.execute('UPDATE vm_deployments SET phase=?', (phase,))
    cloud.vms = [_vm(name, state)] if state else []
    agent = await service.agent('parent')
    with pytest.raises(CloudError, match='needs recovery'):
        await service._deploy_managed(agent, cloud, {})
    result = await service.recover_operation('parent', operation_id, abandon=True)
    assert result['phase'] == 'rejected' and result['vm_id'] is None
    assert service.store.one('SELECT phase,vm_id FROM vm_deployments') == {'phase': 'rejected', 'vm_id': None}
    assert service.store.all('SELECT * FROM vm_access') == []
    assert service.store.one('SELECT actor,operation,target FROM audit WHERE operation=?', ('deployment-abandoned-by-agent',)) == {
        'actor': 'parent', 'operation': 'deployment-abandoned-by-agent', 'target': operation_id}
    assert all(command in {'listAccounts', 'listVirtualMachines', 'queryAsyncJobResult'} for command, _ in cloud.calls)

    class NoCatalogue:
        async def catalogue(self):
            return {}

    with pytest.raises(PermissionError, match='unavailable'):
        await service._deploy_managed(agent, NoCatalogue(), {})


async def test_agent_sees_the_real_message_when_a_pending_deployment_blocks_a_new_one(failed_deployment):
    from dirigentenstab.diagnostics import diagnose

    service, cloud, operation_id, name = failed_deployment
    with pytest.raises(CloudError) as error:
        await service._deploy_managed(await service.agent('parent'), cloud, {})
    assert f'Deployment {operation_id} needs recovery before another managed VM is created' in str(diagnose(error.value))


@pytest.mark.parametrize('state', ['Running', 'Stopped', 'Starting', 'Stopping', 'Migrating', 'Unknown', None])
async def test_abandon_is_refused_while_a_matching_owned_vm_may_be_live(failed_deployment, state):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [_vm(name, state, 'one'), _vm(name, state, 'two')] if state in {'Running', 'Stopped'} else [_vm(name, state)]
    before = service.store.all('SELECT * FROM vm_access')
    with pytest.raises(CloudError, match='inspect and clean it up natively'):
        await service.recover_operation('parent', operation_id, abandon=True)
    assert service.store.one('SELECT phase,vm_id FROM vm_deployments') == {'phase': 'failed', 'vm_id': None}
    assert service.store.all('SELECT * FROM vm_access') == before
    assert not service.store.all('SELECT * FROM audit WHERE operation=?', ('deployment-abandoned-by-agent',))


async def test_abandon_binds_a_usable_vm_instead_of_abandoning(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [_vm(name, 'Running', 'owned-vm')]
    result = await service.recover_operation('parent', operation_id, abandon=True)
    assert (result['phase'], result['vm_id']) == ('complete', 'owned-vm')
    assert service.store.one('SELECT vm_id FROM vm_access')['vm_id'] == 'owned-vm'
    assert not service.store.all('SELECT * FROM audit WHERE operation=?', ('deployment-abandoned-by-agent',))


def _with_job(service, cloud, operation_id, name, jobstatus):
    service.store.execute('UPDATE vm_deployments SET params=?', (service.store.seal(
        {'request': {'name': name}, 'result': {'jobid': 'job-1'}}),))
    original = cloud.raw

    async def raw(command, params):
        if command == 'queryAsyncJobResult':
            cloud.calls.append((command, params.copy()))
            if isinstance(jobstatus, Exception):
                raise jobstatus
            return {'jobstatus': jobstatus}
        return await original(command, params)

    cloud.raw = raw


async def test_abandon_is_refused_while_the_deployment_job_is_still_running(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    _with_job(service, cloud, operation_id, name, 0)
    before = service.store.all('SELECT * FROM vm_access')
    with pytest.raises(CloudError, match='still running'):
        await service.recover_operation('parent', operation_id, abandon=True)
    assert service.store.one('SELECT phase FROM vm_deployments')['phase'] == 'failed'
    assert service.store.all('SELECT * FROM vm_access') == before


@pytest.mark.parametrize('jobstatus', [1, 2])
async def test_abandon_proceeds_once_the_deployment_job_has_finished_without_a_vm(failed_deployment, jobstatus):
    service, cloud, operation_id, name = failed_deployment
    _with_job(service, cloud, operation_id, name, jobstatus)
    assert (await service.recover_operation('parent', operation_id, abandon=True))['phase'] == 'rejected'
    assert ('queryAsyncJobResult', {'jobid': 'job-1'}) in cloud.calls
    assert service.store.all('SELECT * FROM vm_access') == []


PURGED = CloudError('CloudStack error 431: Invalid parameter jobid value=job-1 due to incorrect long value format, '
                    'or entity does not exist or due to incorrect parameter annotation', rejected=True)


async def test_abandon_treats_a_purged_deployment_job_as_not_running_and_ignores_a_vm_in_error(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [_vm(name, 'Error')]
    _with_job(service, cloud, operation_id, name, PURGED)
    result = await service.recover_operation('parent', operation_id, abandon=True)
    assert result['phase'] == 'rejected'
    assert service.store.all('SELECT * FROM vm_access') == []


async def test_abandon_still_fails_on_other_job_lookup_errors(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    _with_job(service, cloud, operation_id, name, CloudError('CloudStack error 530: internal error', rejected=False))
    with pytest.raises(CloudError, match='internal error'):
        await service.recover_operation('parent', operation_id, abandon=True)
    assert service.store.one('SELECT phase FROM vm_deployments')['phase'] == 'failed'


async def test_abandon_does_not_overwrite_a_deployment_resolved_concurrently(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    original, seen = service._owned_matches, []

    async def matches(op):
        result = await original(op)
        seen.append(op)
        if len(seen) == 2:  # the abandon re-check, after recovery found nothing
            service.store.execute(
                "UPDATE vm_deployments SET phase='complete',vm_id='late-vm'")
        return result

    service._owned_matches = matches
    before = service.store.all('SELECT * FROM vm_access')
    with pytest.raises(CloudError, match='changed during abandon'):
        await service.recover_operation('parent', operation_id, abandon=True)
    assert service.store.one('SELECT phase,vm_id FROM vm_deployments') == {'phase': 'complete', 'vm_id': 'late-vm'}
    assert service.store.all('SELECT * FROM vm_access') == before
    assert not service.store.all('SELECT * FROM audit WHERE operation=?', ('deployment-abandoned-by-agent',))


@pytest.mark.parametrize('phase', ['complete', 'rejected'])
async def test_abandon_of_a_resolved_deployment_is_an_error(failed_deployment, phase):
    service, cloud, operation_id, _ = failed_deployment
    service.store.execute('UPDATE vm_deployments SET phase=?', (phase,))
    with pytest.raises(ValueError, match='unresolved'):
        await service.recover_operation('parent', operation_id, abandon=True)
    assert service.store.one('SELECT phase FROM vm_deployments')['phase'] == phase
    assert not cloud.calls


async def test_confirmed_rejection_cli_resolves_a_legacy_failed_op_without_a_vm(failed_deployment):
    from scripts.admin import perform

    service, cloud, operation_id, _ = failed_deployment
    original = cloud.raw

    async def raw(command, params):
        if command == 'listAsyncJobs':
            return {'asyncjobs': []}
        return await original(command, params)

    cloud.raw = raw
    options = SimpleNamespace(command='resolve-rejection', identifier=operation_id, confirmed_rejection=False)
    with pytest.raises(SystemExit, match='confirmed-rejection'):
        await perform(options, service)
    assert service.store.one('SELECT phase FROM vm_deployments')['phase'] == 'failed'
    options.confirmed_rejection = True
    await perform(options, service)
    assert service.store.one('SELECT phase FROM vm_deployments')['phase'] == 'rejected'


async def test_concurrent_catalogue_requests_share_one_fetch():
    cloud = Cloud(SimpleNamespace(), {'apikey': 'fixture'})
    calls = []
    async def raw(command):
        calls.append(command)
        await asyncio.sleep(0.01)
        return {'api': [{'name': 'listDomains'}]}
    cloud.raw = raw
    results = await asyncio.gather(*(cloud.catalogue() for _ in range(8)))
    assert calls == ['listApis'] and all('listDomains' in result for result in results)


async def test_dashboard_is_optional_platform_admin_only_and_never_carries_credentials(store):
    service = Service(store, SimpleNamespace(cloudstack_ui_url='https://cloud.tailnet.invalid/client'))
    root, domain = {'userid': 'root-human', 'type': 1}, {'userid': 'domain-human', 'type': 2}
    assert service.dashboard_url(root) == service.settings.cloudstack_ui_url + '/'
    assert service.dashboard_url(domain) == ''
    with pytest.raises(PermissionError):
        service.save_dashboard_url(domain, 'https://elsewhere.invalid')
    for value in ('http://cloud.invalid/client', 'javascript:alert(1)', 'https://user:secret@cloud.invalid',
                  'https://cloud.invalid/client?sessionkey=private', 'https://cloud.invalid/#secret'):
        with pytest.raises(ValueError):
            service.save_dashboard_url(root, value)
    service.save_dashboard_url(root, 'https://new.tailnet.invalid/client/')
    assert service.dashboard_url(root) == 'https://new.tailnet.invalid/client/'
    service.save_dashboard_url(root, '')
    assert service.dashboard_url(root) == ''


@pytest.mark.parametrize('interrupted', [False, True, 'async-job'])
@pytest.mark.parametrize('guest_admin', [None, 0, 1])
async def test_private_template_ownership_recovery_and_managed_clone_approval(store, interrupted, guest_admin):
    add_parent(store)
    if guest_admin is not None:
        store.execute('INSERT INTO managed_templates VALUES(?,?,?)', ('base', 'Managed base', guest_admin))
    store.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key) VALUES(?,?,?,?)',
                  ('vm', 'parent', 'dirigent', store.seal('synthetic-key')))
    class TemplateCloud(Cloud):
        calls = 0
        template = None
        state = 'Running'
        def __init__(self):
            super().__init__(SimpleNamespace(), {'apikey': 'parent-api', 'secretkey': 'parent-secret'})
        async def catalogue(self, *, refresh=False):
            return {'createTemplate': {'params': [{'name': n, 'type': 'string', 'required': True}
                    for n in ('name', 'volumeid', 'ostypeid')] + [
                        {'name': 'ispublic', 'type': 'boolean'}, {'name': 'account', 'type': 'string'}]}}
        async def raw(self, command, params):
            if command == 'listVolumes':
                return {'volume': [{'id': 'root', 'type': 'ROOT', 'virtualmachineid': 'vm'}]}
            if command == 'listVirtualMachines':
                return {'virtualmachine': [{'id': 'vm', 'state': self.state, 'templateid': 'base'}]}
            if command == 'listTemplates':
                return {'template': [self.template] if self.template else []}
            if command == 'listAccounts':
                return {'account': [{'id': 'parent-account', 'domainid': 'parent-domain', 'name': 'owner'}]}
            if command == 'queryAsyncJobResult':
                return {'jobstatus': 2, 'jobresult': {'errortext': 'Template job failed parent-secret'}}
            assert command == 'createTemplate' and params['ispublic'] is False and params['isfeatured'] is False
            self.calls += 1
            self.template = {'id': 'private-image', 'name': params['name'], 'accountid': 'parent-account',
                             'domainid': 'parent-domain', 'account': 'owner', 'ispublic': False, 'isready': True}
            if interrupted == 'async-job':
                return {'jobid': 'template-job'}
            if interrupted:
                raise CloudError('Response lost after creation', public_detail='Template creation response unavailable')
            return {'template': self.template}
    cloud = TemplateCloud()
    service = Service(store, SimpleNamespace(max_output=65536))
    async def client(*args):
        return cloud
    service.cloud_client = client
    for params in ({'name': 'private', 'volumeid': 'root', 'ostypeid': 'linux', 'ispublic': True},
                   {'name': 'private', 'volumeid': 'root', 'ostypeid': 'linux', 'account': 'unrelated'}):
        with pytest.raises(PermissionError):
            await service.execute('parent', 'createTemplate', params, managed=True)
    args = {'name': 'private', 'volumeid': 'root', 'ostypeid': 'linux'}
    with pytest.raises(PermissionError, match='Stop the managed VM'):
        await service.execute('parent', 'createTemplate', args, managed=True)
    assert cloud.calls == 0 and not store.one('SELECT id FROM template_creations')
    cloud.state = 'Stopped'
    if interrupted:
        with pytest.raises(CloudError) as error:
            await service.execute('parent', 'createTemplate', args, managed=True)
        assert error.value.public_detail == ('Template job failed [redacted]' if interrupted == 'async-job'
                                            else 'Template creation response unavailable')
        assert not error.value.rejected
        assert error.value.operation_id == store.one('SELECT id FROM template_creations')['id']
        with pytest.raises(CloudError, match='recovery'):
            await service.execute('parent', 'createTemplate', args, managed=True)
        await service.recover_templates()
    result = await service.execute('parent', 'createTemplate', args, managed=True)
    assert result['template']['id'] == 'private-image' and cloud.calls == 1
    assert store.one('SELECT guest_admin FROM managed_templates WHERE id=?', ('private-image',))['guest_admin'] == bool(guest_admin)
    store.execute('DELETE FROM vm_access')
    with pytest.raises(PermissionError, match='managed root volume'):
        await service.execute('parent', 'createTemplate', {**args, 'name': 'unauthorized-copy'}, managed=True)


async def test_managed_agent_feature_gate_does_not_override_native_infrastructure_grants(store):
    add_parent(store)
    service = Service(store, SimpleNamespace(max_output=65536))
    class NativeGrant:
        async def catalogue(self, *, refresh=False):
            return {'createDomain': {'name': 'createDomain', 'params': [{'name': 'name', 'type': 'string'}]}}
        async def execute(self, command, params):
            assert (command, params) == ('createDomain', {'name': 'Native domain'})
            return {'domain': {'id': 'native-domain', 'name': params['name']}}
    async def client(agent, purpose='runtime'):
        return NativeGrant()
    service.cloud_client = client
    assert (await service.search_api('parent', 'createDomain'))[0]['name'] == 'createDomain'
    assert (await service.describe_api('parent', 'createDomain'))['name'] == 'createDomain'
    result = await service.execute('parent', 'createDomain', {'name': 'Native domain'})
    assert result['domain']['id'] == 'native-domain'
    # The stored legacy flag no longer gates subgroup creation; the native account decides.
    native = ProvisioningCloud()
    managed = provisioning_service(store, native)
    result = await managed.create_subgroup('parent', 'Managed agent')
    assert result['id'] and native.domains


@pytest.mark.parametrize('rule_count', [1, 449])
async def test_adoption_keeps_native_permissions_without_interpreting_effective_rules(store, rule_count):
    original = add_parent(store)
    cloud = ProvisioningCloud()
    service = rotation_service(store, cloud)
    cloud.keys['selected'] = {**cloud.keys[original['id']], 'id': 'selected',
                              'apikey': 'selected-api', 'secretkey': 'selected-secret'}
    rules = [{'rule': 'nativeOperation' + str(index), 'permission': 'allow'} for index in range(rule_count)]
    cloud.key_rules['selected'] = rules
    await service.rotate_credentials({'userid': 'human'}, 'parent', native_key_id='selected')
    assert store.open(store.one('SELECT credentials FROM agents')['credentials'])['id'] == 'selected'
    assert set(cloud.keys) == {'selected'} and cloud.key_rules['selected'] == rules
    assert not any(command in {'registerUserKeys', 'listUserKeyRules'} for command, _ in cloud.calls)


async def test_legacy_issuing_journal_reconciles_paired_orphans_before_single_key_cleanup(store):
    original = add_parent(store)
    previous = {'runtime': original, 'provisioning': {
        'id': 'old-provision', 'apikey': 'old-provision-api', 'secretkey': 'old-provision-secret'}}
    store.execute('INSERT INTO credential_rotations VALUES(?,?,?,NULL,?,?)',
                  ('parent', 'old-operation', store.seal(previous), 'issuing', 1))
    cloud = ProvisioningCloud()
    service = rotation_service(store, cloud)
    cloud.keys['lost-orphan'] = {**cloud.keys[original['id']], 'id': 'lost-orphan',
                                'name': 'ds-old-operation-runtime', 'apikey': 'orphan-api', 'secretkey': 'orphan-secret'}
    await service.rotate_credentials({'userid': 'human'}, 'parent')
    assert len(cloud.keys) == 1 and cloud.key_number == 1
    assert not store.one('SELECT * FROM credential_rotations')


async def test_admin_migrates_only_legacy_agents_in_the_humans_visible_domains(store, monkeypatch, capsys):
    from scripts import admin

    add_parent(store)
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) '
                  "SELECT 'other','Other','other-domain','other-account','other-user',credentials FROM agents")
    for identifier in ('parent', 'other'):
        store.execute('INSERT INTO legacy_agent_credentials VALUES(?,?)', (identifier, store.seal({})))
    app = Service(store, SimpleNamespace())
    migrated, revoked = [], []

    class Auth:
        def __init__(self, service):
            assert service is app

        async def login(self, *args):
            return 'token', 'csrf'

        async def identity(self, token, renew=True):
            return {'userid': 'human', 'type': 2}

        async def revoke(self, token):
            revoked.append(token)

    async def human_call(identity, command, params):
        assert command == 'listDomains'
        return {'domain': [{'id': 'parent-domain'}]}

    async def rotate(identity, agent_id):
        migrated.append(agent_id)

    app.human_call, app.rotate_credentials = human_call, rotate
    monkeypatch.setattr(admin, 'Auth', Auth)
    await admin.perform(SimpleNamespace(command='migrate-keys'), app,
                        {'username': 'Human', 'password': 'private-login'})
    assert migrated == ['parent'] and revoked == ['token']
    await admin.perform(SimpleNamespace(command='status'), app)
    output = capsys.readouterr().out
    status = json.loads(output[output.index('{'):])
    assert status['legacy_credential_count'] == 2
    assert 'private-login' not in output and 'parent-secret' not in output


async def test_subgroup_copies_model_compaction_provider_and_mcp_selections(store):
    add_parent(store)
    store.execute('UPDATE agents SET thinking=?,compaction_provider_id=?,compaction_model=?,'
                  'auto_compact_percent=?,context_window=?,enabled_providers=?,enabled_mcp_servers=? WHERE id=?',
                  ('high', 'provider', 'summary', 75, 100000, '["provider"]', '["tools"]', 'parent'))
    store.execute('INSERT INTO mcp_servers(id,name,url,token) VALUES(?,?,?,?)',
                  ('tools', 'Tools', 'https://tools.invalid/mcp', store.seal('secret')))
    store.execute('INSERT INTO mcp_assignments VALUES(?,?,?)', ('parent', 'tools', '["search"]'))
    result = await provisioning_service(store, ProvisioningCloud()).create_subgroup('parent', 'Inherited')
    child = store.one('SELECT * FROM agents WHERE id=?', (result['id'],))
    assert {name: child[name] for name in ('thinking', 'compaction_provider_id', 'compaction_model',
                                         'auto_compact_percent', 'context_window', 'enabled_providers', 'enabled_mcp_servers')} == {
        'thinking': 'high', 'compaction_provider_id': 'provider', 'compaction_model': 'summary',
        'auto_compact_percent': 75, 'context_window': 100000,
        'enabled_providers': '["provider"]', 'enabled_mcp_servers': '["tools"]'}
    assert store.one('SELECT tools FROM mcp_assignments WHERE agent_id=?', (child['id'],))['tools'] == '["search"]'


async def test_owner_ssh_configuration_accepts_public_keys_only_and_vm_overview_is_informational(store, monkeypatch):
    import asyncssh
    add_parent(store)
    service = Service(store, SimpleNamespace(max_output=65536, cloudstack_ui_url='https://cloud.invalid/client'))
    owner = {'userid': 'human-owner', 'type': 1}
    key = asyncssh.generate_private_key('ssh-ed25519')
    public = key.export_public_key().decode().strip()
    await service.save_owner_ssh_key(owner, public)
    assert service.owner_ssh_key(owner) == public
    for invalid in (key.export_private_key().decode(), 'not a public key'):
        with pytest.raises(ValueError):
            await service.save_owner_ssh_key(owner, invalid)
    with pytest.raises(PermissionError):
        await service.save_owner_ssh_key({'_agent_id': 'parent', 'userid': 'human-owner', 'type': 1}, public)
    async def authorize(identity, agent_id):
        return await service.agent(agent_id)
    calls = []
    class Native:
        async def raw(self, command, params):
            calls.append((command, params))
            return {'virtualmachine': [{'id': 'vm', 'name': 'Managed', 'state': 'Running',
                                        'nic': [{'isdefault': True, 'ipaddress': '10.50.0.2'}]},
                                       {'id': 'unmanaged-1'}, {'id': 'unmanaged-2'}]}
    async def client(agent):
        assert agent['id'] == 'parent'
        return Native()
    service.authorize, service.cloud_client = authorize, client
    store.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key) VALUES(?,?,?,?)',
                  ('vm', 'parent', 'dirigent', store.seal('private')))
    queries, read = [], store.all
    monkeypatch.setattr(store, 'all', lambda sql, *args: queries.append(sql) or read(sql, *args))
    machines = await service.vm_overview(owner, 'parent')
    assert sum('vm_access' in sql for sql in queries) == 1  # not one per VM
    assert machines[0]['username'] == 'dirigent' and machines[0]['address'] == '10.50.0.2'
    assert [(vm['username'], vm['port']) for vm in machines[1:]] == [(None, 22)] * 2
    assert machines[0]['cloudstack_url'] == 'https://cloud.invalid/client/#/vm/vm'
    assert calls == [('listVirtualMachines', {'listall': True})]
    assert 'private' not in str(machines)


@pytest.mark.parametrize('wrong_native_type', [False, True])
async def test_global_admin_provisions_dedicated_root_account_and_preserves_existing_settings(store, wrong_native_type):
    from dirigentenstab.limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT
    add_parent(store)
    store.execute('UPDATE agents SET id=? WHERE id=?', (APP_ROOT_AGENT, 'parent'))
    main_before = store.one('SELECT * FROM agents WHERE id=?', (APP_ROOT_AGENT,))
    cloud = ProvisioningCloud()
    cloud.domains.append({'id': 'native-root', 'name': 'ROOT', 'level': 0})
    original_raw = cloud.raw

    async def raw(command, params=None):
        if command == 'listApis':
            return {'api': [{'name': name} for name in ('registerUserKeys', 'listUserKeys', 'deleteUserKeys')]}
        if command == 'listDomains' and (params or {}).get('id') == 'native-root':
            return {'domain': cloud.domains[:1]}
        response = await original_raw(command, params)
        if wrong_native_type and command == 'listAccounts' and (params or {}).get('id') == 'child-account':
            return {'account': [{**account, 'accounttype': 2} for account in response['account']]}
        return response

    cloud.raw = raw
    service = provisioning_service(store, cloud)
    root = cloud.domains[0]
    if wrong_native_type:
        with pytest.raises(PermissionError, match='native root administrator authority'):
            await service.provision_global_admin(cloud=cloud, root=root)
        assert not store.one('SELECT id FROM agents WHERE id=?', (GLOBAL_ADMIN_AGENT,))
        assert store.one('SELECT * FROM agents WHERE id=?', (APP_ROOT_AGENT,)) == main_before
        return
    result = await service.provision_global_admin(cloud=cloud, root=root)
    assert result['id'] == GLOBAL_ADMIN_AGENT
    agent = await service.agent(GLOBAL_ADMIN_AGENT)
    assert agent['domain_id'] == 'native-root' and agent['account_id'] != main_before['account_id']
    assert agent['provider_id'] == main_before['provider_id'] and agent['model'] == main_before['model']
    assert agent['enabled_providers'] is None and agent['enabled_mcp_servers'] is None
    assert agent['owner_ssh_key_enabled'] == 1
    assert store.open(agent['credentials']) != store.open(main_before['credentials'])
    assert not any(command == 'createDomain' for command, _ in cloud.calls)
    creation = next(params for command, params in cloud.calls if command == 'createAccount')
    assert creation['accounttype'] == 1 and creation['domainid'] == 'native-root'
    assert store.one('SELECT * FROM agents WHERE id=?', (APP_ROOT_AGENT,)) == main_before
    store.execute('UPDATE agents SET enabled_providers=?,owner_ssh_key_enabled=0,model=? WHERE id=?',
                  ('[]', 'custom', GLOBAL_ADMIN_AGENT))
    before = store.one('SELECT * FROM agents WHERE id=?', (GLOBAL_ADMIN_AGENT,))
    calls = len(cloud.calls)
    await service.provision_global_admin(cloud=cloud, root=root)
    assert store.one('SELECT * FROM agents WHERE id=?', (GLOBAL_ADMIN_AGENT,)) == before
    assert len(cloud.calls) == calls


@pytest.mark.parametrize('identity', [{'_agent_id': 'main', 'type': 2}, {'type': 2}])
async def test_global_admin_authorization_rejects_nonroot_before_cloud_requests(store, identity):
    from dirigentenstab.limits import GLOBAL_ADMIN_AGENT
    add_parent(store)
    store.execute('UPDATE agents SET id=? WHERE id=?', (GLOBAL_ADMIN_AGENT, 'parent'))
    service = Service(store, SimpleNamespace())
    with pytest.raises(PermissionError, match='requires a root administrator'):
        await service.authorize(identity, GLOBAL_ADMIN_AGENT)


async def test_global_admin_provisioning_requires_human_root(store):
    service = Service(store, SimpleNamespace())
    for identity in ({'type': 2}, {'type': 1, '_agent_id': 'root'}, None):
        with pytest.raises(PermissionError, match='human root administrator'):
            await service.provision_global_admin(identity)
    assert not store.all('SELECT id FROM provisioning')


async def test_global_admin_uses_own_identity_for_native_root_offering_metadata_and_execution(store):
    from dirigentenstab.limits import GLOBAL_ADMIN_AGENT
    add_parent(store)
    store.execute('UPDATE agents SET id=? WHERE id=?', (GLOBAL_ADMIN_AGENT, 'parent'))
    service = Service(store, SimpleNamespace(max_output=65536))
    calls = []
    catalogue = {name: {'name': name, 'params': [{'name': 'domainid', 'type': 'string'}]}
                 for name in ('listVgpuProfiles', 'createServiceOffering', 'updateServiceOffering')}

    class NativeRoot:
        async def catalogue(self, **kwargs):
            return catalogue

        async def execute(self, command, params):
            calls.append((command, params))
            return {'success': True}

    async def cloud_client(agent):
        assert agent['id'] == GLOBAL_ADMIN_AGENT
        return NativeRoot()

    service.cloud_client = cloud_client
    assert (await service.describe_api(GLOBAL_ADMIN_AGENT, 'createServiceOffering'))['params'][0]['name'] == 'domainid'
    assert (await service.search_api(GLOBAL_ADMIN_AGENT, 'Vgpu'))[0]['name'] == 'listVgpuProfiles'
    assert await service.execute(GLOBAL_ADMIN_AGENT, 'createServiceOffering', {'domainid': 'public'}) == {'success': True}
    assert calls == [('createServiceOffering', {'domainid': 'public'})]


# Automatic reconciliation: the hub resolves stale deployments itself.
async def _row(service):
    return service.store.one('SELECT phase,vm_id FROM vm_deployments')


async def test_reconcile_closes_a_purged_job_with_an_error_vm(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [_vm(name, 'Error')]
    _with_job(service, cloud, operation_id, name, PURGED)
    await service.reconcile_deployments()
    assert await _row(service) == {'phase': 'rejected', 'vm_id': None}
    assert service.store.all('SELECT * FROM vm_access') == []
    assert service.store.one('SELECT actor,target FROM audit WHERE operation=?', ('deployment-auto-reconciled',)) == {
        'actor': 'parent', 'target': operation_id}
    assert all(command in {'listAccounts', 'listVirtualMachines', 'queryAsyncJobResult'} for command, _ in cloud.calls)


@pytest.mark.parametrize('jobstatus', [1, 2])
async def test_reconcile_closes_a_finished_job_with_no_vm(failed_deployment, jobstatus):
    service, cloud, operation_id, name = failed_deployment
    _with_job(service, cloud, operation_id, name, jobstatus)
    await service.reconcile_deployments()
    assert (await _row(service))['phase'] == 'rejected'


async def test_reconcile_leaves_a_running_job_untouched(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    _with_job(service, cloud, operation_id, name, 0)
    await service.reconcile_deployments()
    assert await _row(service) == {'phase': 'failed', 'vm_id': None}
    assert len(service.store.all('SELECT * FROM vm_access')) == 1
    assert not service.store.all('SELECT * FROM audit WHERE operation=?', ('deployment-auto-reconciled',))


async def test_reconcile_leaves_other_job_errors_untouched(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    _with_job(service, cloud, operation_id, name, CloudError('CloudStack error 530: internal error', rejected=False))
    await service.reconcile_deployments()
    assert (await _row(service))['phase'] == 'failed'


@pytest.mark.parametrize('state', ['Starting', 'Stopping', 'Migrating', 'Unknown'])
async def test_reconcile_leaves_a_transient_live_vm_untouched(failed_deployment, state):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [_vm(name, state)]
    _with_job(service, cloud, operation_id, name, 2)
    await service.reconcile_deployments()
    assert await _row(service) == {'phase': 'failed', 'vm_id': None}


async def test_reconcile_binds_a_unique_usable_vm(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [_vm(name, 'Stopped', 'owned-vm')]
    _with_job(service, cloud, operation_id, name, 2)
    await service.reconcile_deployments()
    assert await _row(service) == {'phase': 'complete', 'vm_id': 'owned-vm'}
    assert not service.store.all('SELECT * FROM audit WHERE operation=?', ('deployment-auto-reconciled',))


async def test_reconcile_leaves_ambiguous_running_vms_untouched(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [_vm(name, 'Running', 'one'), _vm(name, 'Running', 'two')]
    _with_job(service, cloud, operation_id, name, 2)
    await service.reconcile_deployments()
    assert (await _row(service))['phase'] == 'failed'


async def test_reconcile_closes_prepared_without_a_job_only_after_the_grace_period(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    service.store.execute("UPDATE vm_deployments SET phase='prepared',updated=?", (time.time() - 60,))
    await service.reconcile_deployments()
    assert (await _row(service))['phase'] == 'prepared'
    service.store.execute('UPDATE vm_deployments SET updated=?', (time.time() - service.PREPARED_GRACE_SECONDS - 1,))
    cloud.vms = [_vm(name, 'Starting')]
    await service.reconcile_deployments()
    assert (await _row(service))['phase'] == 'prepared'
    cloud.vms = []
    await service.reconcile_deployments()
    assert (await _row(service))['phase'] == 'rejected'
    assert service.store.all('SELECT * FROM vm_access') == []


@pytest.mark.parametrize('phase', ['dispatched', 'failed'])
async def test_reconcile_never_closes_an_old_dispatched_or_failed_row_without_a_saved_job(failed_deployment, phase):
    service, cloud, operation_id, name = failed_deployment
    service.store.execute('UPDATE vm_deployments SET phase=?,updated=1', (phase,))
    await service.reconcile_deployments()
    assert (await _row(service))['phase'] == phase


async def test_deploy_managed_reconciles_its_agents_stale_row_instead_of_refusing(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    cloud.vms = [_vm(name, 'Error')]
    _with_job(service, cloud, operation_id, name, PURGED)

    class Stop(Exception):
        pass

    class NoCatalogue:
        async def catalogue(self):
            raise Stop

    with pytest.raises(Stop):  # got past the "needs recovery" refusal
        await service._deploy_managed(await service.agent('parent'), NoCatalogue(), {})
    assert (await _row(service))['phase'] == 'rejected'


async def test_deploy_managed_still_refuses_while_the_row_stays_unresolved(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    _with_job(service, cloud, operation_id, name, 0)
    with pytest.raises(CloudError, match='needs recovery'):
        await service._deploy_managed(await service.agent('parent'), cloud, {})


async def test_one_failing_row_does_not_stop_reconciliation_of_the_others(failed_deployment):
    service, cloud, operation_id, name = failed_deployment
    store = service.store
    store.execute("INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) "
                  "SELECT 'other','Other','other-domain','other-account','other-user',credentials FROM agents WHERE id='parent'")
    store.execute('INSERT INTO vm_deployments VALUES(?,?,?,?,NULL,?,?)',
                  ('second', 'other', 'ds-vm-second', store.seal({'name': 'ds-vm-second'}), 'prepared', 1))
    original = service.cloud_client

    async def client(agent, purpose='runtime'):
        if agent['id'] == 'other':
            raise CloudError('credentials expired')
        return await original(agent, purpose)

    service.cloud_client = client
    _with_job(service, cloud, operation_id, name, PURGED)
    await service.reconcile_deployments()
    assert store.one('SELECT phase FROM vm_deployments WHERE id=?', ('second',))['phase'] == 'prepared'
    assert store.one('SELECT phase FROM vm_deployments WHERE id=?', (operation_id,))['phase'] == 'rejected'


async def bootstrap_service(store, cloud, instance=None):
    settings = SimpleNamespace(max_output=65536, **({'instance_name': instance} if instance is not None else {}))
    service = provisioning_service(store, cloud)
    service.settings = settings
    service.client = lambda credentials: cloud
    cloud_root = {'id': 'root-domain', 'name': 'ROOT', 'path': 'ROOT', 'level': 0}
    cloud.parent_domain.update(cloud_root)
    cloud.parent_account['domainid'] = 'root-domain'
    cloud.parent_user['domainid'] = 'root-domain'
    original = cloud.raw

    async def raw(command, params=None):
        if command == 'listApis':
            return {'api': [{'name': name} for name in ('registerUserKeys', 'listUserKeys', 'deleteUserKeys')]}
        if command == 'listDomains' and not (params or {}).get('id') and not (params or {}).get('name'):
            return {'domain': [cloud_root]}
        if command == 'listDomains' and (params or {}).get('id') == 'root-domain':
            return {'domain': [cloud_root]}
        return await original(command, params)

    cloud.raw = raw
    return service


@pytest.mark.parametrize('instance,names', [
    (None, {'ds-00000000000000000000', 'ds-global-admin'}),
    ('', {'ds-00000000000000000000', 'ds-global-admin'}),
    ('staging', {'ds-00000000000000000000-staging', 'ds-global-admin-staging'})])
async def test_fixed_agents_get_instance_suffix_only_when_configured(store, instance, names):
    cloud = ProvisioningCloud()
    service = await bootstrap_service(store, cloud, instance)
    await service.bootstrap({})
    assert {a['name'] for a in cloud.accounts} == names


async def test_fresh_bootstrap_refuses_existing_names_and_leaves_no_row(store):
    cloud = ProvisioningCloud()
    cloud.domains.append({'id': 'other-domain', 'name': 'Agents--ds-00000000000000000000',
                          'parentdomainid': 'root-domain'})
    service = await bootstrap_service(store, cloud)
    with pytest.raises(RuntimeError, match='INSTANCE_NAME'):
        await service.bootstrap({})
    assert not store.all('SELECT id FROM provisioning') and not cloud.keys


async def test_fresh_global_admin_refuses_existing_account(store):
    cloud = ProvisioningCloud()
    cloud.accounts.append({'id': 'other-admin', 'name': 'ds-global-admin-staging', 'domainid': 'root-domain',
                           'user': []})
    service = await bootstrap_service(store, cloud, 'staging')
    with pytest.raises(RuntimeError, match='INSTANCE_NAME'):
        await service.bootstrap({})
    assert not store.one('SELECT id FROM provisioning WHERE id=?', (GLOBAL_ADMIN_AGENT,))


async def test_bootstrap_resume_still_adopts_existing_names(store):
    cloud = ProvisioningCloud('createAccount')
    service = await bootstrap_service(store, cloud)
    with pytest.raises(CloudError):
        await service.bootstrap({})
    assert cloud.domains and cloud.accounts
    await service.bootstrap({})
    assert store.one('SELECT phase FROM provisioning WHERE id=?', (APP_ROOT_AGENT,))['phase'] == 'complete'


async def test_bootstrap_seeds_default_instructions_for_main_agent_and_global_admin(store):
    from dirigentenstab.limits import APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT
    from dirigentenstab.service import DEFAULT_INSTRUCTIONS, GLOBAL_ADMIN_INSTRUCTIONS
    service = await bootstrap_service(store, ProvisioningCloud())
    await service.bootstrap({})
    rows = {r['id']: r['instructions'] for r in store.all('SELECT id,instructions FROM provisioning')}
    assert rows == {APP_ROOT_AGENT: DEFAULT_INSTRUCTIONS, GLOBAL_ADMIN_AGENT: GLOBAL_ADMIN_INSTRUCTIONS}
    assert GLOBAL_ADMIN_INSTRUCTIONS.startswith('Manage CloudStack globally using your own native root administrator identity.\n\n')
    assert DEFAULT_INSTRUCTIONS.count('\n') >= 20 and 'Only the human owner assigns work' in DEFAULT_INSTRUCTIONS


def test_migration_replaces_only_exact_old_default_instructions(tmp_path):
    from dirigentenstab.service import DEFAULT_INSTRUCTIONS, GLOBAL_ADMIN_INSTRUCTIONS
    master = tmp_path / 'master'
    master.write_bytes(Fernet.generate_key())
    path = tmp_path / 'state.db'
    old = 'Manage this domain safely. Only the human owner assigns work.'
    store = Store(str(path), str(master))
    store.execute('ALTER TABLE agents DROP COLUMN enabled_secrets')
    store.execute('ALTER TABLE agents DROP COLUMN shell_image')
    store.execute('DROP TABLE secrets')
    store.execute('DROP TABLE queued_messages')
    store.execute('DROP TABLE conversation_seen')
    store.execute('DROP INDEX conversations_mcp_key_agent')
    store.execute('ALTER TABLE conversations DROP COLUMN mcp_key_id')
    store.execute('ALTER TABLE conversations DROP COLUMN pinned')
    store.execute('DROP TABLE mcp_export_keys')
    store.execute('ALTER TABLE providers DROP COLUMN extra_headers')
    store.execute('ALTER TABLE providers DROP COLUMN timeout_seconds')
    store.execute('ALTER TABLE skills DROP COLUMN builtin')
    store.execute('DROP TABLE conversation_context_cache')
    store.execute('ALTER TABLE agents DROP COLUMN max_output_tokens')
    store.execute('PRAGMA user_version=21')
    old_admin = ('Manage CloudStack globally using your own native root administrator identity. '
                 'Only the human owner assigns work.')
    for name, text in (('old', old), ('admin', old_admin), ('custom', old + ' Extra.'), ('empty', '')):
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,model,instructions) '
                      'VALUES(?,?,?,?,?,?,?,?)', (name, name, 'd' + name, 'a' + name, 'u' + name, store.seal({}), 'm', text))
        store.execute('INSERT INTO provisioning(id,parent_id,name,model,instructions,updated) VALUES(?,?,?,?,?,?)',
                      (name, None, name, 'm', text, 1))
    reopened = Store(str(path), str(master))
    for table in ('agents', 'provisioning'):
        rows = {row['id']: row['instructions'] for row in reopened.all(f'SELECT id,instructions FROM {table}')}
        assert rows['old'] == DEFAULT_INSTRUCTIONS and rows['admin'] == GLOBAL_ADMIN_INSTRUCTIONS
        assert rows['custom'] == old + ' Extra.' and rows['empty'] == ''


def _domain_agent_setup(store):
    add_parent(store)
    cloud = ProvisioningCloud()
    cloud.domains.extend([cloud.parent_domain,
                          {'id': 'empty', 'name': 'Empty', 'parentdomainid': 'parent-domain', 'path': 'ROOT/Parent/Empty', 'level': 2}])
    service = provisioning_service(store, cloud)

    async def human_call(identity, command, params=None):
        return await cloud.raw(command, params)

    async def chain(agent):  # tests/test_domain_agents.py covers the real one
        return [agent if agent['id'] else await service.agent('parent')]
    service.human_call, service.agent_chain = human_call, chain
    return service, cloud, {'userid': 'owner', 'type': 2, '_session': 's'}


async def test_add_domain_agent_uses_human_session_in_existing_domain_and_inherits_nearest_ancestor(store):
    service, cloud, human = _domain_agent_setup(store)
    child = await service.add_domain_agent(human, 'empty', 'Empty')
    assert child['domain_id'] == 'empty'
    assert not any(command == 'createDomain' for command, _ in cloud.calls)
    creation = next(params for command, params in cloud.calls if command == 'createAccount')
    assert creation['domainid'] == 'empty' and creation['accounttype'] == 2
    row = await service.agent(child['id'])
    assert row['provider_id'] == 'provider' and row['model'] == 'parent-model'
    assert row['instructions'] == 'Parent instructions'
    assert store.one('SELECT parent_id FROM provisioning WHERE id=?', (child['id'],))['parent_id'] == 'parent'
    assert store.one("SELECT actor FROM audit WHERE operation='add-domain-agent' AND target=?",
                     (child['id'],))['actor'] == 'owner'


async def test_add_domain_agent_rejects_agents_unknown_domains_and_occupied_domains(store):
    service, cloud, human = _domain_agent_setup(store)
    with pytest.raises(PermissionError):
        await service.add_domain_agent({**human, '_agent_id': 'parent'}, 'empty', 'Empty')
    with pytest.raises(PermissionError, match='Domain unavailable'):
        await service.add_domain_agent(human, 'hidden', 'Empty')
    with pytest.raises(ValueError, match='already has an agent'):
        await service.add_domain_agent(human, 'parent-domain', 'Again')
    with pytest.raises(ValueError, match='short agent name'):
        await service.add_domain_agent(human, 'empty', '../x')
    assert not any(command in {'createAccount', 'createDomain'} for command, _ in cloud.calls)


@pytest.mark.parametrize('apis,allowed', [(['createAccount', 'registerUserKeys'], True), (['createAccount'], False)])
async def test_add_agent_permission_follows_human_api_catalogue(store, apis, allowed):
    add_parent(store)
    service = Service(store, SimpleNamespace())

    async def human_call(identity, command, params=None):
        if command == 'listApis':
            return {'api': [{'name': name} for name in apis]}
        return {}
    service.human_call = human_call
    assert await service.can_add_agent({'type': 2}) is allowed


OFFER = '00000000-0000-0000-0000-000000000003'


def _named_deploy_cloud(store, existing=()):
    class NamedCloud(Cloud):
        sent = None

        def __init__(self):
            super().__init__(SimpleNamespace(), {'apikey': 'parent-api', 'secretkey': 'parent-secret'})

        async def catalogue(self, *, refresh=False):
            return {'deployVirtualMachine': {'name': 'deployVirtualMachine', 'params': [
                {'name': 'name', 'type': 'string'}, {'name': 'userdata', 'type': 'string'},
                {'name': 'serviceofferingid', 'type': 'uuid'}]}}

        async def raw(self, command, request):
            if command == 'listServiceOfferings':
                return {'serviceoffering': [{'id': request['id'], 'gpucount': 0}]}
            if command == 'listVirtualMachines':
                return {'virtualmachine': list(existing)}
            assert command == 'deployVirtualMachine'
            self.sent = request
            return {'virtualmachine': [{'id': 'new-vm', 'name': request['name']}]}

    cloud = NamedCloud()
    service = Service(store, SimpleNamespace(max_output=65536))

    async def client(agent, purpose='runtime'):
        return cloud

    service.cloud_client = client
    return service, cloud


@pytest.mark.parametrize('given', ['web-builder', None])
async def test_managed_deploy_keeps_agent_name_else_generates_one(store, given):
    add_parent(store)
    service, cloud = _named_deploy_cloud(store)
    await service._deploy_managed(await service.agent('parent'), cloud, {'serviceofferingid': OFFER} | ({'name': given} if given else {}))
    assert cloud.sent['name'] == given or (given is None and cloud.sent['name'].startswith('ds-vm-'))
    assert store.one('SELECT name FROM vm_deployments')['name'] == cloud.sent['name']


async def test_managed_deploy_rejects_a_name_already_used_in_the_account(store):
    add_parent(store)
    service, cloud = _named_deploy_cloud(store, [{'id': 'old', 'name': 'web-builder', 'state': 'Stopped'}])
    with pytest.raises(ValueError, match='already exists'):
        await service._deploy_managed(await service.agent('parent'), cloud, {'serviceofferingid': OFFER, 'name': 'web-builder'})
    assert cloud.sent is None and store.all('SELECT * FROM vm_deployments') == []


async def test_managed_deploy_name_is_reusable_after_rejection_and_by_other_agents(store):
    add_parent(store)
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,model) VALUES(?,?,?,?,?,?,?)',
                  ('other', 'other', 'od', 'oa', 'ou', store.seal({}), 'm'))
    service, cloud = _named_deploy_cloud(store)
    raw, ids = cloud.raw, iter(['vm-1', 'vm-2'])

    async def unique_vm(command, request):
        result = await raw(command, request)
        return {'virtualmachine': [{**result['virtualmachine'][0], 'id': next(ids)}]} if command == 'deployVirtualMachine' else result

    cloud.raw = unique_vm
    params = {'serviceofferingid': OFFER, 'name': 'web-builder'}
    parent = await service.agent('parent')
    store.execute("INSERT INTO vm_deployments VALUES('old','parent','web-builder',?,NULL,'rejected',1)", (store.seal({}),))
    await service._deploy_managed(parent, cloud, params)
    await service._deploy_managed(await service.agent('other'), cloud, params)
    assert [r['name'] for r in store.all('SELECT name FROM vm_deployments')] == ['web-builder'] * 3


def test_migration_025_drops_deployment_name_uniqueness_and_keeps_rows(tmp_path):
    master = tmp_path / 'master'
    master.write_bytes(Fernet.generate_key())
    path = tmp_path / 'state.db'
    store = Store(str(path), str(master))
    store.execute('DROP TABLE vm_deployments')
    store.execute('CREATE TABLE vm_deployments (id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents(id), '
                  'name TEXT NOT NULL UNIQUE, params BLOB NOT NULL, vm_id TEXT, phase TEXT NOT NULL, updated REAL NOT NULL)')
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,model) VALUES(?,?,?,?,?,?,?)',
                  ('a', 'a', 'd', 'c', 'u', store.seal({}), 'm'))
    store.execute("INSERT INTO vm_deployments VALUES('one','a','web',x'01','vm','complete',5)")
    store.execute('ALTER TABLE providers DROP COLUMN extra_headers')
    store.execute('DROP INDEX conversations_mcp_key_agent')
    store.execute('ALTER TABLE conversations DROP COLUMN pinned')
    store.execute('DROP TABLE queued_messages')
    store.execute('ALTER TABLE conversations DROP COLUMN mcp_key_id')
    store.execute('DROP TABLE mcp_export_keys')
    store.execute('ALTER TABLE agents DROP COLUMN shell_image')
    store.execute('ALTER TABLE providers DROP COLUMN timeout_seconds')
    store.execute('ALTER TABLE skills DROP COLUMN builtin')
    store.execute('DROP TABLE conversation_context_cache')
    store.execute('ALTER TABLE agents DROP COLUMN max_output_tokens')
    store.execute('PRAGMA user_version=24')
    reopened = Store(str(path), str(master))
    reopened.execute("INSERT INTO vm_deployments VALUES('two','a','web',x'02',NULL,'rejected',6)")
    assert [(r['id'], r['vm_id'], r['phase'], r['updated']) for r in reopened.all('SELECT * FROM vm_deployments ORDER BY id')] == [
        ('one', 'vm', 'complete', 5), ('two', None, 'rejected', 6)]
    with pytest.raises(sqlite3.IntegrityError):
        reopened.execute("INSERT INTO vm_deployments VALUES('three','missing','web',x'03',NULL,'rejected',7)")


async def test_recover_operation_with_unknown_id_is_a_configuration_error_naming_deployment_id(store):
    from dirigentenstab.diagnostics import diagnose
    add_parent(store)
    service = Service(store, SimpleNamespace(max_output=65536))
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,model) VALUES(?,?,?,?,?,?,?)',
                  ('other', 'other', 'od', 'oa', 'ou', store.seal({}), 'm'))
    store.execute("INSERT INTO vm_deployments VALUES('theirs','other','n',x'01',NULL,'rejected',1)")
    with pytest.raises(ValueError) as caught:
        await service.recover_operation('parent', 'theirs')
    error = diagnose(caught.value, agent_id='parent', tool='recover_operation')
    assert error.category == 'configuration' and 'deployment_id' in str(error) and 'Reference' in str(error)


@pytest.mark.parametrize('listing_fails', [False, True])
async def test_sidebar_hides_vms_cloudstack_no_longer_lists_unless_listing_fails(store, listing_fails):
    add_parent(store)
    for vm_id in ('alive', 'gone'):
        store.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key,host_key,port) VALUES(?,?,?,?,?,?)',
                      (vm_id, 'parent', 'u', 'k', 'h', 22))
    service = Service(store, SimpleNamespace(max_output=65536))

    async def human_call(identity, command, params=None):
        if command == 'listVirtualMachines' and listing_fails:
            raise CloudError('down')
        return {'domain': [{'id': 'parent-domain'}], 'virtualmachine': [{'id': 'alive', 'name': 'web'}]}

    async def skills(identity):
        return []

    service.human_call, service.list_skills = human_call, skills
    result = await service.hierarchy({'type': 1, 'userid': 'human'})
    assert sorted(v['id'] for v in result['vms']) == (['alive', 'gone'] if listing_fails else ['alive'])


async def test_tagged_shell_hosts_returns_empty_without_eligible_or_when_owner_missing(store):
    add_parent(store)
    service = Service(store, SimpleNamespace(max_output=65536))
    calls = []

    async def fail_agent(aid):
        calls.append(aid)
        raise PermissionError('Agent is unavailable')

    service.agent = fail_agent
    assert await service.tagged_shell_hosts() == []
    assert calls == []
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,?,?,?,?,?)',
                  (APP_ROOT_AGENT, 'Main', 'main-d', 'main-a', 'main-u', store.seal({})))
    store.execute('INSERT INTO vm_access(vm_id,owner_agent,username,private_key,host_key,port) VALUES(?,?,?,?,?,?)',
                  ('vm-1', APP_ROOT_AGENT, 'dirigent', store.seal('k'), 'ssh-ed25519 AAAA', 22))
    assert await service.tagged_shell_hosts() == []
    assert calls == [APP_ROOT_AGENT, GLOBAL_ADMIN_AGENT]


async def test_inflight_deploy_is_protected_and_per_agent_locks_do_not_block_other_agents(store, monkeypatch):
    add_parent(store)
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,model) VALUES(?,?,?,?,?,?,?)',
                  ('other', 'other', 'od', 'oa', 'ou', store.seal({}), 'm'))
    service, cloud = _named_deploy_cloud(store)
    entered, release = asyncio.Event(), asyncio.Event()
    other_done = asyncio.Event()
    raw = cloud.raw

    async def slow_deploy(command, request):
        if command == 'deployVirtualMachine' and request['name'] == 'slow-vm':
            entered.set()
            await release.wait()
            return {'jobid': 'slow-job'}
        if command == 'queryAsyncJobResult':
            return {'jobstatus': 2, 'jobresult': {'errortext': 'rejected'}}
        res = await raw(command, request)
        if command == 'deployVirtualMachine' and request['name'] == 'fast-vm':
            other_done.set()
        return res

    cloud.raw = slow_deploy
    task = asyncio.create_task(service.execute('parent', 'deployVirtualMachine',
                                               {'serviceofferingid': OFFER, 'name': 'slow-vm'}, managed=True))
    await asyncio.wait_for(entered.wait(), 2)
    op = store.one('SELECT id FROM vm_deployments WHERE agent_id=?', ('parent',))
    await service.reconcile_deployments()
    assert store.one('SELECT phase FROM vm_deployments WHERE id=?', (op['id'],))['phase'] == 'dispatched'
    assert store.one('SELECT 1 FROM vm_access WHERE vm_id=?', ('pending-' + op['id'],))
    with pytest.raises(CloudError, match='actively in flight'):
        await service.recover_operation('parent', op['id'], abandon=True)
    # Other agent's deploy proceeds without waiting on parent's deploy lock.
    await asyncio.wait_for(service.execute('other', 'deployVirtualMachine',
                                           {'serviceofferingid': OFFER, 'name': 'fast-vm'}, managed=True), 2)
    assert other_done.is_set()
    # Mark rejected concurrently before jobstatus==2 completes; phase='failed' must not resurrect it.
    store.execute("UPDATE vm_deployments SET phase='rejected' WHERE id=?", (op['id'],))
    release.set()
    with pytest.raises(CloudError):
        await task
    assert store.one('SELECT phase FROM vm_deployments WHERE id=?', (op['id'],))['phase'] == 'rejected'


async def test_configuration_change_pause_scope_is_narrowed(store):
    add_parent(store)
    store.execute('INSERT INTO providers(id,name,protocol,base_url,api_key,default_model) VALUES(?,?,?,?,?,?)',
                  ('p2', 'Second', 'chat', 'http://other/v1', store.seal('k2'), 'm2'))
    for aid, pid, cpid in (('child', 'provider', None), ('sibling', 'p2', None), ('compactor', 'p2', 'provider')):
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,provider_id,compaction_provider_id) '
                      'VALUES(?,?,?,?,?,?,?,?)', (aid, aid, aid + '-domain', aid + '-a', aid + '-u', store.seal({}), pid, cpid))
    service = Service(store, SimpleNamespace(max_output=65536))
    paused = []

    class RT:
        async def pause_agents(self, ids):
            paused.append(('pause', set(ids)))

        async def resume_agents(self, ids):
            paused.append(('resume', set(ids)))

    service.runtime = RT()

    async def authorize(identity, agent_id, **kwargs):
        return await service.agent(agent_id)

    async def chain(agent):
        return [await service.agent('parent'), agent] if agent['id'] == 'child' else [agent]

    async def cloud_client(agent):
        async def raw(cmd, params=None):
            return {'domain': [{'id': 'parent-domain', 'level': 1},
                               {'id': 'child-domain', 'parentdomainid': 'parent-domain', 'level': 2}]}
        return SimpleNamespace(raw=raw)

    service.authorize, service.agent_chain, service.cloud_client = authorize, chain, cloud_client
    await service.update_agent({'userid': 'owner', 'type': 1}, 'parent', 'provider', 'm', 'New prompt')
    assert paused == [('pause', {'parent'}), ('resume', {'parent'})]
    paused.clear()
    await service.update_agent({'userid': 'owner', 'type': 1}, 'parent', 'provider', 'm', 'New prompt', enabled_providers=['provider'])
    assert paused == [('pause', {'parent', 'child'}), ('resume', {'parent', 'child'})]
    paused.clear()
    await service.save_provider({'userid': 'owner', 'type': 1}, 'Local', 'chat', 'http://inference/v1', 'k', provider_id='provider')
    assert paused == [('pause', {'parent', 'child', 'compactor'}), ('resume', {'parent', 'child', 'compactor'})]


async def test_service_execute_passes_listall_when_inspecting_descendant_gpu_vm(store, monkeypatch):
    from dirigentenstab import gpu
    add_parent(store)
    service = Service(store, SimpleNamespace(max_output=65536, gpu_helper_socket='/tmp/sock'))
    seen_list = []

    class Cloud:
        async def raw(self, cmd, params=None):
            if cmd == 'listVirtualMachines':
                seen_list.append(params)
                return {'virtualmachine': [{'id': 'vm-child', 'serviceofferingid': 'gpu'}]}
            if cmd == 'listServiceOfferings':
                return {'serviceoffering': [{'id': params['id'], 'gpucount': 1}]}
            raise AssertionError(cmd)

    service.cloud_client = lambda agent: asyncio.sleep(0, result=Cloud())
    monkeypatch.setattr(service, 'preflight', lambda: None)
    monkeypatch.setattr('dirigentenstab.service.helper_call', lambda *a, **k: asyncio.sleep(0, result={'virtualmachine': {'id': 'vm-child'}}))
    token = gpu.GPU_CONTEXT.set({'run_id': 'r1', 'call_id': 'c1'})
    try:
        await service.execute('parent', 'startVirtualMachine', {'id': 'vm-child'}, managed=True)
    finally:
        gpu.GPU_CONTEXT.reset(token)
    assert seen_list == [{'id': 'vm-child', 'listall': True}]


async def test_cross_process_inflight_deploy_is_protected_across_service_instances(store):
    add_parent(store)
    helper_service, cloud = _named_deploy_cloud(store)
    hub_service = Service(Store(str(store.path), str(store.path.parent / 'master')), SimpleNamespace(max_output=65536))
    hub_service.cloud_client = helper_service.cloud_client
    entered, release = asyncio.Event(), asyncio.Event()
    raw = cloud.raw

    async def slow_deploy(command, request):
        if command == 'deployVirtualMachine':
            entered.set()
            await release.wait()
        return await raw(command, request)

    cloud.raw = slow_deploy
    task = asyncio.create_task(helper_service.execute('parent', 'deployVirtualMachine',
                                                      {'serviceofferingid': OFFER, 'name': 'helper-vm'}, managed=True))
    await asyncio.wait_for(entered.wait(), 2)
    op = store.one('SELECT id FROM vm_deployments WHERE agent_id=?', ('parent',))
    with pytest.raises(CloudError, match='actively in flight'):
        await hub_service.recover_operation('parent', op['id'], abandon=True)
    await hub_service.reconcile_deployments()
    assert store.one('SELECT 1 FROM vm_access WHERE vm_id=?', ('pending-' + op['id'],))
    release.set()
    await task
    assert store.one('SELECT phase FROM vm_deployments WHERE id=?', (op['id'],))['phase'] == 'complete'
    assert store.one('SELECT 1 FROM inflight_deploys WHERE id=?', (op['id'],)) is None


async def test_deploy_managed_lease_renewal_survives_transient_lock_and_never_masks_bound_vm(store, monkeypatch, caplog):
    import sqlite3
    from dirigentenstab import service as svc_mod
    add_parent(store)
    service, cloud = _named_deploy_cloud(store)
    raw = cloud.raw
    lease_ticks = 0
    two_ticks = asyncio.Event()
    original_sleep = asyncio.sleep
    original_execute = store.execute

    async def fast_sleep(delay, *args, **kwargs):
        if delay == 30:
            await original_sleep(0.01)
            return
        await original_sleep(delay, *args, **kwargs)

    def flaky_execute(sql, params=()):
        nonlocal lease_ticks
        if sql.startswith('UPDATE inflight_deploys SET expires='):
            lease_ticks += 1
            if lease_ticks == 1:
                raise sqlite3.OperationalError('database is locked')
            two_ticks.set()
        return original_execute(sql, params)

    async def slow_deploy(command, request):
        if command == 'deployVirtualMachine':
            await asyncio.wait_for(two_ticks.wait(), 2)
        return await raw(command, request)

    monkeypatch.setattr(svc_mod.asyncio, 'sleep', fast_sleep)
    monkeypatch.setattr(store, 'execute', flaky_execute)
    cloud.raw = slow_deploy
    with caplog.at_level('WARNING'):
        result = await service.execute('parent', 'deployVirtualMachine',
                                       {'serviceofferingid': OFFER, 'name': 'lease-vm'}, managed=True)
    assert result['virtualmachine'][0]['name'] == 'lease-vm'
    assert lease_ticks >= 2
    assert 'Failed to renew deploy lease' in caplog.text


async def test_deploy_managed_lease_delete_failure_preserves_result_and_error(store, monkeypatch, caplog):
    import sqlite3
    add_parent(store)
    service, cloud = _named_deploy_cloud(store)
    original_execute = store.execute

    def fail_delete(sql, params=()):
        if sql.startswith('DELETE FROM inflight_deploys'):
            raise sqlite3.OperationalError('database is locked')
        return original_execute(sql, params)

    monkeypatch.setattr(store, 'execute', fail_delete)
    with caplog.at_level('WARNING'):
        result = await service.execute('parent', 'deployVirtualMachine',
                                       {'serviceofferingid': OFFER, 'name': 'lease-del-vm'}, managed=True)
    assert result['virtualmachine'][0]['name'] == 'lease-del-vm'
    assert 'Failed to delete deploy lease' in caplog.text

    async def fail_cloud(command, params):
        if command == 'deployVirtualMachine':
            raise TimeoutError('network down')
        return await _named_deploy_cloud(store)[1].raw(command, params)

    cloud.raw = fail_cloud
    with pytest.raises(CloudError, match='uncertain outcome') as caught:
        await service.execute('parent', 'deployVirtualMachine',
                              {'serviceofferingid': OFFER, 'name': 'lease-err-vm'}, managed=True)
    assert caught.value.operation_id


async def test_context_includes_cache_friendly_orientation_zones_and_quotas(store):
    import re
    add_parent(store)
    store.execute('INSERT INTO providers(id,name,protocol,base_url,api_key,default_model) VALUES(?,?,?,?,?,?)',
                  ('prov-1', 'CustomLocal', 'chat', 'http://localhost/v1', store.seal(''), 'qwen-32b'))
    store.execute("UPDATE agents SET provider_id='prov-1', model='', context_window=32768 WHERE id='parent'")
    service = Service(store, SimpleNamespace(max_output=65536))

    async def raw(command, params=None):
        if command == 'listDomains':
            return {'domain': [{'id': 'parent-domain', 'name': 'Parent', 'path': 'ROOT/Parent',
                                'vmtotal': 2, 'vmlimit': 10, 'cputotal': 4, 'cpulimit': 'Unlimited',
                                'memorytotal': None, 'memorylimit': ''}]}
        if command == 'listZones':
            return {'zone': [{'id': 'zone-1', 'name': 'LocalZone', 'networktype': 'Basic', 'extra': 'ignored'}]}
        return {}

    async def cloud_client(agent):
        return SimpleNamespace(raw=raw, catalogue=lambda refresh=False: __import__('asyncio').sleep(0, result={'listZones': {}}))

    service.cloud_client = cloud_client
    service.agent_chain = lambda a: __import__('asyncio').sleep(0, result=[a])
    ctx = await service.context(await service.agent('parent'))
    assert re.fullmatch(r'\d{4}-\d{2}-\d{2}', ctx['date_utc'])
    assert ctx['app_version']
    assert ctx['agent'] == {
        'id': 'parent', 'name': 'Parent', 'role': 'CloudStack account',
        'provider_id': 'prov-1', 'model': 'qwen-32b', 'context_window': 32768,
    }
    assert ctx['cloudstack'] == {
        'domain_id': 'parent-domain', 'domain_name': 'Parent', 'domain_path': 'ROOT/Parent',
        'account_id': 'parent-account',
        'zones': [{'id': 'zone-1', 'name': 'LocalZone', 'networktype': 'Basic'}],
        'quotas': {'vm': {'limit': 10}, 'cpu': {'limit': 'Unlimited'}},
    }
    assert ctx['available_api_count'] == 1
    assert 'available_api_names' not in ctx and 'tools' not in ctx

    async def failing_zones(command, params=None):
        if command == 'listZones':
            raise CloudError('denied')
        return await raw(command, params)

    service.cloud_client = lambda agent: __import__('asyncio').sleep(
        0, result=SimpleNamespace(raw=failing_zones, catalogue=lambda refresh=False: __import__('asyncio').sleep(0, result={})))
    ctx2 = await service.context(await service.agent('parent'))
    assert ctx2['cloudstack']['zones'] == []


async def test_provider_timeout_seconds_validation_and_persistence(store):
    from dirigentenstab.service import provider_timeout
    service = Service(store, SimpleNamespace())
    owner = {'userid': 'owner', 'type': 1}
    pid = await service.save_provider(owner, 'Local', 'chat', 'http://localhost/v1', '', timeout_seconds=300)
    assert (await service.get_provider(owner, pid))['timeout_seconds'] == 300
    assert (await service.providers(owner))[0]['timeout_seconds'] == 300
    assert provider_timeout(await service.get_provider(owner, pid)) == 300
    await service.save_provider(owner, 'Local', 'chat', 'http://localhost/v1', '', provider_id=pid)
    assert (await service.get_provider(owner, pid))['timeout_seconds'] == 300
    await service.save_provider(owner, 'Local', 'chat', 'http://localhost/v1', '', provider_id=pid, timeout_seconds=None)
    assert (await service.get_provider(owner, pid))['timeout_seconds'] is None
    assert provider_timeout(await service.get_provider(owner, pid)) == 60
    for bad in (9, 1801, '60', True):
        with pytest.raises(ValueError, match='timeout'):
            await service.save_provider(owner, 'Local', 'chat', 'http://localhost/v1', '', provider_id=pid, timeout_seconds=bad)


def test_migration_032_upgrades_98_default_instructions_only(tmp_path):
    from pathlib import Path
    from dirigentenstab.service import DEFAULT_INSTRUCTIONS, GLOBAL_ADMIN_INSTRUCTIONS
    master = tmp_path / 'master'
    master.write_bytes(Fernet.generate_key())
    path = tmp_path / 'state98.db'
    store = Store(str(path), str(master))
    old_98 = store.all('SELECT 1')  # ensure migrated first
    assert old_98 is not None
    # Load the exact #98 default from migration 032 test fixtures by downgrading to 31.
    store.execute('ALTER TABLE providers DROP COLUMN timeout_seconds')
    store.execute('ALTER TABLE skills DROP COLUMN builtin')
    store.execute('DROP TABLE conversation_context_cache')
    store.execute('ALTER TABLE agents DROP COLUMN max_output_tokens')
    store.execute('PRAGMA user_version=31')
    shipped_022 = (Path(__file__).parent.parent / 'dirigentenstab' / 'migrations' / '022.sql').read_text().split("SET instructions='", 1)[1].split("' WHERE instructions='Manage this domain safely.", 1)[0].replace("''", "'")
    shipped_98 = shipped_022.replace(
        '- Check current VM state before any lifecycle change and again afterwards.\n',
        '- Check current VM state before any lifecycle change and again afterwards.\n'
        '- When creating a VM, always give it a meaningful hostname-style `name` and a human-readable `displayname` alias describing its purpose. Use what the owner supplied, otherwise make one up.\n',
    )
    shipped_98_admin = 'Manage CloudStack globally using your own native root administrator identity.\n\n' + shipped_98
    for aid, instr in (('a98', shipped_98), ('g98', shipped_98_admin), ('custom', shipped_98 + 'Custom.')):
        store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,model,instructions) '
                      'VALUES(?,?,?,?,?,?,?,?)', (aid, aid, 'd-' + aid, 'acc', 'u', store.seal({}), 'm', instr))
    reopened = Store(str(path), str(master))
    rows = {r['id']: r['instructions'] for r in reopened.all('SELECT id,instructions FROM agents')}
    assert rows['a98'] == DEFAULT_INSTRUCTIONS
    assert rows['g98'] == GLOBAL_ADMIN_INSTRUCTIONS
    assert rows['custom'] == shipped_98 + 'Custom.'

from types import SimpleNamespace

import pytest

from dirigentenstab.cloud import Cloud, CloudError, redact
from dirigentenstab.diagnostics import diagnose


@pytest.mark.parametrize('name', ['estimated_tokens', 'usable_tokens'])
def test_context_token_metrics_preserve_only_nonnegative_integers(name):
    assert redact({name: 123, 'access_token': 456, name + '_secret': 789}) == {
        name: 123, 'access_token': '[redacted]', name + '_secret': '[redacted]'}
    assert redact({name: 0}) == {name: 0}
    for value in ('private-token', -1, 1.5, True, None):
        assert redact({name: value}) == {name: '[redacted]'}


@pytest.mark.parametrize('body', ['command', 'wrapped'])
@pytest.mark.parametrize('status', [200, 431])
async def test_native_disk_rejection_reaches_agent_with_redacted_bounded_details(cloudstack, body, status):
    reason = 'rootdisksize override (20 GB) is smaller than template size (25 GB)'
    credentials = cloudstack.credentials
    details = {'errorcode': 431, 'cserrorcode': 4350,
               'errortext': reason + ' ' + ' '.join(credentials.values()) + ' tiny-userdata ' + 'x' * 600}
    cloudstack.answer = lambda values: (status, {'deployvirtualmachineresponse': details} if body == 'command'
                                        else {'errorresponse': details, 'other': 'metadata'})
    with pytest.raises(CloudError) as failure:
        await Cloud(cloudstack.settings, credentials).raw('deployVirtualMachine', {'userdata': 'tiny-userdata'})
    assert failure.value.rejected
    assert len(failure.value.public_detail) <= 400
    error = diagnose(failure.value, operation_id='deployment', tool='execute_api')
    assert reason in str(error)
    assert all(secret not in str(error) for secret in [*credentials.values(), 'tiny-userdata'])


async def test_native_failed_job_exposes_reason_without_making_dispatch_safe_to_repeat():
    class Failed(Cloud):
        async def catalogue(self):
            return {}

        async def raw(self, command, params=None):
            if command == 'deployVirtualMachine':
                return {'jobid': 'submitted-job'}
            return {'jobstatus': 2, 'jobresult': {'errorcode': 530,
                    'errortext': 'No destination found synthetic-native-secret short'}}

    cloud = Failed(SimpleNamespace(), {'apikey': 'synthetic-native-key', 'secretkey': 'synthetic-native-secret'})
    with pytest.raises(CloudError) as failure:
        await cloud.execute('deployVirtualMachine', {'userdata': 'short'})
    assert not failure.value.rejected
    error = diagnose(failure.value, operation_id='deployment', tool='execute_api')
    assert 'No destination found' in str(error) and 'submitted-job' in str(error)
    assert 'synthetic-native-secret' not in str(error) and 'short' not in str(error)


class Native(Cloud):
    def __init__(self, allowed, *, advertised=None, discovery_error=None):
        super().__init__(SimpleNamespace(), {'apikey': 'synthetic-native-key', 'secretkey': 'synthetic-native-secret'})
        self.allowed = set(allowed)
        self.advertised = advertised
        self.discovery_error = discovery_error
        self.calls = []
        self.identities = []
        self.disabled = False

    async def raw(self, command, params=None):
        self.calls.append((command, params))
        self.identities.append(dict(self.credentials))
        if self.disabled:
            raise CloudError('CloudStack error 401: API key revoked', rejected=True)
        if command == 'listApis':
            if self.discovery_error:
                raise self.discovery_error
            return {'api': [{'name': name, 'params': [{'name': 'id', 'type': 'string'}]}
                            for name in sorted(self.allowed if self.advertised is None else self.advertised)]}
        if command not in self.allowed:
            raise CloudError('CloudStack error 403: API key permission denied', rejected=True)
        return {'success': True}


async def test_native_grant_dispatches_even_when_api_metadata_stays_absent():
    cloud = Native({'listDomains'}, advertised={'listDomains'})
    assert 'newNativeVmOperation' not in await cloud.catalogue()
    cloud.allowed.add('newNativeVmOperation')
    assert await cloud.execute('newNativeVmOperation', {'id': 'owned-vm'}) == {'success': True}
    assert sum(command == 'newNativeVmOperation' for command, _ in cloud.calls) == 1
    assert all(identity == cloud.credentials for identity in cloud.identities)


async def test_native_revocation_rejects_cached_api_without_dispatch_retry():
    cloud = Native({'destroyVirtualMachine'})
    await cloud.catalogue()
    cloud.allowed.remove('destroyVirtualMachine')
    with pytest.raises(CloudError, match='403') as failure:
        await cloud.execute('destroyVirtualMachine', {'id': 'owned-vm'})
    assert failure.value.rejected
    assert sum(command == 'destroyVirtualMachine' for command, _ in cloud.calls) == 1
    assert all(identity == cloud.credentials for identity in cloud.identities)
    assert 'destroyVirtualMachine' not in await cloud.catalogue(refresh=True)


async def test_explicit_catalogue_refresh_tracks_current_native_key_permissions():
    cloud = Native({'listDomains'})
    assert set(await cloud.catalogue()) == {'listDomains'}
    cloud.allowed = {'listVirtualMachines'}
    assert set(await cloud.catalogue(refresh=True)) == {'listVirtualMachines'}


async def test_unknown_api_is_decided_by_native_cloudstack_without_retry():
    cloud = Native({'listDomains'})
    with pytest.raises(CloudError, match='403') as failure:
        await cloud.execute('unavailableNativeApi', {})
    assert failure.value.rejected
    assert [command for command, _ in cloud.calls] == ['listApis', 'unavailableNativeApi']
    assert all(identity == cloud.credentials for identity in cloud.identities)


async def test_native_api_remains_callable_when_list_apis_is_not_permitted():
    cloud = Native({'createServiceOffering'}, discovery_error=CloudError('listApis denied: 403', rejected=True))
    assert await cloud.execute('createServiceOffering', {'name': 'Native offering'}) == {'success': True}
    assert [command for command, _ in cloud.calls] == ['listApis', 'createServiceOffering']
    assert all(identity == cloud.credentials for identity in cloud.identities)


async def test_disabled_native_key_is_never_replaced_with_other_credentials():
    cloud = Native({'listDomains'})
    await cloud.catalogue()
    cloud.calls.clear()
    cloud.disabled = True
    with pytest.raises(CloudError, match='401') as failure:
        await cloud.execute('listDomains', {})
    assert failure.value.rejected
    assert [command for command, _ in cloud.calls] == ['listDomains']
    assert all(identity == cloud.credentials for identity in cloud.identities)


@pytest.mark.parametrize('command', [
    'createServiceOffering', 'updateServiceOffering', 'createRolePermission', 'updateRolePermission',
    'addHost', 'createStoragePool', 'listUserKeys', 'registerUserKeys', 'getUserKeys',
    'getKubernetesClusterConfig', 'createConsoleEndpoint', 'updateHostPassword',
    'discoverGpuDevices', 'updateConfiguration',
])
async def test_native_grants_expose_all_api_families_using_the_same_identity(command):
    cloud = Native({command})
    assert await cloud.execute(command, {}) == {'success': True}
    assert [name for name, _ in cloud.calls] == ['listApis', command]
    assert all(identity == cloud.credentials for identity in cloud.identities)
    cloud.allowed.clear()
    with pytest.raises(CloudError, match='403'):
        await cloud.execute(command, {})
    assert sum(name == command for name, _ in cloud.calls) == 2


@pytest.mark.parametrize('params', [
    {'id': '@/etc/passwd'}, {'id': '"@/etc/passwd'}, {'id': 'safe\x00unsafe'},
    {'id': ['owned-vm']}, {'id': {'nested': 'value'}}, {'id': None}, {'invalid;parameter': 'value'},
])
async def test_native_authorization_keeps_transport_input_guards(params):
    cloud = Native({'newNativeVmOperation'})
    with pytest.raises(ValueError):
        await cloud.execute('newNativeVmOperation', params)
    assert all(command != 'newNativeVmOperation' for command, _ in cloud.calls)


@pytest.mark.parametrize('value', ['file:/storage/native', 'host:/storage/native', 'dir:/storage/native',
                                  'sharedmountpoint:/storage/native', 'remote:https://storage.example'])
async def test_native_cloudstack_decides_path_and_backend_parameters(value):
    cloud = Native({'createStoragePool'})
    assert await cloud.execute('createStoragePool', {'id': value}) == {'success': True}
    assert cloud.calls[-1] == ('createStoragePool', {'id': value})


@pytest.mark.parametrize('parameter', ['apikey', 'secretkey', 'signature', 'sessionkey', 'signatureversion', 'expires'])
async def test_raw_api_parameters_cannot_switch_the_signing_identity(parameter):
    cloud = Cloud(SimpleNamespace(), {'apikey': 'own-native-key', 'secretkey': 'own-native-secret'})
    with pytest.raises(ValueError):
        await cloud.raw('listDomains', {parameter: 'different-caller'})


@pytest.mark.parametrize('prefix', ['@', '"@'])
async def test_file_reference_is_never_sent(cloudstack, tmp_path, prefix):
    private = tmp_path / 'private-input'
    private.write_text('synthetic-private-file-content')
    with pytest.raises(ValueError):
        await Cloud(cloudstack.settings, cloudstack.credentials).raw('createStoragePool', {'url': prefix + str(private)})
    assert not cloudstack.requests


async def test_native_authorization_never_interprets_model_command_as_shell():
    cloud = Native({'listDomains'})
    with pytest.raises(ValueError):
        await cloud.execute('listDomains;cat /etc/passwd', {})
    assert cloud.calls == []


async def test_service_discovers_and_describes_full_native_offering_metadata():
    from dirigentenstab.service import Service

    metadata = {name: {'name': name, 'description': 'Native compute offering',
                       'params': [{'name': parameter, 'type': 'string'} for parameter in
                                  ('name', 'domainid', 'details', 'hostid', 'extraconfig')],
                       'response': [{'name': 'serviceoffering', 'type': 'object'}]}
                for name in ('createServiceOffering', 'updateServiceOffering')}

    async def agent(agent_id):
        return {'id': agent_id, 'domain_id': 'authorized-domain'}

    class Reader:
        async def catalogue(self, *, refresh=False):
            assert refresh
            return metadata

    async def cloud_client(record):
        assert record == {'id': 'agent', 'domain_id': 'authorized-domain'}
        return Reader()

    service = SimpleNamespace(agent=agent, cloud_client=cloud_client)
    matches = await Service.search_api(service, 'agent', 'offering')
    assert {item['name'] for item in matches} == set(metadata)
    for name, api in metadata.items():
        described = await Service.describe_api(service, 'agent', name)
        assert described['params'] == api['params'] and described['response'] == api['response']


async def test_failed_native_job_explains_permission_denial_without_exposing_key_material():
    class FailedJob(Native):
        async def raw(self, command, params=None):
            if command == 'destroyVirtualMachine':
                return {'jobid': 'owned-job'}
            if command == 'queryAsyncJobResult':
                return {'jobstatus': 2, 'jobresult': {'errorcode': 530, 'errortext':
                    'Account does not have permission for expunging. synthetic-native-key synthetic-native-secret'}}
            return await super().raw(command, params)
    cloud = FailedJob({'destroyVirtualMachine'})
    with pytest.raises(CloudError, match='permission for expunging') as failure:
        await cloud.execute('destroyVirtualMachine', {'id': 'owned-vm'})
    assert '530' in str(failure.value) and 'owned-job' in str(failure.value)
    assert all(secret not in str(failure.value) for secret in cloud.credentials.values())
    assert not failure.value.rejected  # A failed async job can still leave resources requiring reconciliation.


async def test_native_account_permission_denial_is_definitively_rejected_and_sanitized(cloudstack):
    cloudstack.answer = lambda values: (531, {'errorresponse': {
        'errorcode': 531, 'errortext': 'Caller does not have permission to operate with provided resource. unit-secret-key'}})
    with pytest.raises(CloudError, match='531') as failure:
        await Cloud(cloudstack.settings, cloudstack.credentials).raw('destroyVirtualMachine', {'id': 'unrelated-vm'})
    assert failure.value.rejected
    assert 'unit-secret-key' not in str(failure.value)


NATIVE_CREATION_REQUESTS = [
    ('createTemplate', {'name': 'Caller chosen public image', 'displaytext': 'Public image',
                        'ispublic': True, 'isfeatured': True, 'volumeid': 'native-source-volume',
                        'ostypeid': 'native-os'}),
    ('deployVirtualMachine', {'name': 'caller-vm-name', 'displayname': 'Caller VM',
                             'templateid': 'enrolled-template', 'serviceofferingid': 'native-offering',
                             'zoneid': 'native-zone', 'userdata': 'Y3VzdG9tLWNsb3VkLWluaXQ=',
                             'securitygroupnames': 'custom-group'}),
]


@pytest.mark.parametrize('command,params', NATIVE_CREATION_REQUESTS)
@pytest.mark.parametrize('denied', [False, True])
async def test_generic_service_creation_preserves_native_request_and_identity(monkeypatch, command, params, denied):
    from dirigentenstab import service as service_module

    record = {'id': 'agent', 'domain_id': 'owned-domain', 'credentials': b'encrypted-own-pair'}
    calls, audits, lookups = [], [], []
    failure = CloudError('CloudStack error 403: native account permission denied', rejected=True)

    class OwnCloud:
        credentials = {'apikey': 'own-account-api', 'secretkey': 'own-account-secret'}

        async def execute(self, api, arguments):
            calls.append((api, arguments, dict(self.credentials)))
            if denied:
                raise failure
            return {'success': True}

    cloud = OwnCloud()

    async def agent(agent_id):
        assert agent_id == record['id']
        return record

    async def cloud_client(selected):
        assert selected is record
        return cloud

    async def forbidden(*args, **kwargs):
        pytest.fail('Generic native calls must not enter managed or privileged helpers')

    def lookup(sql, args=()):
        lookups.append((sql, args))
        return {'id': 'enrolled-template', 'guest_admin': 1}

    store = SimpleNamespace(one=lookup, audit=lambda *args, **kwargs: audits.append((args, kwargs)))
    service = SimpleNamespace(agent=agent, cloud_client=cloud_client, store=store,
                              settings=SimpleNamespace(max_output=65536), redact=lambda value: value,
                              _deploy_managed=forbidden, _create_private_template=forbidden,
                              forget_domains=lambda: None,
                              gpu_local=False, platform_status=lambda: None)  # no watchdog: nothing refused
    monkeypatch.setattr(service_module, 'helper_call', forbidden, raising=False)
    if denied:
        with pytest.raises(CloudError, match='403') as result:
            await service_module.Service.execute(service, 'agent', command, params)
        assert result.value is failure
    else:
        assert await service_module.Service.execute(service, 'agent', command, params) == {'success': True}
    assert calls == [(command, params, cloud.credentials)]
    assert calls[0][1] is params
    assert not lookups
    assert audits == [(('agent', command), {'status': 'failed' if denied else 'ok'})]


@pytest.mark.parametrize('command,params', NATIVE_CREATION_REQUESTS)
async def test_managed_enrollment_requires_explicit_opt_in(command, params):
    from dirigentenstab.service import Service

    record, cloud, helpers = {'id': 'agent'}, object(), []

    async def agent(agent_id):
        assert agent_id == 'agent'
        return record

    async def cloud_client(selected):
        assert selected is record
        return cloud

    async def deploy(selected, selected_cloud, arguments):
        helpers.append(('deploy', selected, selected_cloud, arguments))
        return {'enrolled': 'vm'}

    async def template(selected, selected_cloud, arguments):
        helpers.append(('template', selected, selected_cloud, arguments))
        return {'enrolled': 'template'}

    service = SimpleNamespace(agent=agent, cloud_client=cloud_client, _deploy_locks={}, gpu_local=True,
                              _deploy_managed=deploy, _create_private_template=template,
                              store=SimpleNamespace(audit=lambda *args, **kwargs: None),
                              settings=SimpleNamespace(max_output=65536), redact=lambda value: value,
                              forget_domains=lambda: None)
    expected = 'vm' if command == 'deployVirtualMachine' else 'template'
    assert await Service.execute(service, 'agent', command, params, managed=True) == {'enrolled': expected}
    assert helpers == [('deploy' if expected == 'vm' else 'template', record, cloud, params)]


async def test_local_upload_parameter_cannot_read_host_files(cloudstack, tmp_path):
    private = tmp_path / 'private-upload'
    private.write_text('synthetic-private-file')
    with pytest.raises(ValueError, match='file uploads'):
        await Cloud(cloudstack.settings, cloudstack.credentials).raw('getUploadParamsForTemplate', {'filepath': str(private)})
    assert not cloudstack.requests


async def test_signed_unknown_api_works_when_discovery_is_denied(cloudstack):
    denied = False

    def answer(values):
        if values['command'] == 'listApis' or denied:
            return 403, {'errorresponse': {'errorcode': 403, 'cserrorcode': 4350, 'errortext': 'Native account denied this API'}}
        return 200, {'futurenativeoperationresponse': {'success': True, 'name': values['name'], 'path': values['path']}}
    cloudstack.answer = answer
    cloud = Cloud(cloudstack.settings, cloudstack.credentials)
    params = {'name': 'literal $(echo never-executed); value', 'path': 'host:/native/pool'}
    assert await cloud.execute('futureNativeOperation', params) == {'success': True, **params}
    denied = True
    with pytest.raises(CloudError, match='403') as failure:
        await cloud.execute('futureNativeOperation', params)
    assert failure.value.rejected
    assert [request.values['command'] for request in cloudstack.requests] == [
        'listApis', 'futureNativeOperation', 'listApis', 'futureNativeOperation']


async def test_agent_context_discovery_is_informational_for_native_execution():
    from dirigentenstab.service import Service

    record = {'id': 'agent', 'name': 'Agent', 'domain_id': 'owned-domain', 'escalation_requests_enabled': 1}
    cloud = Native({'createServiceOffering'}, discovery_error=CloudError('Discovery denied', rejected=True))
    service = Service(SimpleNamespace(all=lambda *args: [], audit=lambda *args, **kwargs: None),
                      SimpleNamespace(max_output=65536))

    async def agent(agent_id):
        assert agent_id == record['id']
        return record

    async def cloud_client(selected):
        assert selected is record
        return cloud

    async def assets(agent_id):
        return []

    async def chain(selected):
        assert selected is record
        return [selected]

    service.agent, service.cloud_client, service.guest_assets = agent, cloud_client, assets
    service.agent_chain = chain
    context = await service.context(record)
    assert context['available_api_count'] == 0
    assert 'available_api_names' not in context
    assert context['cloudstack']['domain_id'] == record['domain_id']
    assert await service.execute('agent', 'createServiceOffering', {'name': 'Allowed offering'}) == {'success': True}
    assert all(identity == cloud.credentials for identity in cloud.identities)


async def test_native_poll_denial_cannot_turn_a_submitted_job_into_a_safe_retry():
    class Pending(Native):
        async def raw(self, command, params=None):
            if command in {'deployVirtualMachine', 'queryAsyncJobResult'}:
                self.calls.append((command, params))
                self.identities.append(dict(self.credentials))
                if command == 'deployVirtualMachine':
                    return {'jobid': 'submitted-job'}
                raise CloudError('CloudStack error 403: polling denied', rejected=True)
            return await super().raw(command, params)

    cloud = Pending({'deployVirtualMachine'})
    with pytest.raises(CloudError, match='submitted-job') as failure:
        await cloud.execute('deployVirtualMachine', {'id': 'owned-vm'})
    assert not failure.value.rejected
    assert sum(name == 'deployVirtualMachine' for name, _ in cloud.calls) == 1
    assert all(identity == cloud.credentials for identity in cloud.identities)

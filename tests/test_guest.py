import asyncio
import json
import os
from types import SimpleNamespace

import asyncssh
import pytest
from cryptography.fernet import Fernet

from dirigentenstab.guest import Guest
from dirigentenstab import guest as guest_module
from dirigentenstab.store import Store


@pytest.fixture
def guest(tmp_path):
    key = tmp_path / 'master'
    key.write_bytes(Fernet.generate_key())
    store = Store(str(tmp_path / 'state.db'), str(key))
    store.execute('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) '
                  'VALUES(?,?,?,?,?,?)', ('agent', 'Agent', 'domain', 'account', 'user',
                                           store.seal({})))

    class Service:
        settings = SimpleNamespace(workspace=str(tmp_path / 'transfers'), max_output=64,
                                   ssh_networks='10.50.0.0/24')

        def __init__(self):
            self.store = store
            self.vm = {'id': 'vm', 'state': 'Running', 'nic': [{'isdefault': True, 'ipaddress': '10.50.0.2'}]}

        async def execute(self, agent_id, command, params):
            assert agent_id == 'agent' and command == 'listVirtualMachines'
            return {'virtualmachine': [self.vm]} if params['id'] == 'vm' else {}

        async def agent(self, agent_id):
            assert agent_id == 'agent'
            return {'id': 'agent'}

        def redact(self, result):
            return result

        async def expand_secrets(self, agent_id, text, vm_id=None):
            if '{{secret:' not in text:
                return text
            if '{{secret:GH_TOKEN}}' not in text:
                raise PermissionError('Secret is unknown or not granted to this agent')
            return text.replace('{{secret:GH_TOKEN}}', 'ghp_value')

    return Guest(Service())


def save_access(guest, record):
    """Saves a prepared identity for the VM 'vm', as a deployment does."""
    guest.service.store.execute(
        'INSERT INTO vm_access(vm_id,owner_agent,username,private_key,host_key,port) VALUES(?,?,?,?,?,?)',
        ('vm', 'agent', record['username'], record['private_key'], record['host_key'], record['port']))


async def test_managed_config_unique_nonroot_credentials_and_hostkey_pin(guest):
    config, record = await guest.prepare_vm_config('agent')
    second_config, second = await guest.prepare_vm_config('agent')
    cloudinit = json.loads(config.split('\n', 1)[1])
    assert cloudinit['users'][0]['name'] == 'dirigent'
    assert not cloudinit['ssh_pwauth'] and cloudinit['disable_root']
    assert cloudinit['users'][0]['sudo'] == ['ALL=(ALL) NOPASSWD:ALL']
    assert record['private_key'] != second['private_key']
    assert record['host_key'] != second['host_key'] and config != second_config
    assert record['private_key'].startswith(b'gAAAA')
    save_access(guest, record)
    address, found = await guest._target('agent', 'vm')
    assert address == '10.50.0.2' and found['host_key'] == record['host_key']
    with pytest.raises(PermissionError, match='not accessible'):
        await guest.run_vm_command('agent', 'other-domain-vm', 'id')
    guest.service.vm['nic'][0]['ipaddress'] = '127.0.0.1'
    with pytest.raises(PermissionError, match='outside approved'):
        await guest._target('agent', 'vm')


async def test_backend_workspace_setup_only_initializes_the_new_guest_data_disk(guest):
    text, _ = await guest.prepare_vm_config('agent', workspace_disk=True)
    config = json.loads(text.split('\n', 1)[1])
    assert config['disk_setup'] == {'/dev/vdb': {'table_type': 'gpt', 'layout': True, 'overwrite': False}}
    assert config['fs_setup'][0]['device'] == '/dev/vdb1'
    assert not config['fs_setup'][0]['overwrite']
    assert config['mounts'] == [['LABEL=workspace', '/home/dirigent/workspace', 'ext4', 'defaults,nofail', '0', '2']]
    assert config['runcmd'] == [['chown', 'dirigent:dirigent', '/home/dirigent/workspace']]
    assert config['users'][0]['sudo'] == ['ALL=(ALL) NOPASSWD:ALL']


async def test_missing_hostkey_fails_closed_and_paths_never_escape_workspace(guest, tmp_path):
    _, record = await guest.prepare_vm_config('agent')
    save_access(guest, {**record, 'host_key': None})
    with pytest.raises(ValueError, match='trusted host key'):
        await guest.run_vm_command('agent', 'vm', 'id')
    for path in ('/etc/passwd', '../private', 'a/b', '..', 'a\\b'):
        with pytest.raises(ValueError, match='filename'):
            await guest.transfer_vm_file('agent', 'vm', path, '/tmp/file', 'upload')
    with pytest.raises(ValueError, match='Direction'):
        await guest.transfer_vm_file('agent', 'vm', 'file', '/tmp/file', 'sideways')
    workspace = guest._workspace('agent')
    os.symlink(tmp_path / 'outside', workspace / 'file')
    with pytest.raises(OSError):
        os.open(workspace / 'file', os.O_RDONLY | os.O_NOFOLLOW)


async def test_real_asyncssh_client_pins_host_key_and_bounds_output(guest, monkeypatch):
    client_key = asyncssh.generate_private_key('ssh-ed25519')
    host_key = asyncssh.generate_private_key('ssh-ed25519')

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return username == 'dirigent' and key == client_key.convert_to_public()

    async def process_handler(process):
        if process.command == 'failing-test':
            process.stderr.write('assert 1 == 2\n')
            process.exit(1)
        elif process.command == 'many-output':
            process.stdout.write('first line\n' + 'x' * 100_000 + '\nlast line: boom\n')
            process.stderr.write('warn\n')
            process.exit(3)
        elif process.command == 'slow':
            await asyncio.sleep(2)
            process.exit(0)
        else:
            process.stdout.write('python result: 42\n')
            process.exit(0)

    async with asyncssh.create_server(Server, '127.0.0.1', 0, server_host_keys=[host_key],
                                     process_factory=process_handler) as server:
        record = {'username': 'dirigent', 'private_key': guest.service.store.seal(client_key.export_private_key().decode()),
                  'host_key': host_key.export_public_key().decode(), 'port': server.get_port()}

        async def target(*args):
            return '127.0.0.1', record

        monkeypatch.setattr(guest, '_target', target)
        result = await guest.run_vm_command('agent', 'vm', 'python-program')
        assert result['exit_code'] == 0 and result['stdout'] == 'python result: 42\n'
        result = await guest.run_vm_command('agent', 'vm', 'failing-test')
        assert result['exit_code'] == 1 and result['stderr'] == 'assert 1 == 2\n'
        result = await guest.run_vm_command('agent', 'vm', 'many-output')
        # The command finishes: real exit code, both ends of the output, the cut explained.
        assert result['exit_code'] == 3 and result['error'] is None and result['stderr'] == 'warn\n'
        assert result['stdout'].startswith('first line\n') and result['stdout'].endswith('\nlast line: boom\n')
        assert 'bytes cut from the middle' in result['stdout'] and len(result['stdout']) < 33 * 1024
        result = await guest.run_vm_command('agent', 'vm', 'slow', timeout=1)
        assert result['timeout']
        record['host_key'] = asyncssh.generate_private_key('ssh-ed25519').export_public_key().decode()
        result = await guest.run_vm_command('agent', 'vm', 'python-program')
        assert result['exit_code'] is None and result['error']


async def test_real_sftp_roundtrip_rejects_symlinks_and_preserves_file_on_oversize(guest, tmp_path, monkeypatch):
    host_key = asyncssh.generate_private_key('ssh-ed25519')
    remote_root = tmp_path / 'guest-files'
    remote_root.mkdir()

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return False

    async with asyncssh.create_server(Server, '127.0.0.1', 0, server_host_keys=[host_key],
                                     sftp_factory=lambda channel: asyncssh.SFTPServer(channel, chroot=str(remote_root))
                                     ) as server:
        _, record = await guest.prepare_vm_config('agent')
        record.update(host_key=host_key.export_public_key().decode(), port=server.get_port())

        async def target(*args):
            return '127.0.0.1', record

        monkeypatch.setattr(guest, '_target', target)
        workspace = guest._workspace('agent')
        (workspace / 'example.py').write_text('print(6 * 7)\n')
        uploaded = await guest.transfer_vm_file('agent', 'vm', 'example.py', '/example.py', 'upload')
        assert uploaded['bytes'] == 13
        downloaded = await guest.transfer_vm_file('agent', 'vm', '/example.py', 'retrieved.py', 'download')
        assert downloaded['bytes'] == 13
        assert (workspace / 'retrieved.py').read_bytes() == (workspace / 'example.py').read_bytes()
        os.symlink(tmp_path / 'state.db', workspace / 'database-link')
        with pytest.raises(ValueError, match='Guest transfer failed'):
            await guest.transfer_vm_file('agent', 'vm', 'database-link', '/leaked.db', 'upload')
        assert not (remote_root / 'leaked.db').exists()
        os.mkfifo(workspace / 'pipe')
        with pytest.raises(ValueError, match='regular file'):
            await asyncio.wait_for(guest.transfer_vm_file('agent', 'vm', 'pipe', '/pipe', 'upload'), timeout=1)
        monkeypatch.setattr(guest_module, 'MAX_FILE', 8)
        with pytest.raises(ValueError, match='transfer limit'):
            await guest.transfer_vm_file('agent', 'vm', '/example.py', 'retrieved.py', 'download')
        assert (workspace / 'retrieved.py').read_text() == 'print(6 * 7)\n'
        assert not list(workspace.glob('.download-*'))


async def test_approved_large_asset_uses_pinned_sftp_without_raising_workspace_limit(guest, tmp_path, monkeypatch):
    import hashlib
    from scripts.stage_guest_asset import stage
    assets = tmp_path / 'approved'
    source = tmp_path / 'operator-bundle'
    source.write_bytes(b'synthetic-driver-fixture\n' * 400000)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    stage(assets, source, 'driver', 'Guest driver', 'agent', digest)
    guest.service.settings.guest_assets = str(assets)
    assert await guest.approved_assets('unrelated-agent') == []
    host = asyncssh.generate_private_key('ssh-ed25519')
    root = tmp_path / 'remote'
    root.mkdir()
    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return False
    async with asyncssh.create_server(Server, '127.0.0.1', 0, server_host_keys=[host],
            sftp_factory=lambda channel: asyncssh.SFTPServer(channel, chroot=str(root))) as server:
        _, record = await guest.prepare_vm_config('agent')
        record.update(host_key=host.export_public_key().decode(), port=server.get_port())
        async def target(*args):
            return '127.0.0.1', record
        monkeypatch.setattr(guest, '_target', target)
        (guest._workspace('agent') / 'too-large').write_bytes(source.read_bytes())
        with pytest.raises(ValueError, match='8 MiB'):
            await guest.transfer_vm_file('agent', 'vm', 'too-large', '/ordinary', 'upload')
        result = await guest.transfer_vm_file('agent', 'vm', 'asset:driver', '/approved.run', 'upload')
        assert result['bytes'] > 8 * 1024 * 1024 and result['sha256'] == digest
        assert hashlib.sha256((root / 'approved.run').read_bytes()).hexdigest() == digest
        with pytest.raises(PermissionError, match='not approved'):
            await guest.transfer_vm_file('unrelated-agent', 'vm', 'asset:driver', '/denied', 'upload')
        asset_file = assets / (digest + '.bin')
        asset_file.chmod(0o644)
        asset_file.write_bytes(b'tampered')
        with pytest.raises(PermissionError, match='integrity'):
            await guest.transfer_vm_file('agent', 'vm', 'asset:driver', '/tampered', 'upload')
        assert not (root / 'tampered').exists()
        assets.chmod(0o755)


async def test_guest_admin_is_the_default_for_new_managed_guests(guest):
    plain, _ = await guest.prepare_vm_config('agent')
    approved, _ = await guest.prepare_vm_config('agent', guest_admin=True)
    assert json.loads(plain.split('\n', 1)[1])['users'][0]['sudo'] == ['ALL=(ALL) NOPASSWD:ALL']
    configured = json.loads(approved.split('\n', 1)[1])
    assert configured['users'][0]['sudo'] == ['ALL=(ALL) NOPASSWD:ALL']
    assert configured['users'][0]['name'] != 'root' and configured['disable_root']


async def test_new_guest_enrollment_adds_central_owner_public_key_without_private_key(guest):
    owner = asyncssh.generate_private_key('ssh-ed25519')
    public = owner.export_public_key().decode().strip()
    guest.service.store.execute("INSERT INTO platform_settings VALUES('owner_ssh_public_key',?)", (public,))
    config, _ = await guest.prepare_vm_config('agent')
    user = json.loads(config.split('\n', 1)[1])['users'][0]
    assert public in user['ssh_authorized_keys'] and len(user['ssh_authorized_keys']) == 2
    assert user['sudo'] == ['ALL=(ALL) NOPASSWD:ALL']
    assert owner.export_private_key().decode() not in config


async def test_ancestor_guest_access_uses_the_acting_native_identity_and_existing_host_pin(guest):
    _, record = await guest.prepare_vm_config('agent')
    save_access(guest, record)
    actors = []
    async def execute(agent_id, command, params):
        actors.append(agent_id)
        assert command == 'listVirtualMachines' and params == {'id': 'vm'}
        return {'virtualmachine': [guest.service.vm]} if agent_id == 'parent' else {}
    guest.service.execute = execute
    address, saved = await guest._target('parent', 'vm')
    assert address == '10.50.0.2' and saved['owner_agent'] == 'agent' and saved['host_key'] == record['host_key']
    with pytest.raises(PermissionError, match='not accessible'):
        await guest._target('sibling', 'vm')
    assert actors == ['parent', 'sibling']


async def test_secret_env_and_file_travel_over_stdin_never_the_command_line(guest, monkeypatch):
    client_key = asyncssh.generate_private_key('ssh-ed25519')
    host_key = asyncssh.generate_private_key('ssh-ed25519')
    seen = []

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return key == client_key.convert_to_public()

    async def process_handler(process):
        seen.append((process.command, await process.stdin.read()))
        process.exit(0)

    async with asyncssh.create_server(Server, '127.0.0.1', 0, server_host_keys=[host_key],
                                     process_factory=process_handler) as server:
        record = {'username': 'dirigent', 'private_key': guest.service.store.seal(client_key.export_private_key().decode()),
                  'host_key': host_key.export_public_key().decode(), 'port': server.get_port()}

        async def target(*args):
            return '127.0.0.1', record

        monkeypatch.setattr(guest, '_target', target)
        await guest.run_vm_command('agent', 'vm', 'gh auth status', env={'GH_TOKEN': '{{secret:GH_TOKEN}}'})
        command, stdin = seen[-1]
        assert 'ghp_value' not in command and 'GH_TOKEN' not in command
        assert stdin == 'export GH_TOKEN=ghp_value\ngh auth status'
        await guest.write_vm_secret_file('agent', 'vm', '~/.config/gh/hosts.yml',
                                         'github.com:\n  oauth_token: {{secret:GH_TOKEN}}\n')
        command, stdin = seen[-1]
        assert 'ghp_value' not in command and 'chmod 600' in command and 'umask 077' in command
        assert stdin == 'github.com:\n  oauth_token: ghp_value\n'
        count = len(seen)
        with pytest.raises(PermissionError, match='not granted'):
            await guest.run_vm_command('agent', 'vm', 'id', env={'X': '{{secret:OTHER}}'})
        with pytest.raises(PermissionError, match='not granted'):
            await guest.write_vm_secret_file('agent', 'vm', '/tmp/x', '{{secret:OTHER}}')
        with pytest.raises(ValueError, match='env must'):
            await guest.run_vm_command('agent', 'vm', 'id', env={'bad-name': 'x'})
        with pytest.raises(ValueError, match='env must'):
            await guest.run_vm_command('agent', 'vm', 'id', env={'X': 'a\x00b'})
        with pytest.raises(ValueError, match='env must'):
            await guest.run_vm_command('agent', 'vm', 'id', env={'X': 'a' * 65537})
        with pytest.raises(ValueError, match='Path must'):
            await guest.write_vm_secret_file('agent', 'vm', 'relative/path', 'x')
        assert len(seen) == count
        assert 'mktemp' in seen[-1][0] and 'mv -f' in seen[-1][0]
        assert 'bash -c' in seen[-2][0] and 'sh -c' in seen[-2][0]


async def test_unauthorized_vm_never_expands_secrets(guest, monkeypatch):
    expanded = []

    async def expand(agent_id, text, vm_id=None):
        expanded.append((agent_id, vm_id, text))
        return text

    monkeypatch.setattr(guest.service, 'expand_secrets', expand)
    with pytest.raises(PermissionError, match='not accessible'):
        await guest.run_vm_command('agent', 'other-vm', 'id', env={'K': '{{mcp_key}}'})
    with pytest.raises(PermissionError, match='not accessible'):
        await guest.write_vm_secret_file('agent', 'other-vm', '/tmp/k', '{{mcp_key}}')
    assert expanded == []


async def test_queued_secret_write_revalidates_target_inside_slot_and_rejects_directories(guest, tmp_path, monkeypatch):
    allowed = True
    ssh_calls = []

    async def target(agent_id, vm_id):
        if not allowed:
            raise PermissionError('revoked while queued')
        return '127.0.0.1', {'username': 'dirigent', 'private_key': b'', 'host_key': '', 'port': 22}

    def conn(address, record):
        ssh_calls.append(address)
        raise OSError('should not connect')

    monkeypatch.setattr(guest, '_target', target)
    monkeypatch.setattr(guest, '_connection', conn)
    guest.slots = asyncio.Semaphore(1)
    async with guest.slots:
        queued = asyncio.create_task(guest.write_vm_secret_file('agent', 'vm', '/tmp/s', '{{secret:GH_TOKEN}}'))
        await asyncio.sleep(0)
        allowed = False
    with pytest.raises(PermissionError, match='revoked while queued'):
        await queued
    assert ssh_calls == []


async def test_secret_write_script_rejects_existing_directory(guest, tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    target_dir = tmp_path / 'existing-dir'
    target_dir.mkdir()

    class FakeStream:
        def __init__(self, data=b''):
            self.data = data

        async def read(self, n):
            chunk, self.data = self.data[:n], self.data[n:]
            return chunk

    class FakeStdin:
        def __init__(self):
            self.buf = bytearray()

        def write(self, data):
            self.buf.extend(data)

        def write_eof(self):
            pass

    @asynccontextmanager
    async def fake_conn(address, access):
        class Conn:
            @asynccontextmanager
            async def create_process(self, command, encoding=None):
                proc = await asyncio.create_subprocess_exec(
                    'sh', '-c', command, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                fake_in = FakeStdin()
                fake_out, fake_err = FakeStream(), FakeStream()

                class Proc:
                    stdin, stdout, stderr, exit_status = fake_in, fake_out, fake_err, None

                    async def wait_closed(self):
                        out, err = await proc.communicate(bytes(fake_in.buf))
                        fake_out.data, fake_err.data = out, err
                        self.exit_status = proc.returncode

                    def terminate(self):
                        proc.terminate()

                    def close(self):
                        pass

                yield Proc()

        yield Conn()

    monkeypatch.setattr(guest, '_target', lambda agent_id, vm_id: asyncio.sleep(0, result=('127.0.0.1', {})))
    monkeypatch.setattr(guest, '_connection', fake_conn)
    result = await guest.write_vm_secret_file('agent', 'vm', str(target_dir), '{{secret:GH_TOKEN}}')
    assert result['exit_code'] != 0 and list(target_dir.iterdir()) == []


async def test_asset_size_limit_error_reports_asset_limit_not_8_mib(guest, tmp_path, monkeypatch):
    import hashlib
    from scripts.stage_guest_asset import stage

    assets = tmp_path / 'approved'
    source = tmp_path / 'bundle'
    source.write_bytes(b'x' * 32)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    stage(assets, source, 'driver', 'Guest driver', 'agent', digest)
    guest.service.settings.guest_assets = str(assets)
    monkeypatch.setattr(guest_module, 'MAX_ASSET', 32)
    asset_file = assets / (digest + '.bin')
    assets.chmod(0o755)
    asset_file.chmod(0o644)
    asset_file.write_bytes(b'x' * 64)

    host = asyncssh.generate_private_key('ssh-ed25519')

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return False

    async with asyncssh.create_server(Server, '127.0.0.1', 0, server_host_keys=[host],
                                      sftp_factory=lambda channel: asyncssh.SFTPServer(channel, chroot=str(tmp_path))) as server:
        _, record = await guest.prepare_vm_config('agent')
        record.update(host_key=host.export_public_key().decode(), port=server.get_port())

        async def target(*args):
            return '127.0.0.1', record

        monkeypatch.setattr(guest, '_target', target)
        with pytest.raises(ValueError, match='32 B transfer limit'):
            await guest.transfer_vm_file('agent', 'vm', 'asset:driver', '/out', 'upload')


def test_output_clip_is_bounded_utf8_safe_and_shared_between_streams():
    from dirigentenstab.cloud import redact

    def clip(stdout, stderr=b'', secrets=()):
        output = {'stdout': guest_module.Clip(), 'stderr': guest_module.Clip()}
        for name, data in (('stdout', stdout), ('stderr', stderr)):
            for start in range(0, len(data), 8192):
                output[name].feed(data[start:start + 8192])
        assert all(len(value.head) <= 12 * 1024 and len(value.tail) <= 28 * 1024 for value in output.values())
        return guest_module.clipped(output, lambda value: redact(value, secrets))

    exact = 'ä' * (16 * 1024)
    assert clip(exact.encode()) == {'stdout': exact, 'stderr': ''}
    cut = clip(('a' + '€' * 100_000).encode())['stdout']
    assert '\ufffd' not in cut
    assert '267,234 bytes cut' in cut
    both = clip(b'o' * 100_000, b'e' * 100_000)
    assert all(15 * 1024 < len(value) < 17 * 1024 for value in both.values())
    assert clip(b'o' * 100_000, b'short')['stderr'] == 'short'
    secret = 'S3CRET-' + 'k' * 60
    for position in (8192 - 30, 100_000 - 24 * 1024 - 30):  # across the head cut and the tail cut
        data = ('.' * position + secret).encode()
        text = clip(data + b'.' * (100_000 - len(data)), secrets=(secret,))['stdout']
        assert 'S3CRET' not in text and 'kkkk' not in text

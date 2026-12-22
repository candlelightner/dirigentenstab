"""Guest-only SSH; neither commands nor model paths reach a host shell."""

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import stat
from pathlib import Path

import asyncssh

from .limits import GUEST_COMMANDS_PER_SLOT, RUN_SLOTS, Slots


MAX_FILE = 8 * 1024 * 1024
MAX_ASSET = 512 * 1024 * 1024
ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,63}')
# Command output kept for the model: the beginning and the end, counted across stdout and stderr.
OUTPUT_HEAD = 8 * 1024
OUTPUT_TAIL = 24 * 1024
OUTPUT_MARGIN = 4 * 1024  # Extra bytes kept so a secret crossing a cut is still redacted as a whole.


class Clip:
    """Constant memory: only the first and last bytes of one stream, however much it prints."""

    def __init__(self):
        self.head, self.tail, self.total = bytearray(), bytearray(), 0

    def feed(self, data):
        self.total += len(data)
        self.head += data[:max(OUTPUT_HEAD + OUTPUT_MARGIN - len(self.head), 0)]
        self.tail += data
        del self.tail[:-(OUTPUT_TAIL + OUTPUT_MARGIN)]

    def text(self, share, redact):
        overlap = len(self.head) + len(self.tail) - self.total
        whole = bytes(self.head + self.tail[overlap:]) if overlap >= 0 else None

        def clean(data):
            return redact(data.decode('utf-8', errors='replace')).encode()

        if whole is not None:
            start = end = clean(whole)
            if len(start) <= share:
                return start.decode()
        else:
            start, end = clean(bytes(self.head)), clean(bytes(self.tail))
        head = share * OUTPUT_HEAD // (OUTPUT_HEAD + OUTPUT_TAIL)
        # errors='ignore' drops only the character that the cut would split.
        first = start[:head].decode(errors='ignore')
        last = end[-(share - head):].decode(errors='ignore') if share > head else ''
        cut = max(self.total - len(first.encode()) - len(last.encode()), 1)
        return (f'{first}\n[... {cut:,} bytes cut from the middle: output exceeded '
                f'{(OUTPUT_HEAD + OUTPUT_TAIL) // 1024} KiB. The command was not stopped for its output. '
                'Redirect to a file and read parts with grep, head, tail or sed -n if you need the rest ...]\n'
                f'{last}')


def clipped(output, redact):
    """Share the budget fairly: each stream gets up to half, and whatever the other leaves unused."""
    budget = OUTPUT_HEAD + OUTPUT_TAIL
    out, err = output['stdout'].total, output['stderr'].total
    err_share = min(err, max(budget // 2, budget - out))
    out_share = min(out, budget - err_share)
    return {'stdout': output['stdout'].text(out_share, redact), 'stderr': output['stderr'].text(err_share, redact)}


class Guest:
    def __init__(self, service):
        self.service = service
        self.slots = Slots(RUN_SLOTS[2] * GUEST_COMMANDS_PER_SLOT)  # the runtime follows the platform setting

    async def approved_assets(self, agent_id):
        """Operator-staged metadata only; binary contents and host paths never enter model context."""
        def read():
            directory = Path(getattr(self.service.settings, 'guest_assets', '/data/guest-assets'))
            try:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError:
                return []
            try:
                try:
                    descriptor = os.open('manifest.json', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
                except FileNotFoundError:
                    return []
                with os.fdopen(descriptor, 'r') as file:
                    data = file.read(65537)
                if len(data) > 65536:
                    raise ValueError('Approved asset catalogue exceeds its size limit')
                entries = json.loads(data)
                result = []
                for asset_id, item in entries.items():
                    if (not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', asset_id)
                            or not re.fullmatch('[0-9a-f]{64}', item['sha256'])
                            or type(item['bytes']) is not int or not 0 < item['bytes'] <= MAX_ASSET
                            or not isinstance(item['name'], str) or len(item['name']) > 128):
                        raise ValueError('Invalid approved asset catalogue')
                    if agent_id in item['agent_ids']:
                        result.append({k: item[k] for k in ('name', 'bytes', 'sha256')} | {'id': asset_id})
                return result
            finally:
                os.close(fd)
        return await asyncio.to_thread(read)

    async def _target(self, agent_id, vm_id):
        response = await self.service.execute(agent_id, 'listVirtualMachines', {'id': vm_id})
        machines = response.get('virtualmachine', [])
        vm = next((item for item in machines if item.get('id') == vm_id), None)
        if not vm:
            raise PermissionError('VM is not accessible to this agent')
        if vm.get('state', '').lower() != 'running':
            raise ValueError('VM must be running')
        record = self.service.store.one('SELECT * FROM vm_access WHERE vm_id=?', (vm_id,))
        if not record or not record['host_key']:
            raise ValueError('Managed SSH credentials and a trusted host key are required')
        if record['username'] == 'root':
            raise ValueError('Root SSH identities are forbidden')
        nics = vm.get('nic', [])
        nic = next((item for item in nics if item.get('isdefault')), nics[0] if nics else {})
        address = ipaddress.ip_address(nic.get('ipaddress', ''))
        networks = [ipaddress.ip_network(value.strip())
                    for value in self.service.settings.ssh_networks.split(',') if value.strip()]
        if (address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified
                or not any(address in network for network in networks)):
            raise PermissionError('VM address is outside approved guest networks')
        # The VM-specific host-key pin also prevents connecting to a host with a reused guest IP.
        local_routes = Path('/proc/net/fib_trie')
        try:
            local_ips = re.findall(r'\|-- ([0-9.]+)\n\s+/32 host LOCAL',
                                   await asyncio.to_thread(local_routes.read_text))
            if str(address) in local_ips:
                raise PermissionError('Host addresses cannot be guest SSH targets')
        except FileNotFoundError:
            pass
        return str(address), record

    def _connection(self, address, record):
        key = asyncssh.import_public_key(record['host_key'])
        known_hosts = ([key], [], [])
        return asyncssh.connect(
            address, port=record['port'], username=record['username'],
            client_keys=[asyncssh.import_private_key(self.service.store.open(record['private_key']))],
            known_hosts=known_hosts, config=None, agent_path=None,
            preferred_auth=['publickey'], connect_timeout=10, login_timeout=10,
        )

    async def run_vm_command(self, agent_id: str, vm_id: str, command: str, timeout: int = 120,  # noqa: ASYNC109
                             env: dict | None = None, *, _stdin: str | None = None):
        result, _ = await self._run_vm(agent_id, vm_id, command, timeout, env, stdin=_stdin)
        return result

    async def _run_vm(self, agent_id: str, vm_id: str, command: str, seconds: int = 120,
                      env: dict | None = None, *, stdin: str | None = None, expand_stdin: bool = False):
        if not isinstance(command, str) or not command.strip() or len(command) > 32768 or '\0' in command:
            raise ValueError('Command must contain 1–32768 characters without NUL')
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not 1 <= seconds <= 600:
            raise ValueError('Timeout must be between 1 and 600 seconds')
        if env:
            if (not isinstance(env, dict) or len(env) > 32 or any(
                    not isinstance(key, str) or not ENV_NAME.fullmatch(key)
                    or not isinstance(value, str) or '\0' in value or len(value) > 65536
                    for key, value in env.items())):
                raise ValueError('env must map up to 32 variable names to strings without NUL')
        output = {'stdout': Clip(), 'stderr': Clip()}
        result = {'exit_code': None, 'stdout': '', 'stderr': '', 'timeout': False, 'error': None, 'executed': False}
        stdin_bytes = 0

        async def drain(reader, name):
            while data := await reader.read(8192):
                output[name].feed(data)

        try:
            async with self.slots, asyncio.timeout(seconds):
                address, record = await self._target(agent_id, vm_id)
                if env:
                    # The script travels over stdin, so expanded secrets never appear in a process list on either side.
                    exports = ''
                    for key, value in env.items():
                        expanded = await self.service.expand_secrets(agent_id, value, vm_id)
                        if '\0' in expanded:
                            raise ValueError('env values must not contain NUL')
                        exports += f'export {key}={shlex.quote(expanded)}\n'
                    stdin = exports + command
                    command = 'if command -v bash >/dev/null 2>&1; then exec bash -c \'eval "$(cat)"\'; else exec sh -c \'eval "$(cat)"\'; fi'
                elif expand_stdin and stdin is not None:
                    stdin = await self.service.expand_secrets(agent_id, stdin, vm_id)
                if stdin is not None:
                    stdin_bytes = len(stdin.encode())
                async with self._connection(address, record) as connection:
                    async with connection.create_process(command, encoding=None) as process:
                        result['executed'] = True
                        if stdin is not None:
                            process.stdin.write(stdin.encode())
                            process.stdin.write_eof()
                        tasks = [asyncio.create_task(drain(process.stdout, 'stdout')),
                                 asyncio.create_task(drain(process.stderr, 'stderr')),
                                 asyncio.create_task(process.wait_closed())]
                        try:
                            await asyncio.gather(*tasks)
                            result['exit_code'] = process.exit_status
                        finally:
                            for task in tasks:
                                task.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                            if process.exit_status is None:
                                process.terminate()
                                process.close()
        except TimeoutError:
            result.update(timeout=True, error='Guest command timed out')
        except (PermissionError, ValueError):
            self.service.store.audit(agent_id, 'run_vm_command', vm_id, 'denied')
            raise
        except (asyncssh.Error, OSError):
            result['error'] = 'SSH connection or guest execution failed; verify access and host key'
        result.update(clipped(output, self.service.redact))
        self.service.store.audit(agent_id, 'run_vm_command', vm_id, 'error' if result['error'] else 'ok')
        return self.service.redact(result), stdin_bytes

    async def write_vm_secret_file(self, agent_id: str, vm_id: str, path: str, content: str):
        """Write content with {{secret:NAME}} placeholders to a mode 600 file on an enrolled VM, fed through stdin."""
        if (not isinstance(path, str) or not isinstance(content, str) or not 1 <= len(path) <= 1024 or '\0' in path
                or not path.startswith(('/', '~/')) or len(content) > MAX_FILE):
            raise ValueError('Path must be absolute or start with ~/ and content must fit the transfer limit')
        script = ('umask 077; p=$1; case $p in "~/"*) p=$HOME/${p#"~/"};; esac; '
                  'case $p in */) exit 1;; esac; [ -d "$p" ] && exit 1; '
                  'd=$(dirname "$p"); mkdir -p "$d" && t=$(mktemp "$d/.tmp.XXXXXX") && '
                  '{ cat > "$t" && chmod 600 "$t" && [ ! -d "$p" ] && mv -f "$t" "$p" || { rm -f "$t"; exit 1; }; }')
        result, written = await self._run_vm(
            agent_id, vm_id, f'sh -c {shlex.quote(script)} sh {shlex.quote(path)}',
            stdin=content, expand_stdin=True)
        return {**result, 'path': path, 'bytes': written} if result['exit_code'] == 0 else result

    def _workspace(self, agent_id):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', agent_id):
            raise ValueError('Invalid agent identifier')
        base = Path(self.service.settings.workspace)
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = base / agent_id
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink():
            raise PermissionError('Transfer workspace must not be a symlink')
        return path

    @staticmethod
    def _filename(value):
        if (not isinstance(value, str) or not value or value in {'.', '..'}
                or '/' in value or '\\' in value or '\0' in value or len(value) > 255):
            raise ValueError('Local transfer path must be a filename in the agent transfer workspace')
        return value

    async def transfer_vm_file(self, agent_id: str, vm_id: str, source: str,
                               destination: str, direction: str):
        if direction not in {'upload', 'download'}:
            raise ValueError('Direction must be upload or download')
        for value in (source, destination):
            if not isinstance(value, str) or not value or '\0' in value or len(value) > 4096:
                raise ValueError('Invalid file path')
        asset = None
        if direction == 'upload' and source.startswith('asset:'):
            asset = next((a for a in await self.approved_assets(agent_id) if a['id'] == source[6:]), None)
            if not asset:
                raise PermissionError('Guest asset is not approved for this agent')
            local_name = asset['sha256'] + '.bin'
            workspace = Path(self.service.settings.guest_assets)
        else:
            local_name = self._filename(source if direction == 'upload' else destination)
            workspace = self._workspace(agent_id)
        maximum = MAX_ASSET if asset else MAX_FILE
        limit_error = (f'File exceeds the {maximum // 1024 // 1024} MiB transfer limit'
                       if maximum >= 1024 * 1024 else f'File exceeds the {maximum} B transfer limit')
        transferred = 0
        temporary = '.download-' + secrets.token_hex(16)
        directory = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            async with self.slots, asyncio.timeout(120):
                address, record = await self._target(agent_id, vm_id)
                async with self._connection(address, record) as connection:
                    async with connection.start_sftp_client() as sftp:
                        if direction == 'upload':
                            descriptor = os.open(local_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                                 dir_fd=directory)
                            with os.fdopen(descriptor, 'rb') as local:
                                if not stat.S_ISREG(os.fstat(local.fileno()).st_mode):
                                    raise ValueError('Upload source must be a regular file')
                                if os.fstat(local.fileno()).st_size > maximum:
                                    raise ValueError(limit_error)
                                if asset:
                                    def verify():
                                        digest = hashlib.file_digest(local, 'sha256').hexdigest()
                                        if digest != asset['sha256'] or local.tell() != asset['bytes']:
                                            raise PermissionError('Approved guest asset failed integrity verification')
                                        local.seek(0)
                                    await asyncio.to_thread(verify)
                                async with sftp.open(destination, 'wb') as remote:
                                    while data := local.read(65536):
                                        transferred += len(data)
                                        if transferred > maximum:
                                            raise ValueError(limit_error)
                                        await remote.write(data)
                        else:
                            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                                 | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                            with os.fdopen(descriptor, 'wb') as local:
                                async with sftp.open(source, 'rb') as remote:
                                    while data := await remote.read(65536):
                                        transferred += len(data)
                                        if transferred > maximum:
                                            raise ValueError(limit_error)
                                        local.write(data)
                                local.flush()
                                os.fsync(local.fileno())
                            os.replace(temporary, local_name, src_dir_fd=directory, dst_dir_fd=directory)
            self.service.store.audit(agent_id, 'transfer_vm_file', vm_id)
            return {'direction': direction, 'bytes': transferred, 'file': asset['name'] if asset else local_name,
                    **({'sha256': asset['sha256']} if asset else {})}
        except PermissionError:
            self.service.store.audit(agent_id, 'transfer_vm_file', vm_id, 'denied')
            raise
        except (asyncssh.Error, OSError, TimeoutError):
            self.service.store.audit(agent_id, 'transfer_vm_file', vm_id, 'error')
            raise ValueError('Guest transfer failed; verify access, paths and host key') from None
        finally:
            if direction == 'download':
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
            os.close(directory)

    def _owner_keys(self):
        row = self.service.store.one("SELECT value FROM platform_settings WHERE name='owner_ssh_public_key'")
        return [row['value']] if row and row['value'] else []

    async def prepare_vm_access(self, agent_id: str, vm_id: str):
        """Backend-only: inject the returned public-key cloud-init before the VM's first boot."""
        await self.service.agent(agent_id)
        key = asyncssh.generate_private_key('ssh-ed25519')
        public_key = key.export_public_key().decode().strip()
        self.service.store.execute(
            'INSERT INTO vm_access(vm_id,owner_agent,username,private_key) VALUES(?,?,?,?)',
            (vm_id, agent_id, 'dirigent', self.service.store.seal(key.export_private_key().decode())),
        )
        return '#cloud-config\n' + json.dumps({
            'users': [{'name': 'dirigent', 'shell': '/bin/bash', 'lock_passwd': True,
                       'ssh_authorized_keys': [public_key, *self._owner_keys()],
                       'sudo': ['ALL=(ALL) NOPASSWD:ALL']}],
            'ssh_pwauth': False, 'disable_root': True,
        })

    async def prepare_vm_config(self, agent_id: str, *, workspace_disk=False, guest_admin=True):
        """Backend-only: user-data contains the generated guest host private key, never expose it."""
        await self.service.agent(agent_id)
        client_key = asyncssh.generate_private_key('ssh-ed25519')
        host_key = asyncssh.generate_private_key('ssh-ed25519')
        record = {
            'username': 'dirigent', 'private_key': self.service.store.seal(client_key.export_private_key().decode()),
            'host_key': host_key.export_public_key().decode().strip(), 'port': 22,
        }
        config = {
            'users': [{'name': record['username'], 'shell': '/bin/bash', 'lock_passwd': True,
                       'ssh_authorized_keys': [client_key.export_public_key().decode().strip(), *self._owner_keys()]}],
            'ssh_pwauth': False, 'disable_root': True,
            'ssh_keys': {'ed25519_private': host_key.export_private_key('openssh').decode(),
                         'ed25519_public': record['host_key']},
        }
        if guest_admin:
            config['users'][0]['sudo'] = ['ALL=(ALL) NOPASSWD:ALL']
        if workspace_disk:
            config.update({
                'disk_setup': {'/dev/vdb': {'table_type': 'gpt', 'layout': True, 'overwrite': False}},
                'fs_setup': [{'device': '/dev/vdb1', 'filesystem': 'ext4', 'label': 'workspace', 'overwrite': False}],
                'mounts': [['LABEL=workspace', '/home/dirigent/workspace', 'ext4', 'defaults,nofail', '0', '2']],
                'runcmd': [['chown', 'dirigent:dirigent', '/home/dirigent/workspace']],
            })
        cloud_init = '#cloud-config\n' + json.dumps(config)
        return cloud_init, record

    def persist_vm_access(self, agent_id: str, vm_id: str, record):
        """Backend-only: retain the identity before dispatch, then bind to the returned VM ID."""
        self.service.store.execute(
            'INSERT INTO vm_access(vm_id,owner_agent,username,private_key,host_key,port) VALUES(?,?,?,?,?,?)',
            (vm_id, agent_id, record['username'], record['private_key'], record['host_key'], record['port']),
        )

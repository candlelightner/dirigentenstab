"""setup.sh checks everything before it changes anything, and names every problem at once."""
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from types import SimpleNamespace

from cryptography.fernet import Fernet
import pytest

from dirigentenstab.limits import GLOBAL_ADMIN_AGENT
from dirigentenstab.store import Store
import install_gpu_helper
import native_setup as native

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def machine(tmp_path, monkeypatch, cloudstack):
    """An --existing host on which every check passes; the tests break single things."""
    root, state = tmp_path / 'checkout', tmp_path / 'state'
    (root / 'dirigentenstab/migrations').mkdir(parents=True)
    (root / 'dirigentenstab/migrations/001.sql').touch()
    (root / 'pyproject.toml').write_text('[project]\nversion = "0.1.2"\n')
    with socket.socket() as free:
        free.bind(('127.0.0.1', 0))
        port = free.getsockname()[1]
    # The app must not use a loopback address for CloudStack, so the stand-in gets a name.
    url = cloudstack.settings.cloudstack_url.replace('127.0.0.1', 'cloud.test')
    host = SimpleNamespace(root=root, state=state, port=port, commands=[], missing=set(), ports='', data=None,
                           tag='dirigentenstab/migrations/001.sql',
                           cloudstack=cloudstack, routes=[{'dst': 'default', 'dev': 'eth0'}],
                           env={'CLOUDSTACK_URL': url, 'PUBLIC_ORIGIN': f'https://localhost:{port}', 'BIND_PORT': str(port),
                                'CLOUDSTACK_BOOTSTRAP_CREDENTIALS_FILE': 'key.json'})
    (root / 'key.json').write_text(json.dumps(cloudstack.credentials))
    (root / 'key.json').chmod(0o600)
    host.apis = set(native.NEEDED_APIS)
    cloudstack.answer = lambda values: (200, {'listapisresponse': {'api': [{'name': name} for name in host.apis]}})

    def run(*args, check=True, sudo=False):
        line = ' '.join(map(str, args))
        host.commands.append(line)
        if args[0] in host.missing or line in host.missing:
            if check:
                raise native.maintenance.Problem(f'{line} failed')
            return None
        if line.startswith('git '):
            assert line == 'git ls-tree --name-only v0.1.2 dirigentenstab/migrations/'
            return host.tag
        if line == 'ip -json route':
            return json.dumps(host.routes)
        if line.startswith('docker volume inspect'):
            return str(host.data) if host.data else None
        if line.startswith('docker ps --quiet'):
            return 'id' if host.ports else ''
        if line.startswith('docker ps'):
            return host.ports
        if line.startswith('docker info'):
            return str(tmp_path / 'docker')
        if line.startswith(('systemctl is-active', 'virsh')):
            return None
        assert line.startswith(('docker version', 'docker compose version', 'pgrep', 'ss ', 'lspci', sys.executable)), line
        return 'ok'

    resolve = socket.getaddrinfo

    def names(name, *args, **options):
        if name.endswith('.invalid'):
            raise socket.gaierror(-2, 'Name or service not known')
        return resolve('127.0.0.1' if name == 'cloud.test' else name, *args, **options)
    monkeypatch.setattr(socket, 'getaddrinfo', names)
    monkeypatch.setattr(native, 'ROOT', root)
    monkeypatch.setattr(native.maintenance, 'ROOT', root)
    monkeypatch.setattr(native, 'STATE', state)
    monkeypatch.setattr(native, 'CREDENTIALS', state / 'cloudstack-admin.json')
    monkeypatch.setattr(native.maintenance, 'UNITS', tmp_path / 'units')
    monkeypatch.setattr(native.maintenance, 'run', run)
    monkeypatch.setattr(native.maintenance, 'free', lambda path: 100 * native.maintenance.GIB)
    monkeypatch.setattr(native.shutil, 'which', lambda name: None if name in host.missing else f'/usr/bin/{name}')
    monkeypatch.setattr(native.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setattr(native, 'NETWORK_PROBLEMS', [])
    system = {'/proc/meminfo': 'MemAvailable: 16000000 kB', '/proc/cpuinfo': 'flags : vmx',
              '/etc/os-release': 'ID=ubuntu\nVERSION_ID="24.04"'}
    host.system, read_text, exists = system, Path.read_text, Path.exists
    monkeypatch.setattr(Path, 'read_text', lambda self, *a, **k: system.get(str(self)) or read_text(self, *a, **k))
    monkeypatch.setattr(Path, 'exists', lambda self, **k: 'kvm' not in host.missing if str(self) == '/dev/kvm'
                        else exists(self, **k))
    monkeypatch.setattr(Path, 'is_dir', lambda self, plain=Path.is_dir: str(self) != '/var/lib/mysql' and plain(self))
    monkeypatch.setattr(native.shutil, 'disk_usage', lambda path: SimpleNamespace(free=100 * 2**30))

    def problems(existing=True):
        (root / '.env').write_text(''.join(f'{key}={value}\n' for key, value in host.env.items()))
        return native.problems(existing)
    host.problems = problems
    return host


def with_database(machine, tmp_path, ready=True):
    machine.data = tmp_path / 'volume'
    machine.data.mkdir()
    (machine.root / 'secrets').mkdir()
    (machine.root / 'secrets/master_key').write_bytes(Fernet.generate_key())
    store = Store(str(machine.data / 'dirigentenstab.db'), str(machine.root / 'secrets/master_key'))
    if ready:
        store.execute("INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) VALUES(?,'G','d','a','u','x')",
                      (GLOBAL_ADMIN_AGENT,))


def test_a_ready_host_passes_both_ways(machine):
    assert machine.problems() == []
    machine.env.pop('CLOUDSTACK_BOOTSTRAP_CREDENTIALS_FILE')  # a full installation makes the key itself
    assert machine.problems(existing=False) == []


def test_every_problem_is_named_at_once_and_nothing_is_changed(machine, monkeypatch, capsys):
    machine.env.update(PUBLIC_ORIGIN='http://hub.invalid', CLOUDSTACK_URL='http://cloud.invalid/client/api',
                       INSTANCE_NAME='Not Valid', SESSION_SECONDS='12h', SSH_NETWORKS='10.1.0.0/16, here',
                       CLOUDSTACK_BOOTSTRAP_CREDENTIALS_FILE='nowhere.json', BIND_PORT='80000')
    machine.missing = {'docker'}
    machine.system['/proc/meminfo'] = 'MemAvailable: 100000 kB'
    machine.problems()
    before = sorted(machine.root.rglob('*'))
    monkeypatch.setattr(native.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(native.os, 'umask', lambda mask: 0)
    monkeypatch.setattr(sys, 'argv', ['setup.sh', '--install', '--existing'])
    monkeypatch.setattr(native, 'prepare_application', lambda: pytest.fail('must not start'))
    with pytest.raises(RuntimeError) as failure:
        native.main()
    text = str(failure.value)
    for part in ('nothing was changed', 'https://hub.invalid', 'resolve the name hub.invalid',
                 'resolve the name cloud.invalid', 'INSTANCE_NAME', 'SESSION_SECONDS', 'SSH_NETWORKS', 'nowhere.json',
                 'BIND_PORT', 'Docker is not installed', 'MiB of memory'):
        assert part in text, part
    assert len(re.findall(r'(?m)^  \d+\. ', text)) == 10
    assert not machine.state.exists() and sorted(machine.root.rglob('*')) == before


def test_missing_env_is_reported_together_with_the_host(machine):
    machine.missing = {'docker'}
    found = native.problems(True)
    assert len(found) == 2 and '.env' in found[0] and 'Docker' in found[1]


@pytest.mark.parametrize(('origin', 'expected'), [
    ('', 'browser'), ('https://localhost:99999', 'browser'), ('http://localhost:3000', 'must start with https://'),
    ('https://localhost:3000/hub', 'exactly'), ('https://localhost:443', 'exactly'), ('https://LOCALHOST', 'exactly'),
    ('https://hub.invalid', 'cannot resolve'), ('https://localhost:3000/', None), ('https://[::1]:3000', None)])
def test_public_origin_must_be_what_browsers_send(machine, origin, expected):
    machine.env['PUBLIC_ORIGIN'] = origin
    found = machine.problems()
    assert len(found) == bool(expected) and (not expected or expected in found[0]), found


def test_busy_port_is_a_problem_unless_our_own_app_uses_it(machine):
    with socket.socket() as other:
        other.bind(('127.0.0.1', machine.port))
        other.listen()
        [problem] = machine.problems()
        assert f'Port {machine.port}' in problem and 'BIND_PORT' in problem
        machine.ports = '127.0.0.1:1->8088/tcp'  # our app, still on another port
        assert len(machine.problems()) == 1
        machine.ports = f'127.0.0.1:{machine.port}->8088/tcp'
        machine.system['/proc/meminfo'] = 'MemAvailable: 100000 kB'  # the running app has taken its share
        assert machine.problems() == []


def test_unusable_address_is_not_called_busy(machine):
    machine.env['BIND_ADDRESS'] = '999.1.1.1'
    [problem] = machine.problems()
    assert 'BIND_ADDRESS 999.1.1.1 is not usable' in problem


@pytest.mark.parametrize(('missing', 'expected'), [
    ('docker version --format {{.Server.Version}}', 'does not answer'), ('docker compose version', 'Compose plugin'),
    pytest.param(f'{sys.executable} -c import ensurepip', 'python3-venv', id='python3-venv')])
def test_incomplete_docker_or_python(machine, missing, expected):
    machine.missing = {missing}
    [problem] = machine.problems()
    assert expected in problem


def test_full_installation_brings_docker_itself_but_does_not_replace_containerd(machine):
    machine.env.pop('CLOUDSTACK_BOOTSTRAP_CREDENTIALS_FILE')
    machine.missing = {'docker', 'containerd', 'virsh'}
    assert machine.problems(existing=False) == []
    machine.missing = {'docker'}
    [problem] = machine.problems(existing=False)
    assert 'containerd' in problem


def test_full_installation_reports_everything_about_the_host(machine, monkeypatch):
    machine.env.pop('CLOUDSTACK_BOOTSTRAP_CREDENTIALS_FILE')
    machine.system.update({'/etc/os-release': 'ID=debian\nVERSION_ID="13"', '/proc/meminfo': 'MemAvailable: 4000000 kB'})
    machine.missing = {'kvm'}
    machine.routes.append({'dst': str(native.NETWORK), 'dev': 'eth1'})
    monkeypatch.setattr(native.platform, 'machine', lambda: 'aarch64')
    monkeypatch.setattr(native.shutil, 'disk_usage', lambda path: SimpleNamespace(free=10 * 2**30))
    override = native.maintenance.UNITS / 'mysql.service'
    override.parent.mkdir()
    override.write_text('[Service]\n')
    text = '\n'.join(machine.problems(existing=False))
    for part in ('Ubuntu 24.04', 'x86-64', 'KVM is unavailable', 'memory', 'disk space', 'conflicts with route', 'mysql.service'):
        assert part in text, part
    # A rerun after CloudStack was installed: it now uses the memory, disk and units itself.
    machine.state.mkdir()
    for name in ('packages.started', 'packages.done', 'services.done'):
        (machine.state / name).touch()
    text = '\n'.join(machine.problems(existing=False))
    assert 'memory' not in text and 'disk space' not in text and 'mysql.service' not in text


def test_existing_path_asks_for_no_particular_linux_kvm_or_cloudstack_network(machine):
    machine.system['/etc/os-release'] = 'ID=debian\nVERSION_ID="13"'
    machine.missing = {'kvm', 'virsh'}
    machine.routes.append({'dst': str(native.NETWORK), 'dev': 'cloudbr0'})
    assert machine.problems() == []
    machine.routes.append({'dst': native.NETWORK_CONFIG['APP_NETWORK'], 'dev': 'eth1'})
    [problem] = machine.problems()
    assert 'APP_NETWORK' in problem


def test_cloudstack_address_and_key_are_tried(machine):
    machine.env['CLOUDSTACK_URL'] = machine.env['CLOUDSTACK_URL'].replace('cloud.test', 'localhost')
    [problem] = machine.problems()
    assert 'inside the container' in problem
    machine.env['CLOUDSTACK_URL'] = f'http://cloud.test:{machine.port}/client/api'  # nothing listens there
    [problem] = machine.problems()
    assert 'not reachable' in problem


def test_wrong_and_powerless_keys_are_told_apart(machine):
    machine.apis.discard('createDomain')
    [problem] = machine.problems()
    assert 'missing createDomain' in problem and 'root administrator' in problem
    path = machine.root / 'key.json'
    path.write_text(json.dumps({'apikey': 'unit-api-key', 'secretkey': 'PRIVATE'}))
    path.chmod(0o644)
    found = machine.problems()
    assert len(found) == 2 and 'chmod 600' in found[0] and 'does not accept' in found[1]
    assert 'PRIVATE' not in str(found)
    path.write_text('["PRIVATE"]')
    [problem] = machine.problems()
    assert 'exactly this form' in problem and 'PRIVATE' not in problem


def test_a_rerun_needs_no_administrator_key_anymore(machine, tmp_path):
    with_database(machine, tmp_path)
    (machine.root / 'key.json').unlink()
    assert machine.problems() == []


def test_an_interrupted_first_run_still_needs_the_key(machine, tmp_path):
    with_database(machine, tmp_path, ready=False)
    (machine.root / 'key.json').unlink()
    [problem] = machine.problems()
    assert 'API key is missing' in problem


def test_data_without_its_key_and_half_a_certificate(machine, tmp_path):
    with_database(machine, tmp_path)
    (machine.root / 'secrets/master_key').unlink()
    (machine.root / 'secrets/tls.crt').touch()
    found = machine.problems()
    assert len(found) == 2 and 'master key' in found[0] and 'tls.crt' in found[1]


def test_gpu_control_without_a_vgpu_manager_is_found_first(machine, monkeypatch):
    monkeypatch.setattr(install_gpu_helper, 'Path', lambda path: SimpleNamespace(glob=lambda pattern: []))
    assert machine.problems() == []
    machine.env['ENABLE_GPU_CONTROL'] = 'true'
    found = machine.problems()
    assert len(found) == 2 and 'vGPU Manager' in found[0] and 'cloudstack-admin.json' in found[1]


def test_the_checks_accept_several_gpus_as_the_helper_installer_does(machine, monkeypatch, tmp_path):
    (tmp_path / 'pci/0000:07:00.0/mdev_supported_types/nvidia-51').mkdir(parents=True)
    (tmp_path / 'pci/0000:41:00.0').mkdir()  # with a VM as a whole, so without profiles
    monkeypatch.setattr(install_gpu_helper, 'Path', lambda path: tmp_path / 'pci')
    machine.state.mkdir(exist_ok=True)
    (machine.state / 'cloudstack-admin.json').touch()
    machine.env.update(ENABLE_GPU_CONTROL='true', GPU_PARENT='0000:07:00.0, 0000:41:00.0')
    assert machine.problems() == []
    for wrong in ('0000:41:00.0', '0000:07:00.0,0000:99:00.0'):
        machine.env['GPU_PARENT'] = wrong
        assert len(machine.problems()) == 1 and 'GPU_PARENT' in machine.problems()[0]


def test_a_check_that_breaks_hides_no_other(machine):
    machine.missing = {'ip'}
    machine.env['PUBLIC_ORIGIN'] = 'http://localhost'
    found = machine.problems()
    assert len(found) == 2 and 'must start with https' in found[0] and 'could not be checked' in found[1]


def test_all_wrong_network_values_reach_the_report_and_never_the_host(tmp_path):
    """The real script in a copy of the checkout; stops at the root check or at the report, before any change."""
    for name in ('scripts', 'dirigentenstab'):
        (tmp_path / name).symlink_to(REPO / name)
    script = tmp_path / 'native.py'
    script.write_text('import sys; sys.path.insert(0, "scripts"); import network_config, pathlib\n'
                      'load = network_config.load_network\n'
                      f'network_config.load_network = lambda path: load(pathlib.Path({str(tmp_path / ".env")!r}))\n'
                      'import native_setup as n\nprint(n.NETWORK_PROBLEMS)\n'
                      'n.save = lambda *a: print("SAVED")\n'
                      'try: n.install_network_config()\nexcept RuntimeError as exc: print("REFUSED")\n')
    (tmp_path / '.env').write_text('APP_ADDRESS=nonsense\nCLOUDSTACK_BRIDGE=two words\nHOST_MIN_FREE_DISK_GB=4G\n')
    output = subprocess.run([sys.executable, str(script)], cwd=tmp_path, capture_output=True, text=True, check=True,
                            env={key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}).stdout
    assert all(key in output for key in ('APP_ADDRESS', 'CLOUDSTACK_BRIDGE', 'HOST_MIN_FREE_DISK_GB'))
    assert 'REFUSED' in output and 'SAVED' not in output


def test_setup_runs_before_any_package_is_installed(tmp_path):
    """-S leaves out site-packages, as on a new host."""
    done = subprocess.run([sys.executable, '-S', '-c', 'import sys; sys.path.insert(0, sys.argv[1]); import native_setup',
                           str(REPO / 'scripts')], capture_output=True, text=True,
                          env={key: value for key, value in os.environ.items() if key != 'PYTHONPATH'})
    assert done.returncode == 0, done.stderr


def test_virtual_environment_belongs_to_the_owner_of_the_checkout(tmp_path, monkeypatch):
    """Setup runs as root with umask 077; the owner must still be able to run .venv/bin/dirigentenstab."""
    calls = []

    def process(command, **options):
        calls.append((' '.join(command), options))
        return subprocess.CompletedProcess(command, 0, stdout='')
    monkeypatch.setattr(native, 'ROOT', tmp_path)
    monkeypatch.setattr(native, 'STATE', tmp_path / 'state')
    monkeypatch.setattr(native.shutil, 'which', lambda name: f'/usr/bin/{name}')
    monkeypatch.setattr(native.subprocess, 'run', process)
    native.prepare_application()
    made = [options for line, options in calls if '-m venv' in line or 'bin/pip install' in line]
    assert len(made) == 3
    assert all(options['user'] == tmp_path.stat().st_uid and options['umask'] == 0o022 for options in made)
    assert 'configure_app.py' in calls[-1][0] and 'user' not in calls[-1][1]  # needs root for secrets and the volume


@pytest.mark.parametrize('owner', ['user', 'root'])
def test_setup_gives_an_environment_made_by_root_to_the_owner_of_the_checkout(tmp_path, monkeypatch, owners,
                                                                              root_environment, owner):
    checkout, users = tmp_path / 'checkout', []
    inside, outside = root_environment(checkout)
    if owner == 'root':  # on purpose: nothing to change
        owners.give(checkout)
        monkeypatch.setattr(os, 'chown', lambda *args, **options: pytest.fail('nothing to change'))

    def process(command, **options):
        if 'bin/pip' in command[0]:
            users.append(options['user'])
        return subprocess.CompletedProcess(command, 0, stdout='')
    monkeypatch.setattr(native, 'ROOT', checkout)
    monkeypatch.setattr(native, 'STATE', tmp_path / 'state')
    monkeypatch.setattr(native.shutil, 'which', lambda name: f'/usr/bin/{name}')
    monkeypatch.setattr(native.subprocess, 'run', process)
    native.prepare_application()
    expected = os.getuid() if owner == 'user' else 0
    assert users == [expected] * 2
    assert {path.lstat().st_uid for path in inside} == {expected}
    assert {path.lstat().st_uid for path in outside} == {0}


def test_a_linked_environment_keeps_its_owner(tmp_path, owners, root_environment):
    inside, _ = root_environment(tmp_path / 'elsewhere')
    (tmp_path / 'checkout').mkdir()
    (tmp_path / 'checkout/.venv').symlink_to(tmp_path / 'elsewhere/.venv')
    native.maintenance.own_environment(tmp_path / 'checkout')
    assert {path.lstat().st_uid for path in inside} == {0}


@pytest.mark.parametrize('folder', ['dirigentenstab', 'scripts'])
def test_bytecode_folders_made_by_root_go_to_the_owner_of_the_checkout(tmp_path, owners, folder):
    checkout = tmp_path / 'checkout'
    cache, source = checkout / folder / '__pycache__', checkout / folder / 'module.py'
    cache.mkdir(parents=True)
    (cache / 'module.pyc').touch()
    source.touch()
    owners.give(cache, cache / 'module.pyc', source)
    native.maintenance.own_environment(checkout)
    assert {path.lstat().st_uid for path in (cache, cache / 'module.pyc')} == {os.getuid()}
    assert source.lstat().st_uid == 0  # only the bytecode folder


def test_a_checkout_ahead_of_its_release_needs_an_own_image(machine):
    """Between two releases, main can have migrations that the published image refuses."""
    (machine.root / 'dirigentenstab/migrations/002.sql').touch()
    [problem] = machine.problems()
    assert 'newer than release v0.1.2' in problem and 'git reset --keep v0.1.2' in problem
    assert len(machine.problems(existing=False)) == 1
    machine.env['IMAGE'] = native.maintenance.RELEASE_IMAGE + '0.1.2'
    assert len(machine.problems()) == 1
    machine.env['IMAGE'] = 'dirigentenstab:dev'
    assert machine.problems() == []
    del machine.env['IMAGE']
    machine.tag = None  # not released yet, or no Git
    assert machine.problems() == []


def test_programs_started_by_setup_leave_no_bytecode_in_the_checkout():
    """Setup runs them as root with umask 077: the owner could neither read nor delete such folders."""
    done = subprocess.run([sys.executable, '-c', 'import native_setup, subprocess, sys; subprocess.run([sys.executable, '
                           '"-c", "import sys; print(sys.dont_write_bytecode)"])'], capture_output=True, text=True,
                          env={**os.environ, 'PYTHONPATH': f'{REPO}:{REPO / "scripts"}', 'PYTHONDONTWRITEBYTECODE': ''})
    assert done.stdout == 'True\n', done.stderr


def test_verify_without_the_deleted_key_says_what_is_missing(machine):
    machine.problems()  # writes .env
    (machine.root / '.venv/bin').mkdir(parents=True)
    (machine.root / '.venv/bin/python').touch()
    (machine.root / 'key.json').unlink()
    with pytest.raises(RuntimeError, match='key.json does not exist.*does not need it'):
        native.verify_existing()


def test_no_test_reaches_the_real_sudo():
    done = subprocess.run(['sudo', '-n', 'true'], capture_output=True, text=True)
    assert done.returncode == 97 and 'A test called sudo' in done.stderr

"""`dirigentenstab uninstall` against a simulated host: what goes, what stays, and stopping halfway."""
from pathlib import Path
import json
import sqlite3

import pytest

from dirigentenstab import maintenance
from test_maintenance import call, host  # noqa: F401 -- fixtures

COMMON = ('dirigentenstab-gpu', 'dirigentenstab-platform-watchdog', 'dirigentenstab-backup')


@pytest.fixture
def installed(host, tmp_path, monkeypatch):  # noqa: F811
    """A complete installation with every helper, and CloudStack's own files beside them."""
    state = tmp_path / 'state'
    for name, path in (('PLATFORM', 'platform'), ('GPU_CONFIG', 'setup/gpu-controller.json'),
                       ('SCHEDULE', 'backup-schedule.json'), ('BACKUPS', 'backups'), ('GPU_JOURNAL', 'gpu-control.db')):
        monkeypatch.setattr(maintenance, name, state / path)
    monkeypatch.setattr(maintenance, 'NETWORK_CONFIG', tmp_path / 'etc/dirigentenstab-network.env')
    monkeypatch.setattr(maintenance.shutil, 'which', lambda name: f'/usr/bin/{name}')
    archives = tmp_path / 'usb'
    host.group, host.pending = True, None
    monkeypatch.setattr(maintenance.grp, 'getgrnam', lambda name: type('Group', (), {'gr_name': name})
                        if host.group else {}[name])
    kept = [state / 'setup/cloudstack-admin.json', state / 'secondary/template.qcow2', archives / 'archive.tar',
            tmp_path / 'units/dirigentenstab-network.service', tmp_path / 'units/cloudstack-agent.service',
            tmp_path / 'libexec/other-program']
    ours = [path for unit in maintenance.HELPERS for path in (*maintenance.unit_files(unit), maintenance.program(unit))]
    for path in (*kept, *ours, maintenance.GPU_CONFIG, maintenance.TRIGGERED, maintenance.PLATFORM / 'status.json',
                 maintenance.BACKUPS / 'one.tar', maintenance.NETWORK_CONFIG, tmp_path / 'libexec/network_config.py',
                 archives / maintenance.MARKER):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    maintenance.program(maintenance.GPU_UNIT).unlink()
    (maintenance.program(maintenance.GPU_UNIT) / 'app').mkdir(parents=True)
    maintenance.SCHEDULE.write_text(json.dumps({'target': str(archives)}))
    host.containers, host.networks, host.kept, host.volume = {'app-1': str(host.root)}, ['net'], kept, True
    plain, host.answers, host.asked = host.run, [], []

    def answer(question):
        host.asked.append(question)
        if not host.answers:
            raise EOFError
        return host.answers.pop(0)

    def run(*args, **options):
        line = ' '.join(map(str, args))
        if line.startswith(('docker ps', 'docker network', 'docker stop', 'docker start', 'docker rm', 'docker volume rm',
                            'systemctl disable', 'systemctl daemon-reload', 'systemctl reset-failed', 'groupdel',
                            '/usr/bin/python3')):
            assert options['sudo']
            host.commands.append(line)
            if any(part in line for part in host.fail):
                raise maintenance.Problem(f'`{line}` failed (exit 1).')
            if line.startswith('docker ps'):
                assert 'project=dirigentenstab' in line and 'service=app' in line
                return '\n'.join(f'{name}\t{folder}' for name, folder in host.containers.items())
            if line.startswith('docker network ls'):
                return '\n'.join(host.networks)
            if line.startswith('docker stop') and host.pending:
                host.pending()
            if line.startswith('docker rm'):
                host.containers.clear()
            if line.startswith('docker network rm'):
                host.networks.clear()
            if line == 'groupdel dirigentenstab-gpu':
                host.group = False
            if line.startswith('docker volume rm'):
                host.volume = False
                maintenance.shutil.rmtree(host.data.parent)
            return ''
        if line.startswith('docker volume inspect') and not host.volume:
            return None
        return plain(*args, **options)
    monkeypatch.setattr('builtins.input', answer)
    monkeypatch.setattr(maintenance, 'run', run)
    return host


def files(host):  # noqa: F811
    """All paths except the two files SQLite puts beside a database for a reader."""
    return sorted(str(path) for path in host.base.rglob('*')
                  if '.git' not in path.parts and not path.name.endswith(('-shm', '-wal')))


def journal(phase):
    with sqlite3.connect(maintenance.GPU_JOURNAL) as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS operations(phase)')
        conn.execute('DELETE FROM operations')
        conn.execute('INSERT INTO operations VALUES(?)', (phase,))
    conn.close()


def test_removes_the_app_and_keeps_data_and_the_vms_network(installed, call):  # noqa: F811
    installed.answers = ['uninstall']
    code, output = call('uninstall')
    assert code == 0, output
    for unit in COMMON:
        for path in maintenance.helper_files(unit):
            assert not path.exists() and str(path) in output
    assert str(maintenance.GPU_CONFIG.parent) in output.split('are not touched')[0].splitlines()[-1]
    assert 'sudo ./setup.sh --install --existing' in output
    # Announced before the question, and still there: what VMs depend on, with the settings it reads.
    for unit in maintenance.VM_NETWORK:
        assert all(path.exists() for path in maintenance.helper_files(unit))
        assert str(maintenance.program(unit)) in output
    assert maintenance.NETWORK_CONFIG.exists() and (maintenance.LIBEXEC / 'network_config.py').exists()
    assert not installed.containers and not installed.networks and not installed.group
    assert all(path.exists() for path in installed.kept)
    assert installed.database.exists() and (installed.root / '.env').exists()
    assert (installed.root / 'secrets/master_key').exists() and (maintenance.BACKUPS / 'one.tar').exists()
    assert not any('cloudstack' in line or 'volume rm' in line for line in installed.commands)
    # Otherwise systemd goes on listing a helper whose last run failed.
    reset = next(line for line in installed.commands if 'reset-failed dirigentenstab-platform-watchdog.' in line)
    assert installed.commands.index('systemctl daemon-reload') < installed.commands.index(reset)

    before, commands = files(installed), len(installed.commands)
    code, output = call('uninstall')  # again: finds nothing and asks nothing
    assert code == 0 and 'Nothing of the app is installed' in output
    assert files(installed) == before
    assert not any('disable' in line or ' rm ' in line for line in installed.commands[commands:])


@pytest.mark.parametrize('arguments, answers', [([], ['uninstall']),
                                                (['--vm-network', '--data'], ['uninstall', 'delete data'])])
def test_everything_deleted_was_listed(installed, call, arguments, answers):  # noqa: F811
    before, installed.answers = set(files(installed)), answers
    code, output = call('uninstall', *arguments)
    assert code == 0, output
    listed = {line.strip() for line in output.splitlines() if line.startswith('  ')} | {str(installed.data.parent)}
    for path in map(Path, before - set(files(installed))):
        assert listed & {str(path), *map(str, path.parents)}, path


def test_vm_network_helpers_go_only_on_request(installed, call):  # noqa: F811
    installed.answers = ['uninstall']
    code, output = call('uninstall', '--vm-network')
    assert code == 0, output
    for unit in maintenance.VM_NETWORK:
        assert not any(path.exists() for path in maintenance.helper_files(unit))
        assert f'/usr/bin/python3 -B {maintenance.program(unit)} --remove' in installed.commands
    assert not maintenance.NETWORK_CONFIG.exists() and not (maintenance.LIBEXEC / 'network_config.py').exists()
    assert all(path.exists() for path in installed.kept)


@pytest.mark.parametrize('answers', [[], ['yes'], ['y'], ['uninstall', 'uninstall'], ['uninstall', 'yes']])
def test_nothing_changes_without_the_typed_words(installed, call, answers):  # noqa: F811
    before, installed.answers = files(installed), answers
    code, output = call('uninstall', '--data')
    assert code == 1 and 'Nothing was changed' in output
    assert files(installed) == before and installed.containers
    assert not any('stop' in line or 'disable' in line for line in installed.commands)


def test_data_goes_only_after_the_second_question(installed, call):  # noqa: F811
    installed.answers = ['uninstall', 'delete data']
    code, output = call('uninstall', '--data')
    assert code == 0, output
    assert len(installed.asked) == 2
    for path in (installed.data, maintenance.BACKUPS, installed.root / 'secrets', installed.root / '.env'):
        assert not path.exists()
    assert str(maintenance.BACKUPS) in output and str(installed.root / 'secrets') in output
    assert '--existing' not in output  # cannot work without .env and the keys
    assert 'docs/INSTALLATION.md' in output and 'ds-global-admin' in output and 'INSTANCE_NAME' in output
    assert 'also a CloudStack API key file saved there' in output.split('its data is deleted')[1]
    assert (installed.root / 'compose.yaml').exists() and all(path.exists() for path in installed.kept)
    assert call('uninstall', '--data')[0] == 0  # nothing left to ask about


def test_data_can_be_deleted_later(installed, call):  # noqa: F811
    installed.answers = ['uninstall']
    assert call('uninstall')[0] == 0
    installed.answers = ['delete data']
    assert call('uninstall', '--data')[0] == 0
    assert not installed.volume and not (installed.root / '.env').exists()


def test_data_in_use_by_another_container_is_kept_completely(installed, call):  # noqa: F811
    installed.answers, installed.fail = ['uninstall', 'delete data'], {'docker volume rm'}
    code, _ = call('uninstall', '--data')
    assert code == 1
    assert (installed.root / '.env').exists() and (maintenance.BACKUPS / 'one.tar').exists()


@pytest.mark.parametrize('phase', ['preparing', 'dispatching', 'reconciliation'])
def test_refuses_while_a_gpu_operation_is_pending(installed, call, phase):  # noqa: F811
    journal(phase)
    before = files(installed)
    code, output = call('uninstall')
    assert code == 1 and 'GPU operation is unfinished' in output
    assert files(installed) == before and not installed.asked


def test_refuses_when_the_gpu_record_is_unreadable(installed, call):  # noqa: F811
    maintenance.GPU_JOURNAL.write_text('not a database')
    assert call('uninstall')[0] == 1
    assert installed.containers and not installed.asked


def test_gpu_operation_started_during_the_question_restarts_the_app(installed, call):  # noqa: F811
    installed.answers, installed.pending = ['uninstall'], lambda: journal('dispatching')
    code, output = call('uninstall')
    assert code == 1 and 'GPU operation is unfinished' in output
    assert installed.commands[-1] == 'docker start app-1'
    assert not any('disable' in line for line in installed.commands)


def test_continues_after_a_failure_halfway(installed, call):  # noqa: F811
    installed.answers, installed.fail = ['uninstall'], {'dirigentenstab-platform-watchdog.timer'}
    code, _ = call('uninstall')
    assert code == 1 and not maintenance.program('dirigentenstab-gpu').exists() and installed.containers
    installed.answers, installed.fail = ['uninstall'], set()
    code, output = call('uninstall')
    assert code == 0, output
    assert not any(path.exists() for unit in COMMON for path in maintenance.helper_files(unit))
    assert not installed.containers


def test_half_finished_installation_without_env_and_docker(installed, call, monkeypatch):  # noqa: F811
    monkeypatch.setattr(maintenance.shutil, 'which', lambda name: None)
    (installed.root / '.env').unlink()
    maintenance.program(maintenance.WATCHDOG_UNIT).unlink()
    installed.answers = ['uninstall']
    code, output = call('uninstall')
    assert code == 0, output
    assert not any(path.exists() for unit in COMMON for path in maintenance.helper_files(unit))
    assert not any(line.startswith('docker') for line in installed.commands)


def test_refuses_from_another_checkout(installed, call, tmp_path):  # noqa: F811
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'compose.yaml').touch()
    installed.containers = {'app-1': str(other)}
    code, output = call('uninstall')
    assert code == 1 and str(other) in output and not installed.asked


def test_every_path_the_installers_write_is_known_to_uninstall(tmp_path, monkeypatch):
    """Runs each installer with recorded writes, so that a new file or unit cannot be forgotten here."""
    import install_console_forwarding
    import install_gpu_helper
    import install_platform_watchdog
    import native_setup
    writes, units = set(), set()

    def run(*args, **options):
        if args[:2] == ('systemctl', 'enable'):
            units.add(args[-1])
        return ''
    (tmp_path / '.env').touch()
    monkeypatch.setattr(native_setup.maintenance, 'PLATFORM', tmp_path / 'platform')
    for module in (native_setup, install_console_forwarding, install_gpu_helper, install_platform_watchdog):
        monkeypatch.setattr(module, 'save', lambda path, *args: writes.add(Path(path)))
        monkeypatch.setattr(module, 'run', run)
        monkeypatch.setattr(module, 'STATE', tmp_path)
        monkeypatch.setattr(module.os, 'geteuid', lambda: 0)
        monkeypatch.setattr(module.os, 'umask', lambda mask: 0)
    monkeypatch.setattr(install_gpu_helper, 'ROOT', tmp_path)
    monkeypatch.setattr(install_gpu_helper, 'install_code', lambda: writes.add(install_gpu_helper.LIB))
    monkeypatch.setattr(install_gpu_helper.grp, 'getgrgid', lambda gid: type('Group', (), {'gr_name': 'backend'}))
    monkeypatch.setattr(install_gpu_helper.shutil, 'which', lambda name: f'/usr/bin/{name}')
    monkeypatch.setattr(install_gpu_helper.subprocess, 'run', lambda *args, **options: type('Done', (), {'returncode': 1}))
    monkeypatch.setattr('dirigentenstab.gpu_control.NativeHost', lambda parent: type('Host', (), {'profiles': lambda self: {}})())
    native_setup.guest_ssh()
    install_console_forwarding.install()
    monkeypatch.setattr(install_platform_watchdog, 'AGENT', tmp_path)
    install_platform_watchdog.install()
    install_gpu_helper.install('parent', 'host')
    known = {path for unit in maintenance.HELPERS for path in maintenance.helper_files(unit)}
    known |= set(maintenance.shared_files(maintenance.HELPERS))
    known -= {*maintenance.helper_files(maintenance.BACKUP_UNIT), maintenance.PLATFORM}  # not written through save()
    assert writes - {tmp_path / '.env'} == known
    assert units <= {path.name for unit in maintenance.HELPERS for path in maintenance.unit_files(unit)}

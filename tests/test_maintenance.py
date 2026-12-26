"""Host maintenance commands against a real git checkout and database, with Docker, systemd and pip simulated."""
import datetime
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import time
from types import SimpleNamespace

from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import pytest

from dirigentenstab import maintenance
from dirigentenstab.store import Store

OLD, NEW = (maintenance.RELEASE_IMAGE + version for version in ('0.1.1', '0.1.2'))
SCHEMA = max(int(path.stem) for path in Path(maintenance.__file__).with_name('migrations').glob('*.sql'))
REAL_RUN, REAL_HEALTHY = maintenance.run, maintenance.healthy
SETTINGS = ('PUBLIC_ORIGIN=https://hub.example:3000\nCLOUDSTACK_GATEWAY=10.0.0.1\n'
            'CLOUDSTACK_URL=http://${CLOUDSTACK_GATEWAY}:8080/client/api\nSESSION_SECONDS=43200\n')
CALENDARS = {'01:00': (86400, 3600), '02:00': (86400, 7200), 'hourly': (3600, 0), '*-*-* 00/6:00:00': (21600, 0),
             'weekly': (7 * 86400, 4 * 86400)}  # interval and offset from the epoch, in UTC


def certificate(days=300):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'hub.example')])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=400))
            .not_valid_after(now + datetime.timedelta(days=days, hours=1)).sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()))


class Host:
    """What the commands act on. `releases` says per image: schema it migrates to, and whether it gets healthy."""

    def __init__(self, base):
        self.root, self.data, self.base = base / 'checkout', base / 'volume/_data', base
        self.releases = {OLD: (SCHEMA, True), NEW: (SCHEMA, True)}
        self.image, self.commands, self.owners, self.fail, self.interrupt = OLD, [], {}, set(), None
        self.mysql = ''
        self.active = {'dirigentenstab-gpu.socket', 'dirigentenstab-gpu.service',
                       'dirigentenstab-platform-watchdog.timer'}
        origin = base / 'origin.git'
        self.git('init', '-q', '--bare', '-b', 'main', str(origin), cwd=base)
        self.git('clone', '-q', str(origin), str(self.root), cwd=base)
        self.git('checkout', '-q', '-b', 'main')
        for key, value in (('user.name', 'Test'), ('user.email', 'test@example.com')):
            self.git('config', key, value)
        (self.root / '.gitignore').write_text('.env\n.work/\nsecrets/\n')
        (self.root / 'compose.yaml').touch()
        (self.root / 'dirigentenstab/migrations').mkdir(parents=True)
        (self.root / f'dirigentenstab/migrations/{SCHEMA:03}.sql').touch()
        (self.root / 'dirigentenstab/maintenance.py').write_text(maintenance.SOURCE)
        (self.root / 'scripts').mkdir()
        for name in ('platform_watchdog.py', 'platform-watchdog.service', 'platform-watchdog.timer',
                     'network_config.py', 'gpu_helper.py', 'admin.py'):
            (self.root / 'scripts' / name).touch()
        self.commits = [self.release('0.1.1'), self.release('0.1.2')]
        self.git('push', '-q', 'origin', 'main', '--tags')
        self.git('reset', '-q', '--hard', self.commits[0])
        self.git('tag', '-d', 'v0.1.2')

        (self.root / '.env').write_text(SETTINGS + f'IMAGE={OLD}\n')
        (self.root / 'secrets').mkdir()
        self.key, (cert, key) = Fernet.generate_key(), certificate()
        for name, content in (('master_key', self.key), ('tls.crt', cert), ('tls.key', key)):
            (self.root / 'secrets' / name).write_bytes(content)
        self.data.mkdir(parents=True)
        store = Store(str(self.database), str(self.root / 'secrets/master_key'))
        store.execute("INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) "
                      "VALUES('a1','Main','d1','acc','u1',?)", (store.seal({'apikey': 'k'}),))
        self.write('before')

    @property
    def database(self):
        return self.data / maintenance.DATABASE

    def git(self, *args, cwd=None):
        return subprocess.run(['git', *args], cwd=cwd or self.root, check=True, text=True,
                              stdout=subprocess.PIPE).stdout.strip()

    def release(self, version):
        (self.root / 'pyproject.toml').write_text(f'[project]\nversion = "{version}"\n')
        (self.root / 'scripts/platform_watchdog.py').write_text(version)
        self.git('add', '-A')
        self.git('commit', '-q', '-m', version)
        self.git('tag', f'v{version}')
        return self.git('rev-parse', 'HEAD')

    def query(self, sql, path=None):
        conn = sqlite3.connect(path or self.database)
        try:
            with conn:
                return [row[0] for row in conn.execute(sql)]
        finally:
            conn.close()

    def write(self, text):
        self.query(f"INSERT INTO audit(created,actor,operation,target,status) VALUES(0,'{text}','x','','ok')")

    def written(self, path=None):
        return self.query("SELECT actor FROM audit ORDER BY id", path)

    def schema(self):
        return self.query('PRAGMA user_version')[0]

    def env(self):
        return (self.root / '.env').read_text()

    def journal(self):
        path = self.root / '.work/maintenance.json'
        return json.loads(path.read_text()) if path.exists() else None

    def start(self):
        image = maintenance.env_values(self.env())['IMAGE']
        known, _ = self.releases[image]
        if self.schema() <= known:
            self.query(f'PRAGMA user_version={known}')
            self.write(image)
        self.image = image

    def healthy(self, origin):
        assert origin == 'https://hub.example:3000'
        if self.image is None:
            return False
        known, good = self.releases[self.image]
        return good and self.schema() <= known

    def run(self, *args, sudo=False, source=None, check=True, show=False):
        maintenance.stop_if_interrupted()
        args = [str(arg) for arg in args]
        line = ' '.join(args)
        if args[0] == 'git':
            return REAL_RUN(*args, check=check)
        if args[0] == sys.executable:  # a root step
            assert sudo and source == (self.root / 'dirigentenstab/maintenance.py').read_text()
            line = args[4]
            self.commands.append(line)
            result = maintenance.root_step(args[4], args[5])
        elif 'systemd-analyze' in args:
            if args[-1] not in CALENDARS:
                assert not check
                return None
            (interval, offset), after = CALENDARS[args[-1]], int(args[5].removeprefix('--base-time=@'))
            first = (after - offset) // interval * interval + offset
            return '\n'.join(f'{"Next elapse" if i == 1 else f"Iteration #{i}"}: '
                             f'{time.strftime("%a %Y-%m-%d %H:%M:%S UTC", time.gmtime(first + i * interval))}'
                             for i in range(1, 1 + int(args[4].removeprefix('--iterations='))))
        elif args[0] == 'mysql':
            assert sudo and args[1] == '-NBe'
            return self.mysql
        else:
            assert sudo == (args[:2] != ['systemctl', 'is-active'] and args[:2] != ['systemctl', 'is-failed']), line
            self.commands.append(line)
            result = ''
            if any(part in line for part in self.fail):
                if check:
                    raise maintenance.Problem(f'`{line}` failed (exit 1).')
                return None
            if line.startswith('docker volume inspect'):
                result = str(self.data)
            elif line.startswith('docker run'):
                result = str(self.releases[args[5]][0])
            elif line == 'docker compose stop app':
                self.image = None
            elif line == 'docker compose up -d --no-build app':
                self.start()
            elif line.startswith('systemctl is-active'):
                result = 'active' if args[2] in self.active else None
            elif line.startswith('systemctl is-failed'):
                result = None
            elif line.startswith('systemctl stop'):
                self.active.discard(args[2])
            elif line.startswith(('systemctl start', 'systemctl restart')):
                self.active.add(args[2])
            elif line.startswith('systemctl disable'):
                self.active.discard(args[4])
            elif 'install_gpu_helper.py' in line:
                # What the rule is about: the helper opens the database with this checkout's migrations.
                assert self.image == maintenance.env_values(self.env())['IMAGE']
                assert self.image.endswith(maintenance.checkout_version())
        if self.interrupt and self.interrupt in line:
            self.interrupt = None
            os.kill(os.getpid(), signal.SIGINT)
        maintenance.stop_if_interrupted()
        return result


@pytest.fixture
def host(tmp_path, monkeypatch):
    before = {number: signal.getsignal(number) for number in maintenance.SIGNALS}
    host = Host(tmp_path)
    monkeypatch.setattr(maintenance, 'ROOT', host.root)
    monkeypatch.setattr(maintenance, 'BACKUPS', tmp_path / 'backups')
    monkeypatch.setattr(maintenance, 'GPU_JOURNAL', tmp_path / 'gpu-control.db')
    monkeypatch.setattr(maintenance, 'PLATFORM_STATUS', tmp_path / 'status.json')
    monkeypatch.setattr(maintenance, 'SCHEDULE', tmp_path / 'state/backup-schedule.json')
    monkeypatch.setattr(maintenance, 'TRIGGERED', tmp_path / 'stamp')
    monkeypatch.setattr(maintenance, 'CLOUDSTACK', tmp_path / 'etc-cloudstack')
    monkeypatch.setattr(maintenance, 'UNITS', tmp_path / 'units')
    monkeypatch.setattr(maintenance, 'LIBEXEC', tmp_path / 'libexec')
    monkeypatch.setattr(maintenance, 'HEALTH_SECONDS', -1)
    monkeypatch.setattr(maintenance, 'GIB', 1024)  # the tests must not depend on this machine's free space
    monkeypatch.setattr(maintenance, 'run', host.run)
    monkeypatch.setattr(maintenance, 'healthy', host.healthy)
    monkeypatch.setattr(maintenance, 'latest_release', lambda: '0.1.2')
    monkeypatch.setattr(maintenance.time, 'sleep', lambda seconds: None)
    # Changing owners needs root: record it instead.
    monkeypatch.setattr(maintenance.os, 'chown', lambda path, uid, gid: host.owners.update({Path(path).name: uid}))
    monkeypatch.setattr(maintenance.os, 'fchown', lambda handle, uid, gid: host.owners.update(
        {Path(os.readlink(f'/proc/self/fd/{handle}')).name: uid}))
    yield host
    for number, handler in before.items():
        signal.signal(number, handler)


def release_lock():
    """The lock ends with the process; the tests share one."""
    for handle in Path('/proc/self/fd').iterdir():
        try:
            if handle.readlink() == maintenance.ROOT:
                os.close(int(handle.name))
        except OSError:
            pass


@pytest.fixture
def call(monkeypatch, capsys):
    def call(*args):
        monkeypatch.setattr(sys, 'argv', ['dirigentenstab', *map(str, args)])
        code = maintenance.main() or 0
        release_lock()
        return code, capsys.readouterr().out
    return call


def install_helpers(host):
    for path in ('units/dirigentenstab-gpu.service', 'libexec/dirigentenstab-platform-watchdog.py'):
        (host.base / path).parent.mkdir(exist_ok=True)
        (host.base / path).write_text('0.1.1')


def backup_file(host):
    [path] = (host.base / 'backups').glob('*.tar')
    return path


def assert_unchanged(host):
    assert f'IMAGE={OLD}' in host.env() and host.image == OLD
    assert host.git('rev-parse', 'HEAD') == host.commits[0]
    assert host.journal() is None


def test_without_a_command_the_app_runs(monkeypatch):
    from dirigentenstab import web
    monkeypatch.setattr(web, 'main', lambda: 'app')
    monkeypatch.setattr(sys, 'argv', ['dirigentenstab'])
    assert maintenance.main() == 'app'


def test_root_steps_run_the_started_source_in_a_separate_python(host, monkeypatch):
    """The real command line without sudo: source on stdin, JSON in and out, no access to the checkout's modules."""
    monkeypatch.setattr(maintenance, 'run', lambda *args, sudo, **options: REAL_RUN(*args, **options))
    facts = maintenance.as_root(maintenance.inspect, root=str(host.root), data=str(host.data), full=True)
    assert facts['schema'] == SCHEMA and facts['integrity'] == 'ok'
    with pytest.raises(maintenance.Problem, match='There is no database'):
        maintenance.as_root(maintenance.archive, root=str(host.root), data=str(host.base), target=str(host.base),
                            version=None, files=False, uid=0, gid=0)


def test_update_installs_the_release_and_then_the_host_tools(host, call):
    install_helpers(host)
    code, output = call('update')
    assert code == 0, output
    assert host.env() == SETTINGS + f'IMAGE={NEW}\n'
    assert host.image == NEW and host.git('rev-parse', 'HEAD') == host.commits[1]
    assert host.git('symbolic-ref', '--short', 'HEAD') == 'main'
    order = [next(i for i, line in enumerate(host.commands) if part in line)
             for part in ('docker pull', 'compose stop', 'archive', 'compose up', 'install_gpu_helper',
                          'install_platform_watchdog')]
    assert order == sorted(order)
    assert backup_file(host).stat().st_mode & 0o777 == 0o600
    assert host.journal() is None and host.git('status', '--porcelain') == ''
    assert call('update') == (0, 'Release 0.1.2 is already installed.\n')


def test_failed_migration_restores_image_and_database(host, call):
    install_helpers(host)
    host.releases[NEW] = SCHEMA + 1, False
    code, output = call('update')
    assert code == 1 and 'Back on ' + OLD in output
    assert_unchanged(host)
    assert host.schema() == SCHEMA and host.written() == ['before', OLD]
    [replaced] = (host.data.parent / 'maintenance').glob('replaced-*')
    assert str(replaced) in output
    assert host.written(replaced / maintenance.DATABASE) == ['before', NEW]
    assert not any('install_' in line for line in host.commands)
    assert 'dirigentenstab-gpu.service' in host.active
    # The database was swapped only while neither the app nor the helper could use it.
    swap = host.commands.index('swap')
    assert max(i for i, line in enumerate(host.commands[:swap]) if 'compose up' in line) < max(
        i for i, line in enumerate(host.commands[:swap]) if 'compose stop' in line)
    assert 'systemctl stop dirigentenstab-gpu.service' in host.commands[:swap]


def test_unhealthy_release_without_migration_keeps_the_database(host, call):
    host.releases[NEW] = SCHEMA, False
    code, output = call('update')
    assert code == 1 and 'kept as it is' in output
    assert_unchanged(host)
    assert host.written() == ['before', NEW, OLD]
    assert 'swap' not in host.commands


def test_way_back_is_the_installed_release_even_if_the_checkout_was_pulled(host, call):
    host.git('pull', '-q', '--ff-only', 'origin', 'main')
    host.releases[NEW] = SCHEMA, False
    assert call('update')[0] == 1
    assert_unchanged(host)


@pytest.mark.parametrize('failing', ['docker pull', 'docker volume inspect'])
def test_failed_check_changes_nothing(host, call, failing):
    host.fail = {failing}
    code, output = call('update')
    assert code == 1
    assert_unchanged(host)
    assert host.written() == ['before'] and not any('compose' in line for line in host.commands)
    assert not (host.base / 'backups').exists()


def test_update_refuses_local_changes_unhealthy_app_gpu_work_and_older_releases(host, call):
    assert 'older than the installed' in call('update', '0.1.0')[1]
    assert 'not a release version' in call('update', 'main')[1]
    (host.root / 'compose.yaml').write_text('changed')
    assert 'without local changes' in call('update')[1]
    host.git('checkout', '-q', 'compose.yaml')
    with sqlite3.connect(host.base / 'gpu-control.db') as conn:
        conn.execute("CREATE TABLE operations AS SELECT 'dispatching' AS phase")
    conn.close()
    assert 'GPU operation is unfinished' in call('update')[1]
    (host.base / 'gpu-control.db').unlink()
    host.releases[OLD] = SCHEMA, False
    assert 'does not answer' in call('update')[1]
    assert_unchanged(host)
    assert call('update', '--allow-unhealthy')[0] == 0


def test_failed_backup_starts_the_old_release_again(host, call):
    (host.root / 'secrets/tls.key').unlink()
    with pytest.MonkeyPatch.context() as patch:
        def full(**arguments):
            raise maintenance.Problem('No space left on device')
        patch.setitem(maintenance.ROOT_STEPS, 'archive', full)
        code, output = call('update')
    assert code == 1 and 'No space left' in output
    assert_unchanged(host)


@pytest.mark.parametrize('migrates', [True, False])
@pytest.mark.parametrize('good', [True, False])
def test_interruption_after_the_image_switch_is_continued(host, call, good, migrates):
    host.releases[NEW] = SCHEMA + migrates, good
    host.interrupt = 'compose up'
    code, output = call('update')
    assert code == 130 and 'Run `.venv/bin/dirigentenstab update` again' in output and str(backup_file(host)) in output
    assert host.journal()['phase'] == 'switch'
    code, output = call('update')
    if good:
        assert code == 0 and host.image == NEW and f'IMAGE={NEW}' in host.env() and host.journal() is None
    else:
        assert code == 1
        assert_unchanged(host)
    assert host.schema() == SCHEMA + (migrates and good)
    assert 'before' in host.written()


@pytest.mark.parametrize('step', ['docker pull', 'compose stop', 'archive'])
def test_interruption_before_the_switch_starts_over(host, call, step):
    host.interrupt = step
    code, _ = call('update')
    assert code == 130 and f'IMAGE={OLD}' in host.env()
    host.start()
    host.write('later')  # used again in between: the next backup must have it
    assert call('update')[0] == 0
    assert 'later' in host.written() and host.image == NEW


@pytest.mark.parametrize('step', ['compose stop', 'swap', 'compose up'])
def test_interrupted_way_back_is_continued(host, call, step, monkeypatch):
    host.releases[NEW] = SCHEMA + 1, False
    save = maintenance.save_journal

    def interrupt_rollback(journal, **changes):
        save(journal, **changes)
        if changes.get('phase') == 'rollback' and not changes.get('again'):
            host.interrupt = step
    monkeypatch.setattr(maintenance, 'save_journal', interrupt_rollback)
    assert call('update')[0] == 130
    monkeypatch.setattr(maintenance, 'save_journal', save)
    assert host.journal()['phase'] == 'rollback'
    code, output = call('update')
    assert code == 1 and 'Back on ' + OLD in output and 'replaced-' in output
    assert_unchanged(host)
    assert host.schema() == SCHEMA and host.written()[0] == 'before'


def test_failed_helper_keeps_the_healthy_release_and_can_be_retried(host, call):
    install_helpers(host)
    host.fail = {'install_gpu_helper'}
    code, output = call('update')
    assert code == 1 and 'The app runs 0.1.2' in output and host.image == NEW
    host.fail = set()
    host.commands.clear()
    assert call('update')[0] == 0 and host.journal() is None
    assert any('install_gpu_helper' in line for line in host.commands)
    assert not any('compose' in line for line in host.commands)


def test_update_gives_an_environment_made_by_root_to_the_owner(host, root_environment, monkeypatch):
    inside, outside = root_environment(host.root)
    installs = []

    def run(*args, sudo=False, **options):
        if host.root / '.venv/bin/pip' not in args:
            return host.run(*args, sudo=sudo, **options)
        installs.append(sudo)
    monkeypatch.setattr(maintenance, 'run', run)
    maintenance.refresh_host_tools({'action': 'update'})
    assert installs == [False, False]  # the requirements and the checkout itself, both as the owner
    assert {path.lstat().st_uid for path in inside} == {os.getuid()}
    assert {path.lstat().st_uid for path in outside} == {0}


def test_helper_goes_back_with_the_app(host, call):
    """The app fails only once the new helper runs: both return, the old helper after the old app is healthy."""
    install_helpers(host)
    host.releases[NEW] = SCHEMA + 1, True
    run = host.run

    def breaks(*args, **options):
        result = run(*args, **options)
        if 'install_gpu_helper' in str(args) and host.image == NEW:
            host.releases[NEW] = SCHEMA + 1, False
        return result
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(maintenance, 'run', breaks)
        assert call('update')[0] == 1
    assert_unchanged(host)
    assert sum('install_gpu_helper' in line for line in host.commands) == 2  # the simulation checks the order


def test_only_one_run_at_a_time(host, call):
    maintenance.lock()
    assert 'is running' in call('backup')[1]


def add_files(host):
    (host.data / 'guest-assets').mkdir()
    (host.data / 'guest-assets/manifest.json').write_text('{}')
    (host.data / 'transfers/a1').mkdir(parents=True)
    (host.data / 'transfers/a1/report.txt').write_text('kept')
    (host.data / 'transfers/a1/link').symlink_to('/etc/hostname')
    os.link(host.data / 'transfers/a1/report.txt', host.data / 'transfers/a1/twin.txt')


def test_backup_and_restore_round_trip(host, call):
    add_files(host)
    target = host.base / 'mine.tar'
    code, output = call('backup', target)
    assert code == 0 and 'master key' in output and 'guest-assets: ' in output
    assert target.stat().st_mode & 0o777 == 0o600 and host.image == OLD
    assert not any('compose' in line for line in host.commands)

    key = (host.root / 'secrets/master_key').read_bytes()
    host.write('after')
    (host.root / 'secrets/master_key').chmod(0o600)
    (host.root / 'secrets/master_key').write_bytes(b'lost')
    (host.data / 'transfers/a1/report.txt').write_text('changed')
    (host.root / '.env').write_text(SETTINGS.replace('43200', '1') + f'IMAGE={NEW}\n')
    code, output = call('restore', target, '--yes')
    assert code == 0, output
    assert host.written() == ['before', NEW]
    assert host.env() == SETTINGS + f'IMAGE={NEW}\n'  # settings from the backup, release as installed
    assert (host.root / 'secrets/master_key').read_bytes() == key
    assert (host.root / 'secrets/master_key').stat().st_mode & 0o777 == 0o400
    assert host.database.stat().st_mode & 0o777 == 0o600
    assert host.owners[maintenance.DATABASE] == host.owners['.master_key.new'] == host.owners['.tls.key.new'] == 10001
    assert host.owners['..env.new'] == host.root.stat().st_uid
    files = host.data / 'transfers/a1'
    assert (files / 'report.txt').read_text() == (files / 'twin.txt').read_text() == 'kept'
    assert not (files / 'link').is_symlink()
    [replaced] = (host.data.parent / 'maintenance').iterdir()
    assert host.written(replaced / maintenance.DATABASE) == ['before', 'after']
    assert (replaced / 'master_key').read_bytes() == b'lost'
    assert (replaced / 'files/transfers/a1/report.txt').read_text() == 'changed'
    assert host.journal() is None


def test_what_a_restore_replaced_can_be_restored(host, call):
    target = host.base / 'mine.tar'
    call('backup', target)
    host.write('after')
    conn = sqlite3.connect(host.database)  # an app that did not stop cleanly leaves its WAL behind
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute("INSERT INTO audit(created,actor,operation,target,status) VALUES(0,'in wal','x','','ok')")
    conn.commit()
    assert Path(f'{host.database}-wal').stat().st_size
    assert call('restore', target, '--yes')[0] == 0
    conn.close()
    [replaced] = (host.data.parent / 'maintenance').iterdir()
    code, output = call('restore', replaced, '--yes')
    assert code == 0, output
    assert host.written() == ['before', 'after', 'in wal', OLD]


def test_backup_can_leave_out_files(host, call):
    add_files(host)
    target = host.base / 'small.tar'
    assert 'left out' in call('backup', target, '--no-files')[1]
    with tarfile.open(target) as tar:
        assert sorted(tar.getnames()) == ['dirigentenstab.db', 'env', 'manifest.json', 'master_key', 'tls.crt',
                                          'tls.key']


def test_restore_asks_first(host, call, monkeypatch):
    target = host.base / 'mine.tar'
    call('backup', target)
    host.write('after')
    monkeypatch.setattr('builtins.input', lambda prompt: '')
    code, output = call('restore', target)
    assert code == 1 and 'Cancelled' in output
    assert host.written() == ['before', 'after'] and host.image == OLD
    assert not list((host.data.parent / 'maintenance').iterdir())


def test_interrupted_restore_is_repeated(host, call):
    target = host.base / 'mine.tar'
    call('backup', target)
    host.write('after')
    host.interrupt = 'compose stop'
    code, output = call('restore', target, '--yes')
    assert code == 130 and f'.venv/bin/dirigentenstab restore {target}' in output
    assert 'restore has to be finished' in call('update')[1]
    assert call('restore', target, '--yes')[0] == 0
    assert host.written() == ['before', OLD] and host.journal() is None


def rewrite(source, target, change):
    """Copy an archive, letting `change(contents)` edit {name: bytes or TarInfo}."""
    with tarfile.open(source) as tar:
        contents = {member.name: tar.extractfile(member).read() for member in tar.getmembers()}
    extra = change(contents) or []
    with tarfile.open(target, 'w') as tar:
        for name, content in [*contents.items(), *extra]:
            info = content if isinstance(content, tarfile.TarInfo) else tarfile.TarInfo(name)
            data = b'' if info is content else content
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return target


def link(name, kind, target='/etc/passwd'):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, target
    return name, info


def edit_database(host, sql):
    def change(contents):
        path = host.base / 'edited.db'
        path.write_bytes(contents[maintenance.DATABASE])
        host.query(sql, path)
        contents[maintenance.DATABASE] = path.read_bytes()
    return change


def damage(contents):
    data = bytearray(contents[maintenance.DATABASE])
    data[8192:] = b'\x55' * (len(data) - 8192)
    contents[maintenance.DATABASE] = bytes(data)


REFUSED = {
    'traversal': (lambda host: lambda contents: [('files/transfers/../../../../evil', b'x')], 'unexpected entry'),
    'absolute': (lambda host: lambda contents: [('/etc/evil', b'x')], 'unexpected entry'),
    'unknown name': (lambda host: lambda contents: [('files/other/x', b'x')], 'unexpected entry'),
    'symlink': (lambda host: lambda contents: [link('files/transfers/x', tarfile.SYMTYPE)], 'unexpected entry'),
    'hard link': (lambda host: lambda contents: [link('files/transfers/x', tarfile.LNKTYPE)], 'unexpected entry'),
    'device': (lambda host: lambda contents: [link('files/transfers/x', tarfile.CHRTYPE)], 'unexpected entry'),
    'key as a link': (lambda host: lambda contents: contents.update([link('master_key', tarfile.SYMTYPE)]),
                      'unexpected entry'),
    'repeated': (lambda host: lambda contents: [('env', b'IMAGE=x')], 'repeated'),
    'secret path': (lambda host: lambda contents: contents.update(
        env=contents['env'] + b'TLS_CERT_PATH=./dirigentenstab/web.py\n'), 'outside secrets/'),
    'other key': (lambda host: lambda contents: contents.update(master_key=Fernet.generate_key()),
                  'master key does not open'),
    'other certificate': (lambda host: lambda contents: contents.update({'tls.crt': certificate()[0]}),
                          'do not match'),
    'no database': (lambda host: lambda contents: contents.pop(maintenance.DATABASE) and None, 'no database'),
    'damaged database': (lambda host: damage, ''),
    'not a backup': (lambda host: lambda contents: contents.pop('manifest.json') and None, 'not a Dirigentenstab'),
    'newer schema': (lambda host: edit_database(host, f'PRAGMA user_version={SCHEMA + 1}'), 'Update first'),
}


@pytest.mark.parametrize('case', REFUSED)
def test_bad_archives_are_refused_before_anything_changes(host, call, case):
    make, message = REFUSED[case]
    call('backup', host.base / 'good.tar')
    bad = rewrite(host.base / 'good.tar', host.base / 'bad.tar', make(host))
    before = host.env(), host.written()
    host.commands.clear()
    code, output = call('restore', bad, '--yes')
    assert code == 1 and message in output, output
    assert (host.env(), host.written()) == before and host.journal() is None
    assert not any('compose' in line for line in host.commands)
    assert not list((host.data.parent / 'maintenance').iterdir())
    assert not list(host.base.rglob('evil'))


def test_rewritten_but_intact_archive_is_accepted(host, call):
    """The refusals above are about the edit, not about rewriting the archive."""
    call('backup', host.base / 'good.tar')
    assert call('restore', rewrite(host.base / 'good.tar', host.base / 'same.tar', lambda contents: None),
                '--yes')[0] == 0


def test_truncated_archive_is_refused(host, call):
    call('backup', host.base / 'good.tar')
    (host.base / 'bad.tar').write_bytes((host.base / 'good.tar').read_bytes()[:20000])
    assert call('restore', host.base / 'bad.tar', '--yes')[0] == 1
    assert host.image == OLD and host.written() == ['before']


@pytest.fixture
def network(host, monkeypatch):
    """Doctor's own requests: the served certificate and the CloudStack API."""
    class Reply(io.BytesIO):
        status = 200
    requests = []

    def urlopen(request, **options):
        requests.append(request)
        return Reply(b'{}')
    monkeypatch.setattr(maintenance.ssl, 'get_server_certificate', lambda address, timeout: certificate()[0].decode())
    monkeypatch.setattr(maintenance.urllib.request, 'urlopen', urlopen)
    return requests


def test_doctor_reports_a_good_installation(host, call, network, monkeypatch):
    monkeypatch.setattr(maintenance, 'latest_release', lambda: '0.1.1')
    call('backup')
    before = sorted(path for path in host.base.rglob('*') if '-shm' not in path.name and '-wal' not in path.name)
    code, output = call('doctor')
    assert code == 0 and 'fail' not in output and 'warn' not in output, output
    assert f'schema {SCHEMA}' in output and '0.1.1 is the latest' in output and 'integrity: ok' in output
    assert sorted(path for path in host.base.rglob('*')
                  if '-shm' not in path.name and '-wal' not in path.name) == before
    assert network[0].full_url.startswith('http://10.0.0.1:8080/client/api?')


def test_doctor_reports_failures_and_goes_on(host, call, network, monkeypatch):
    install_helpers(host)
    host.active.clear()
    host.image = None
    host.query(f'PRAGMA user_version={SCHEMA + 1}')
    (host.root / 'secrets/tls.crt').write_bytes(certificate(days=-2)[0])
    monkeypatch.setattr(maintenance.ssl, 'get_server_certificate', lambda *a, **k: certificate(days=10)[0].decode())
    (host.base / 'status.json').write_text(json.dumps({'updated': time.time(), 'healthy': False,
                                                       'issues': ['Host Disconnected']}))

    def unreachable(*args, **options):
        raise OSError('refused')
    monkeypatch.setattr(maintenance.urllib.request, 'urlopen', unreachable)
    code, output = call('doctor')
    assert code == 1
    for line in ('warn  Release: 0.1.1 installed, 0.1.2 available', 'fail  App: no answer',
                 'warn  Certificate at PUBLIC_ORIGIN: valid for 10', 'fail  CloudStack: API not reachable',
                 'fail  GPU helper: its socket', 'warn  GPU helper: not the version', 'fail  Platform watchdog: its timer',
                 'warn  Platform watchdog: reports: Host Disconnected', 'fail  Database: schema',
                 'fail  Certificate file: valid for -', 'warn  Backups: none'):
        assert line in output, output


def test_certificate_dates_are_read_with_ubuntus_older_cryptography(monkeypatch):
    """`python3 -m dirigentenstab.maintenance` runs without the virtual environment, with version 41."""
    end = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) + datetime.timedelta(days=9, hours=1)
    monkeypatch.setattr(x509, 'load_pem_x509_certificate', lambda pem: SimpleNamespace(not_valid_after=end))
    assert maintenance.days_left('') == 9


def test_doctor_reports_low_resources(host, call, network, monkeypatch):
    install_helpers(host)
    monkeypatch.setattr(maintenance, 'latest_release', lambda: '0.1.1')
    low = 'Host memory low: 1.0 GB available, limit 3.2 GB'
    (host.base / 'status.json').write_text(json.dumps({'updated': time.time(), 'healthy': False, 'issues': [low]}))
    assert f'warn  Platform watchdog: reports: {low}' in call('doctor')[1]


def test_doctor_works_when_everything_is_missing(host, call, monkeypatch):
    (host.root / '.env').unlink()
    host.fail = {'docker'}

    def offline():
        raise maintenance.Problem('offline')
    monkeypatch.setattr(maintenance, 'latest_release', offline)
    code, output = call('doctor')
    assert code == 1 and 'Cannot read' in output and 'Docker does not answer' in output
    code, output = call('doctor', '--no-sudo')
    assert code == 1 and 'they need sudo' in output


def test_doctor_points_to_an_unfinished_update(host, call, network):
    host.interrupt = 'compose up'
    call('update')
    assert 'Run `.venv/bin/dirigentenstab update` again' in call('doctor')[1]


def test_requests_say_nothing_about_the_installation(monkeypatch):
    requests = []

    def urlopen(request, **options):
        requests.append(request)
        return io.BytesIO(b'{"tag_name": "v1.2.3"}')
    monkeypatch.setattr(maintenance.urllib.request, 'urlopen', urlopen)
    assert maintenance.latest_release() == '1.2.3'
    assert requests[0].headers == {'User-agent': 'release-check'} and requests[0].data is None


def test_health_needs_the_apps_own_answer(monkeypatch):
    for body, good in ((b'{"status": "ok"}', True), (b'<html>proxy</html>', False), (b'[]', False)):
        monkeypatch.setattr(maintenance.urllib.request, 'urlopen', lambda *a, body=body, **k: io.BytesIO(body))
        assert REAL_HEALTHY('https://hub.example') is good


def test_output_into_a_closed_pipe_is_no_error():
    """As in `dirigentenstab schedule | head -3`."""
    reader, writer = os.pipe()
    os.close(reader)
    done = subprocess.run([sys.executable, '-c', 'from dirigentenstab.maintenance import say; say("one"); say("two")'],
                          stdout=writer, stderr=subprocess.PIPE, text=True, cwd=Path(maintenance.__file__).parents[1])
    os.close(writer)
    assert (done.returncode, done.stderr) == (0, '')


def test_env_values_resolve_references_and_quotes():
    assert maintenance.env_values('# A=1\nA=x # note\nexport B="${A} y"\nC=it\'s\nD=\n') == {
        'A': 'x', 'B': 'x y', 'C': "it's", 'D': ''}


@pytest.fixture
def folder(host):
    (host.base / 'units').mkdir(exist_ok=True)
    path = host.base / 'mnt'
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def due(host, monkeypatch, capsys):
    """What systemd starts: the installed copy's `scheduled`, as root. The variable stays set for later starts by hand."""
    def due(timer=False):
        if timer:
            maintenance.TRIGGERED.touch()
            os.utime(maintenance.TRIGGERED, (maintenance.time.time(),) * 2)
        with monkeypatch.context() as patch:
            patch.setattr(sys, 'argv', ['-', 'scheduled', '{}'])
            patch.setenv('TRIGGER_UNIT', 'dirigentenstab-backup.timer')
            code = maintenance.root_main()
        release_lock()
        return code, capsys.readouterr().out
    return due


def made(folder):
    return sorted(path.name for path in folder.glob('dirigentenstab-scheduled-*.tar'))


def state(host):
    return json.loads((host.base / 'state/backup-schedule.json').read_text())


def test_schedule_is_installed_changed_shown_and_removed(host, call, folder, due):
    output = call('schedule')[1]
    assert 'There is no schedule' in output
    assert '.venv/bin/dirigentenstab schedule 01:00 --to /mnt/backup/dirigentenstab ' in output  # as in docs/BACKUP.md
    assert 'Name the folder' in call('schedule', '01:00')[1]
    code, output = call('schedule', '01:00', '--to', folder)
    assert code == 0, output
    assert 'reaches back about 7.0 days' in output and 'none yet' in output and 'contain the master key' in output
    assert 'databases are not on this host' in output
    timer, service = (host.base / f'units/dirigentenstab-backup.{kind}' for kind in ('timer', 'service'))
    program = host.base / 'libexec/dirigentenstab-backup.py'
    assert 'OnCalendar=01:00\nPersistent=true\n' in timer.read_text()
    assert f'RequiresMountsFor={folder}\n' in service.read_text()
    # The unattended run executes the root-owned copy and nothing from the checkout.
    assert f'StandardInput=file:{program}\n' in service.read_text() and str(host.root) not in service.read_text()
    assert '\nUser=root\n' in service.read_text()  # or there is no HOME, and mysqldump misses root's .my.cnf
    assert program.read_text() == maintenance.SOURCE and program.stat().st_mode & 0o777 == 0o644
    assert host.owners['.dirigentenstab-backup.py.new'] == host.owners['.dirigentenstab-backup.service.new'] == 0
    assert (host.base / 'state/backup-schedule.json').stat().st_mode & 0o777 == 0o600
    assert 'dirigentenstab-backup.timer' in host.active

    assert due()[0] == 0
    code, output = call('schedule', '*-*-* 00/6:00:00', '--keep', '4')
    assert code == 0 and 'reaches back about 24 hours' in output and made(folder)[0] in output
    assert 'OnCalendar=*-*-* 00/6:00:00\n' in timer.read_text() and state(host)['target'] == str(folder)
    host.active.discard('dirigentenstab-backup.timer')
    assert 'is not active' in call('schedule')[1]

    other = host.base / 'other'
    other.mkdir(mode=0o700)
    assert call('schedule', 'hourly', '--to', other)[0] == 0
    assert state(host)['keep'] == 4 and made(folder) and not (folder / maintenance.MARKER).exists()
    code, output = call('schedule', 'off')
    assert code == 0 and str(other) in output and 'dirigentenstab-backup.timer' not in host.active
    assert not any(path.exists() for path in (timer, service, program, host.base / 'state/backup-schedule.json'))
    assert made(folder) and 'There is no schedule' in call('schedule', 'off')[1]


@pytest.mark.parametrize('arguments, message', [
    (['nonsense', '--to', 'mnt'], 'does not understand'), (['01:00', '--to', 'missing'], 'does not exist'),
    (['01:00', '--to', 'open'], 'nobody else can write'), (['01:00', '--to', 'link'], 'not a link'),
    (['01:00', '--to', 'mnt', '--keep', '0'], 'at least 1'), (['01:00', '--to', 'a b'], 'without spaces'),
    (['--keep', '3'], 'Give the time')])
def test_bad_schedules_are_refused_before_anything_is_installed(host, call, folder, arguments, message, monkeypatch):
    (host.base / 'open').mkdir()
    (host.base / 'open').chmod(0o777)
    (host.base / 'link').symlink_to(folder)
    monkeypatch.chdir(host.base)
    code, output = call('schedule', *arguments)
    assert code == 1 and message in output, output
    assert not (host.base / 'libexec').exists() and not list((host.base / 'units').iterdir())
    assert not list(folder.iterdir()) and not (host.base / 'state').exists()


def test_retention_deletes_only_the_schedules_own_archives(host, call, folder, due):
    call('schedule', '01:00', '--to', folder, '--keep', '2')
    own = [f'dirigentenstab-scheduled-20260101T00000{i}000000Z.tar' for i in range(4)]
    foreign = ['dirigentenstab-20260101T000000000000Z.tar', 'mine.tar', 'dirigentenstab-scheduled-20260101.tar',
               f'{own[0]}.part', f'copy-{own[0]}']
    for name in (*own[:3], *foreign):
        (folder / name).write_text('x')
        (folder / name).chmod(0o600)
    (folder / own[3]).symlink_to(folder / 'mine.tar')
    killed = folder / f'{maintenance.SCRATCH}abcdefgh'
    killed.mkdir(mode=0o700)
    (killed / 'archive').write_text('half')
    code, output = due()
    assert code == 0, output
    assert not killed.exists() and own[0] in output and own[1] in output
    left = {path.name for path in folder.iterdir()}
    [new] = left - {*foreign, *own, maintenance.MARKER}
    assert left == {new, own[2], own[3], *foreign, maintenance.MARKER}
    assert (folder / new).stat().st_mode & 0o777 == 0o600 and state(host)['last']['path'] == str(folder / new)


def test_new_archive_is_kept_even_if_the_clock_went_back(host, call, folder, due):
    call('schedule', '01:00', '--to', folder, '--keep', '1')
    (folder / 'dirigentenstab-scheduled-20990101T000000000000Z.tar').write_text('x')
    (folder / 'dirigentenstab-scheduled-20990101T000000000000Z.tar').chmod(0o600)
    assert due()[0] == 0
    assert [str(folder / name) for name in made(folder)] == [state(host)['last']['path']]


def failing(host, folder, monkeypatch, how):
    if how == 'space':
        usage = shutil.disk_usage(folder)
        monkeypatch.setattr(maintenance.shutil, 'disk_usage', lambda path: usage._replace(free=2000))
    elif how == 'unmounted':  # the empty mount point under the drive
        folder.rename(host.base / 'drive')
        folder.mkdir(mode=0o700)
    elif how == 'other owner':
        folder.chmod(0o777)
    elif how == 'docker':
        host.fail = {'docker volume'}
    elif how == 'damaged archive':
        read = tarfile.TarFile.addfile

        def addfile(tar, info, file=None):
            if info.name == maintenance.DATABASE:
                file = io.BytesIO(b'x' * info.size)
            return read(tar, info, file)
        monkeypatch.setattr(maintenance.tarfile.TarFile, 'addfile', addfile)


@pytest.mark.parametrize('how, message', [
    ('space', 'Not enough free disk space'), ('unmounted', 'Is its drive mounted?'),
    ('other owner', 'Is its drive mounted?'), ('docker', 'Docker does not answer'),
    ('damaged archive', 'could not be read back')])
def test_failed_run_deletes_and_leaves_nothing(host, call, folder, due, monkeypatch, how, message):
    call('schedule', '01:00', '--to', folder, '--keep', '1')
    assert due()[0] == 0
    before, good = made(folder), state(host)
    failing(host, folder, monkeypatch, how)
    code, output = due()
    assert code == 1 and message in output, output
    assert made(folder if how != 'unmounted' else host.base / 'drive') == before
    assert not list(folder.glob('.dirigentenstab-????????')) and (how != 'unmounted' or not list(folder.iterdir()))
    assert state(host)['last'] == good['last'] and state(host)['overdue'] == good['overdue']
    assert message in state(host)['error']['text']


def test_half_archive_is_never_visible_under_its_final_name(host, call, folder, due, monkeypatch):
    call('schedule', '01:00', '--to', folder)
    seen, check = [], maintenance.check_archive

    def checking(path, database):
        seen.append((made(folder), path.relative_to(folder).parts[0].startswith('.dirigentenstab-')))
        check(path, database)
    monkeypatch.setattr(maintenance, 'check_archive', checking)
    assert due()[0] == 0
    assert seen == [([], True)] and len(made(folder)) == 1

    def killed(path, database):
        os.kill(os.getpid(), signal.SIGTERM)
    monkeypatch.setattr(maintenance, 'check_archive', killed)
    assert due()[0] == 130  # systemd stops the unit, for example at shutdown
    assert len(made(folder)) == 1 and not list(folder.glob('.dirigentenstab-????????'))


@pytest.fixture
def cloudstack(host, monkeypatch):
    for name, content in (('management/db.properties', 'db.cloud.host=localhost\ndb.cloud.password=hidden\n'),
                          ('management/key', 'k'), ('agent/agent.properties', 'zone=1\n')):
        path = host.base / 'etc-cloudstack' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    host.mysql = 'cloud\t1000\ncloud_usage\t200'
    tool = host.base / 'bin/mysqldump'
    tool.parent.mkdir()
    tool.write_text(f'#!/bin/sh\necho "$@" > {host.base}/dump-arguments\necho "CREATE DATABASE cloud;"\n'
                    'echo "-- Dump completed on 2026-12-22"\n')
    tool.chmod(0o755)
    monkeypatch.setenv('PATH', f'{tool.parent}:{os.environ["PATH"]}')
    return tool


def test_archive_with_cloudstack_restores_the_app_only(host, call, folder, due, cloudstack):
    add_files(host)
    assert 'databases and settings are included' in call('schedule', '01:00', '--to', folder)[1]
    code, output = due()
    assert code == 0 and 'hidden' not in output, output
    arguments = (host.base / 'dump-arguments').read_text().split()
    assert '--single-transaction' in arguments and arguments[-3:] == ['--databases', 'cloud', 'cloud_usage']
    [name] = made(folder)
    with tarfile.open(folder / name) as tar:
        names = tar.getnames()
        assert {'cloudstack/databases.sql', 'cloudstack/etc/management/key', 'cloudstack/etc/agent/agent.properties',
                'files/guest-assets/manifest.json', 'files/transfers/a1/report.txt', 'env', 'master_key'} <= set(names)
        assert tar.extractfile('cloudstack/databases.sql').read().startswith(b'CREATE DATABASE')
    host.write('after')
    code, output = call('restore', folder / name, '--yes')
    assert code == 0 and "CloudStack's databases" in output, output
    assert host.written() == ['before', OLD]
    assert (host.data / 'transfers/a1/report.txt').read_text() == 'kept'
    assert not list(host.data.parent.rglob('databases.sql')) and not list(host.data.parent.rglob('agent.properties'))


@pytest.mark.parametrize('script', ['echo half', 'echo "-- Dump completed"; exit 2'])
def test_incomplete_cloudstack_dump_fails_the_run(host, call, folder, due, cloudstack, script):
    call('schedule', '01:00', '--to', folder)
    cloudstack.write_text(f'#!/bin/sh\n{script}\n')
    code, output = due()
    assert code == 1 and 'mysqldump did not finish' in output and not made(folder)


def test_cloudstack_with_a_remote_database_is_left_out(host, call, folder, due, cloudstack):
    (host.base / 'etc-cloudstack/management/db.properties').write_text('db.cloud.host=10.0.0.9\n')
    call('schedule', '01:00', '--to', folder)
    code, output = due()
    assert code == 0 and 'not on this host' in output
    with tarfile.open(folder / made(folder)[0]) as tar:
        assert not any(name.startswith('cloudstack') for name in tar.getnames())


def test_a_run_never_starts_beside_another_or_makes_up_for_one_due_meanwhile(host, call, folder, due, monkeypatch):
    call('schedule', 'hourly', '--to', folder)
    clock = [0]
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'argv', ['-', 'scheduled', '{}'])
        patch.setattr(maintenance.time, 'monotonic', lambda: clock[0])
        patch.setattr(maintenance.time, 'sleep', lambda seconds: clock.append(clock.pop() + seconds))
        maintenance.lock()
        with pytest.raises(maintenance.Problem, match='is running'):
            maintenance.lock()  # the interactive commands do not wait
        assert clock == [0] and maintenance.root_main() == 1
        assert clock == [3600] and not made(folder) and 'error' not in state(host)
        release_lock()
    # systemd (before 257) starts the unit again as soon as a run that took longer than the interval has ended.
    now = 1_800_000_000 // 3600 * 3600 + 600
    monkeypatch.setattr(maintenance.time, 'time', lambda: now)
    assert due(timer=True)[0] == 0
    now += 1
    assert due()[0] == 0 and len(made(folder)) == 2  # started by hand
    now += 1
    assert 'Skipped' in due(timer=True)[1] and len(made(folder)) == 2
    now += 1
    assert due()[0] == 0 and len(made(folder)) == 3  # by hand after a skipped one
    now += 3600
    assert due(timer=True)[0] == 0 and len(made(folder)) == 4


@pytest.mark.parametrize('calendar, hours', [('hourly', 6), ('*-*-* 00/6:00:00', 13), ('01:00', 49),
                                             ('weekly', 14 * 24 + 1)])
def test_a_backup_is_overdue_after_two_missed_runs(host, calendar, hours):
    interval, offset = CALENDARS[calendar]
    good = 2000 * 7 * 86400 + offset
    assert maintenance.overdue_after(calendar, good) == good + hours * 3600


@pytest.mark.parametrize('again', ['       Iter. #2:', '   Iteration #2:'])
@pytest.mark.parametrize('local', [True, False])
def test_next_runs_from_recorded_outputs(monkeypatch, again, local):
    """As printed by systemd 255, and with the label from the source of 252; the expression's own date is no run."""
    lines = ['  Original form: Fri 2027-1-1 0/12:0 UTC', 'Normalized form: Fri 2027-01-01 00/12:00:00 UTC']
    for label, here, utc in (('    Next elapse:', 'Fri 2027-01-01 01:00:00 CET', 'Fri 2027-01-01 00:00:00 UTC'),
                             (again, 'Fri 2027-01-01 13:00:00 CET', 'Fri 2027-01-01 12:00:00 UTC')):
        lines += [f'{label} {here}', f'       (in UTC): {utc}'] if local else [f'{label} {utc}']
        lines.append('       From now: 1 week 2 days left')
    monkeypatch.setattr(maintenance, 'run', lambda *args, **options: '\n'.join(lines))
    assert maintenance.next_runs('Fri 2027-1-1 0/12:0 UTC', 0, 2) == [1798761600, 1798804800]
    lines[1:] = ['Normalized form: Fri 2027-01-01 00:00:00 UTC', '    Next elapse: never']
    assert maintenance.next_runs('Fri 2027-1-1 UTC', 0, 2) == []


@pytest.mark.skipif(not shutil.which('systemd-analyze'), reason='needs systemd')
@pytest.mark.parametrize('zone, first', [('UTC', 1798765200), ('Europe/Berlin', 1798761600),
                                         ('Europe/London', 1798765200), ('Atlantic/Reykjavik', 1798765200)])
def test_next_runs_are_read_from_systemd(monkeypatch, zone, first):
    monkeypatch.setenv('TZ', zone)
    assert maintenance.next_runs('01:00', 1798750000, 2) == [first, first + 86400]
    assert maintenance.next_runs('2020-01-01', 1798750000, 2) == []
    assert maintenance.next_runs('Fri 2027-01-01 00:00:00 UTC', 1798750000, 2) == [1798761600]
    with pytest.raises(maintenance.Problem, match='does not understand'):
        maintenance.next_runs('nonsense', 0, 1)


def test_doctor_shows_the_scheduled_backup(host, call, network, folder, due, monkeypatch):
    monkeypatch.setattr(maintenance, 'latest_release', lambda: '0.1.1')
    assert 'ok    Scheduled backup: none set up' in call('doctor')[1]
    call('schedule', '01:00', '--to', folder)
    assert due()[0] == 0
    code, output = call('doctor')
    assert code == 0 and 'warn' not in output and 'ok    Scheduled backup: last good one' in output, output
    host.fail = {'docker volume'}
    due()
    host.fail = set()
    code, output = call('doctor')
    assert code == 0 and 'warn  Scheduled backup: the run of' in output, output
    later = time.time() + 3 * 86400
    monkeypatch.setattr(maintenance.time, 'time', lambda: later)
    code, output = call('doctor')
    assert code == 1 and 'fail  Scheduled backup: overdue, last good one' in output, output
    assert 'the backup is overdue' in call('schedule')[1]


def test_a_scheduled_run_waits_for_another_command(host, call, folder, due, monkeypatch):
    call('schedule', '01:00', '--to', folder)

    def other():
        handle = os.open(host.root, os.O_RDONLY)
        fcntl.flock(handle, fcntl.LOCK_EX)
        return handle
    handle = other()
    monkeypatch.setattr(maintenance.time, 'sleep', lambda seconds: os.close(handle))
    assert due()[0] == 0 and len(made(folder)) == 1
    handle = other()

    def removed(seconds):
        (host.base / 'state/backup-schedule.json').unlink()
        os.close(handle)
    monkeypatch.setattr(maintenance.time, 'sleep', removed)
    code, output = due()
    assert code == 0 and 'was removed' in output and len(made(folder)) == 1
    assert not (host.base / 'state/backup-schedule.json').exists()


def test_a_release_without_schedules_leaves_the_installed_one(host, call, folder, capsys):
    """`update` can go to an older one when IMAGE is not a release, and a rollback when the checkout was pulled."""
    call('schedule', '01:00', '--to', folder)
    (host.root / 'dirigentenstab/maintenance.py').write_text('# release 0.1.44\n')
    maintenance.refresh_host_tools({'action': 'update'})
    assert 'has no scheduled backup' in capsys.readouterr().out and 'dirigentenstab-backup.timer' in host.active
    assert (host.base / 'libexec/dirigentenstab-backup.py').read_text() == maintenance.SOURCE


def test_update_brings_the_installed_copy_to_the_release(host, call, folder):
    call('schedule', '01:00', '--to', folder)
    folder.rename(host.base / 'unmounted')  # must not stop an update
    program = host.base / 'libexec/dirigentenstab-backup.py'
    program.write_text('old')
    before = state(host)
    code, output = call('update')
    assert code == 0 and 'Updating the scheduled backup' in output, output
    assert program.read_text() == maintenance.SOURCE and state(host) == before

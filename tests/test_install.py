"""Install and upgrade safety: recovery commands, pre-migration copies, release image and certificate."""
import datetime
import ipaddress
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import create_autospec

from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import pytest

import admin
import configure_app
from dirigentenstab.auth import Auth
from dirigentenstab.runtime import Runtime
from dirigentenstab.service import Service
from dirigentenstab import store as store_module
from dirigentenstab.store import Store

ROOT = Path(__file__).resolve().parents[1]
LATEST = max(int(path.stem) for path in (ROOT / 'dirigentenstab/migrations').glob('*.sql'))


@pytest.fixture
def database(tmp_path):
    (tmp_path / 'master').write_bytes(Fernet.generate_key())
    return tmp_path / 'app.db', str(tmp_path / 'master')


def set_version(path, version):
    with sqlite3.connect(path) as conn:
        conn.execute(f'PRAGMA user_version={version}')
    conn.close()


def copies(path):
    return sorted(path.parent.glob(path.name + '.backup-*'))


@pytest.mark.parametrize('command', [*admin.COMMANDS, 'repair-provisioning in an existing domain'])
def test_every_recovery_command_runs(command, database, tmp_path, monkeypatch):
    command, existing_domain = command.split()[0], ' ' in command
    store = Store(str(database[0]), database[1])
    store.execute("INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials) "
                  "VALUES('a1','Main','d1','acc','u1',?)", (store.seal({}),))
    store.execute("INSERT INTO legacy_agent_credentials(agent_id,credentials) VALUES('a1',?)", (store.seal({}),))
    store.execute("INSERT INTO vm_deployments(id,agent_id,name,params,phase,updated) "
                  "VALUES('op1','a1','vm',?,'failed',0)", (store.seal({}),))
    store.execute("INSERT INTO provisioning(id,parent_id,name,model,instructions,updated,domain_id,existing_domain) "
                  "VALUES('op2','a1','child','','',0,'d2',?)", (existing_domain,))
    app = create_autospec(Service, instance=True)
    app.store = store
    app.cloud_client.return_value.raw.return_value = {}
    app.human_call.return_value = {'listDomains': None, 'domain': [{'id': 'd1'}],
                                   'template': [{'id': 'x', 'name': 't', 'isready': True, 'hypervisor': 'KVM'}]}
    # Autospec keeps the real signatures, so a call with wrong arguments fails here as it would in production.
    auth = create_autospec(Auth, instance=True)
    auth.login.return_value = ('token', None)
    auth.identity.return_value = {'userid': 'root', 'type': 1}
    reconcile = create_autospec(Runtime.reconcile)
    monkeypatch.setattr(admin, 'Auth', lambda service: auth)
    monkeypatch.setattr(Runtime, 'reconcile', reconcile)
    monkeypatch.setattr(admin, 'service', lambda: app)
    monkeypatch.setattr(admin.os, 'geteuid', lambda: 0)
    login = tmp_path / 'login.json'
    login.write_text(json.dumps({'username': 'admin', 'password': 'synthetic'}))
    login.chmod(0o600)
    identifier = {'resolve-rejection': 'op1', 'repair-provisioning': 'op2', 'approve-template': 'x',
                  'repair-execution': 'op1'}.get(command, 'a1')
    monkeypatch.setattr('sys.argv', ['admin.py', command, identifier, '--login-file', str(login),
                                     '--confirmed-rejection', '--key-id', 'k', '--deployment-id', 'op1'])
    admin.main()
    if command == 'repair-provisioning':
        assert app.add_domain_agent.await_count == existing_domain and app.create_subgroup.await_count == (not existing_domain)
    if auth.login.await_count:
        auth.revoke.assert_awaited_once_with('token')


def test_fresh_and_current_databases_are_not_copied(database):
    Store(str(database[0]), database[1])
    Store(str(database[0]), database[1])
    assert not copies(database[0])


def test_pending_migration_copies_the_database_first(database):
    path, key = database
    Store(str(path), key).execute("INSERT INTO audit(created,actor,operation,target,status) "
                                  "VALUES(0,'kept','x','','ok')")
    # Re-applying only the newest migration must be harmless for this test, so pretend it adds nothing.
    set_version(path, LATEST - 1)
    with pytest.MonkeyPatch.context() as patch:
        read_text = Path.read_text
        patch.setattr(Path, 'read_text', lambda self, *a, **k: '' if self.suffix == '.sql' else read_text(self, *a, **k))
        store = Store(str(path), key)
    assert store.one('PRAGMA user_version')['user_version'] == LATEST
    [copy] = copies(path)
    assert copy.stat().st_mode & 0o777 == 0o600
    conn = sqlite3.connect(copy)
    assert conn.execute('PRAGMA user_version').fetchone()[0] == LATEST - 1
    assert conn.execute('SELECT actor FROM audit').fetchone()[0] == 'kept'
    conn.close()


def test_failed_copy_migrates_nothing(database, monkeypatch):
    path, key = database
    Store(str(path), key)
    set_version(path, LATEST - 1)

    def full(*args):
        raise OSError('No space left on device')

    monkeypatch.setattr(store_module.os, 'fsync', full)
    with pytest.raises(RuntimeError, match='nothing was changed'):
        Store(str(path), key)
    conn = sqlite3.connect(path)
    assert conn.execute('PRAGMA user_version').fetchone()[0] == LATEST - 1
    conn.close()
    assert not copies(path)


OPEN_TOGETHER = """
import sys, time
from dirigentenstab import store
copy = store.backup_database
store.backup_database = lambda path: (time.sleep(0.5), copy(path))[1]  # the others arrive meanwhile
print('ready', flush=True)
sys.stdin.readline()
store.Store(sys.argv[1], sys.argv[2])
"""


@pytest.mark.parametrize('version', [0, 9])
def test_processes_starting_together_migrate_once(database, version):
    path, key = database
    if version:
        with sqlite3.connect(path) as conn:
            for file in sorted((ROOT / 'dirigentenstab/migrations').glob('*.sql'))[:version]:
                conn.executescript(file.read_text())
        conn.close()
        set_version(path, version)
    processes = [subprocess.Popen([sys.executable, '-c', OPEN_TOGETHER, str(path), key], cwd=ROOT, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(4)]
    for process in processes:
        assert process.stdout.readline() == 'ready\n'
    for process in processes:
        process.stdin.write('go\n')
        process.stdin.flush()
    results = [process.communicate(timeout=60)[1] for process in processes]
    assert [process.returncode for process in processes] == [0] * 4, results
    assert Store(str(path), key).one('PRAGMA user_version')['user_version'] == LATEST
    assert [copy.name.rsplit('-v', 1)[1] for copy in copies(path)] == ([str(version)] if version else [])


def test_a_failed_migration_changes_nothing_and_the_next_start_repeats_it(database, monkeypatch):
    path, key = database
    Store(str(path), key)
    set_version(path, LATEST - 2)  # two are pending: the first works, the second does not
    read_text = Path.read_text
    texts = {f'{LATEST - 1:03}.sql': 'CREATE TABLE added(id);', f'{LATEST:03}.sql': 'CREATE TABLE broken(;'}
    monkeypatch.setattr(Path, 'read_text', lambda self, *a, **k: texts.get(self.name) or read_text(self, *a, **k))
    with pytest.raises(sqlite3.OperationalError):
        Store(str(path), key)
    with sqlite3.connect(path) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == LATEST - 2
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='added'").fetchone()
    conn.close()
    texts[f'{LATEST:03}.sql'] = 'CREATE TABLE repaired(id);'
    assert Store(str(path), key).one("SELECT count(*) AS n FROM sqlite_master WHERE name IN ('added','repaired')")['n'] == 2


def test_newer_database_is_refused_unchanged(database):
    path, key = database
    Store(str(path), key)
    set_version(path, LATEST + 1)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='newer than this Dirigentenstab release'):
        Store(str(path), key)
    assert path.read_bytes() == before and not copies(path)


def test_copies_are_bounded_and_repeated_attempts_keep_the_older_versions(database):
    path, key = database
    Store(str(path), key)
    for version in (1, 2, 3, 4):
        set_version(path, version)
        store_module.backup_database(path)
    for _ in range(5):  # a migration failing over and over
        newest = store_module.backup_database(path)
    assert [copy.name.rsplit('-v', 1)[1] for copy in copies(path)] == ['2', '3', '4']
    assert newest in copies(path)


def test_setup_points_image_at_the_checkout_release(tmp_path, monkeypatch):
    monkeypatch.setattr(configure_app, 'ROOT', tmp_path)
    (tmp_path / 'pyproject.toml').write_text('[project]\nversion = "1.2.10"\n')
    env = tmp_path / '.env'
    release = configure_app.RELEASE_IMAGE
    for before, after in (('IMAGE=\n', release + '1.2.10'), ('', release + '1.2.10'),
                          (f'IMAGE={release}1.2.9\n', release + '1.2.10'),
                          (f'IMAGE={release}1.3.0\n', release + '1.3.0'), ('IMAGE=own:dev\n', 'own:dev')):
        env.write_text('A=1\n' + before)
        configure_app.match_image(env)
        assert configure_app.dotenv_values(env) == {'A': '1', 'IMAGE': after}


def test_release_version_is_only_written_in_pyproject():
    # A second literal would silently go stale at the next version bump.
    for name in ('compose.yaml', '.env.example'):
        assert configure_app.RELEASE_IMAGE not in (ROOT / name).read_text(), name


def make_certificate(tmp_path, days, extra=False):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'hub.example')])
    names = x509.SubjectAlternativeName([x509.DNSName('hub.example'),
                                         x509.IPAddress(ipaddress.ip_address('127.0.0.1'))])
    now = datetime.datetime.now(datetime.UTC)
    builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
               .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=400))
               .not_valid_after(now + datetime.timedelta(days=days)).add_extension(names, critical=False))
    if extra:  # as `openssl req -x509` produces it: an operator's certificate
        builder = builder.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
    cert_path, tls_path = tmp_path / 'tls.crt', tmp_path / 'tls.key'
    cert_path.write_bytes(builder.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))
    tls_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_path, tls_path, names


@pytest.mark.parametrize(('days', 'extra', 'renewed'), [(10, False, True), (-1, False, True),
                                                       (90, False, False), (10, True, False)])
def test_only_setups_expiring_certificate_is_renewed(tmp_path, monkeypatch, capsys, days, extra, renewed):
    monkeypatch.setattr(configure_app.os, 'chown', lambda *args: None)
    cert_path, tls_path, names = make_certificate(tmp_path, days, extra)
    before, key = cert_path.read_bytes(), tls_path.read_bytes()
    configure_app.renew_certificate(cert_path, tls_path)
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    assert (cert_path.read_bytes() != before) == renewed
    assert tls_path.read_bytes() == key
    assert cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value == names
    assert f'valid until {cert.not_valid_after_utc:%Y-%m-%d}' in capsys.readouterr().out
    if renewed:
        cert.verify_directly_issued_by(cert)
        assert cert_path.stat().st_mode & 0o777 == 0o400


def test_agent_certificate_is_issued_for_the_configured_host_name(monkeypatch):
    import zone_setup
    monkeypatch.setattr(zone_setup.socket, 'gethostname', lambda: 'kvm-7')
    monkeypatch.setattr(zone_setup.Path, 'exists', lambda self: False)
    cloud = create_autospec(zone_setup.Cloud, instance=True)
    cloud.job.return_value = {'certificates': 'stop before anything is written'}
    with pytest.raises(RuntimeError):
        zone_setup.agent_certificate(cloud)
    assert cloud.job.call_args.kwargs['domain'] == 'kvm-7,dirigentenstab.internal'


def test_a_second_hub_is_told_what_to_do_without_a_traceback(monkeypatch):
    def configure():
        raise RuntimeError('set INSTANCE_NAME to a unique value and retry')
    monkeypatch.setattr(configure_app, 'configure', configure)
    monkeypatch.setattr(configure_app.os, 'geteuid', lambda: 0)
    with pytest.raises(SystemExit, match='^ERROR: set INSTANCE_NAME'):
        configure_app.main()

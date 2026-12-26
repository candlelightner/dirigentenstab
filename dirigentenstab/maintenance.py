"""Host-side maintenance: `dirigentenstab update | backup | schedule | restore | doctor | uninstall`; without one
it runs the app.

The operator runs these from the release checkout, as the checkout's owner. Single steps that need root go through
sudo: Docker, systemd, and the functions in ROOT_STEPS (the data volume and the secrets are readable by root only).
Only the standard library is imported at the top, so `python3 -m dirigentenstab.maintenance` still works while an
interrupted update has left the virtual environment incomplete. The scheduled backup runs an installed, root-owned copy
of this file from systemd, in the same way as_root() does: on stdin, with the system's Python.
"""
import argparse
from contextlib import closing, suppress
from datetime import UTC, datetime
import errno
import fcntl
import grp
import hashlib
import http.client
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
from urllib.parse import urlsplit
import urllib.request

# as_root() passes this file to a root Python on stdin, where it knows no checkout and is given absolute paths.
ROOT = None if __file__ == '<stdin>' else Path(__file__).resolve().parents[1]
# Read before `update` changes the checkout: every root step runs the version of this file that was started.
SOURCE = Path(__file__).read_text() if ROOT else None

RELEASE_IMAGE = 'ghcr.io/candlelightner/dirigentenstab:'
LATEST_RELEASE = 'https://api.github.com/repos/candlelightner/dirigentenstab/releases/latest'
CLIENT = {'User-Agent': 'release-check'}  # Generic on purpose: requests say nothing about this installation.
VOLUME = 'dirigentenstab_data'
STATE = Path('/var/lib/dirigentenstab')
BACKUPS = STATE / 'backups'
GPU_JOURNAL = STATE / 'gpu-control.db'
GPU_CONFIG = STATE / 'setup/gpu-controller.json'
PLATFORM = STATE / 'platform'
PLATFORM_STATUS = PLATFORM / 'status.json'
SCHEDULE = STATE / 'backup-schedule.json'  # settings and result; the watchdog reads it too
NETWORK_CONFIG = Path('/etc/dirigentenstab-network.env')
CLOUDSTACK = Path('/etc/cloudstack')
UNITS = Path('/etc/systemd/system')
LIBEXEC = Path('/usr/local/libexec')
GPU_UNIT = 'dirigentenstab-gpu'
WATCHDOG_UNIT = 'dirigentenstab-platform-watchdog'
BACKUP_UNIT = 'dirigentenstab-backup'
TRIGGERED = Path(f'/var/lib/systemd/timers/stamp-{BACKUP_UNIT}.timer')  # systemd's own: when the timer last fired
GUEST_SSH_UNIT = 'dirigentenstab-guest-ssh'
CONSOLE_UNIT = 'dirigentenstab-console'
# Every host helper with its kinds of unit files. The installers write to the paths that helper_files() gives, and
# `uninstall` removes them.
HELPERS = {GPU_UNIT: ('socket', 'service'), WATCHDOG_UNIT: ('timer', 'service'), BACKUP_UNIT: ('timer', 'service'),
           GUEST_SSH_UNIT: ('timer', 'service'), CONSOLE_UNIT: ('timer', 'service')}
# These two serve the VMs, not only the app: their way to the Internet and their access through Tailscale.
VM_NETWORK = (GUEST_SSH_UNIT, CONSOLE_UNIT)
GPU_GROUP = 'dirigentenstab-gpu'
APP_LABELS = ('--filter', 'label=com.docker.compose.project=dirigentenstab')
APP_CONTAINER = (*APP_LABELS, '--filter', 'label=com.docker.compose.service=app')

APP_USER = 10001
DATABASE = 'dirigentenstab.db'
SECRETS = {'master_key': ('MASTER_KEY_PATH', './secrets/master_key'),
           'tls.crt': ('TLS_CERT_PATH', './secrets/tls.crt'),
           'tls.key': ('TLS_KEY_PATH', './secrets/tls.key')}
# Operator-staged binaries and files agents fetched from guests: nothing else in the volume is worth keeping.
FILES = ('guest-assets', 'transfers')
SMALL = ('manifest.json', 'env', *SECRETS)
MIB, GIB = 1024 ** 2, 1024 ** 3
HOUR = 3600
# In the folder of the schedule: only names like the first are ever deleted; upload tools leave out .dirigentenstab-*
SCHEDULED = re.compile(r'dirigentenstab-scheduled-\d{8}T\d{12}Z\.tar')
SCRATCH, MARKER = '.dirigentenstab-', '.dirigentenstab-backup-folder'
SERVICE = """[Unit]
Description=Scheduled Dirigentenstab backup
After=docker.service mysql.service
RequiresMountsFor={target}

[Service]
Type=oneshot
# Also sets HOME, where the MySQL clients look for .my.cnf.
User=root
# A root-owned copy: the checkout belongs to a user, so root must not run anything from it unattended.
StandardInput=file:{program}
StandardOutput=journal
ExecStart=/usr/bin/python3 -I -B - scheduled {{}}
TimeoutStartSec=12h
Nice=10
IOSchedulingClass=idle
ProtectSystem=full
"""
TIMER = """[Unit]
Description=Start the scheduled Dirigentenstab backup

[Timer]
OnCalendar={calendar}
Persistent=true

[Install]
WantedBy=timers.target
"""
HEALTH_SECONDS = 180
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
interrupted = []


class Problem(Exception):
    """An expected failure with a message for the operator."""


class Interrupted(Exception):
    pass


def say(text):
    try:
        print(text, flush=True)
    except OSError:  # The terminal is gone (lost SSH); SIGHUP ends the run at the next step.
        # Or the reader is (`| head`): without another place for the rest, Python fails again on it when it exits.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def stamp():
    return datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')


def env_values(text):
    """The .env values used here, with ${NAME} references resolved (python-dotenv may not be installed)."""
    values = {}
    for line in text.splitlines():
        key, separator, value = line.strip().removeprefix('export ').partition('=')
        if separator and not key.startswith('#'):
            try:
                value = ' '.join(shlex.split(value, comments=True))
            except ValueError:  # a lone quote is part of the value
                value = value.strip()
            values[key.strip()] = re.sub(r'\$\{(\w+)\}', lambda match: values.get(match[1], ''), value)
    return values


def with_image(text, image):
    text, found = re.subn(r'(?m)^IMAGE=.*$', f'IMAGE={image}', text)
    return text if found else f'{text.rstrip()}\nIMAGE={image}\n'


def write_file(path, content, mode, uid=-1, gid=-1):
    """Replace a file atomically, so an interruption leaves either the old or the new one."""
    new = path.with_name(f'.{path.name}.new')
    new.unlink(missing_ok=True)
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as file:
        file.write(content)
        file.flush()
        os.fchmod(file.fileno(), mode)
        os.fchown(file.fileno(), uid, gid)
        os.fsync(file.fileno())
    new.replace(path)


# --- Root steps: each runs in its own root process, gets JSON arguments and returns a JSON value. ---

def secret_paths(root, env_text):
    values = env_values(env_text)
    return {name: Path(root, values.get(key) or default) for name, (key, default) in SECRETS.items()}


def open_read_only(path):
    return closing(sqlite3.connect(f'{Path(path).absolute().as_uri()}?mode=ro', uri=True, timeout=15))


def free(path):
    """Free bytes where `path` is, or will be created."""
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free


def integrity(conn):
    return conn.execute('PRAGMA integrity_check').fetchone()[0]


def tree(folder):
    """(relative path, status, open file or None) for directories and regular files, never following a link."""
    for directory, _, names, fd in os.fwalk(folder):
        relative = Path(directory).relative_to(folder)
        yield relative, os.fstat(fd), None
        for name in sorted(names):
            try:
                handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOENT, errno.ENXIO):  # link, just deleted, socket
                    continue
                raise
            with os.fdopen(handle, 'rb') as file:
                status = os.fstat(handle)
                if os.path.isfile(handle):
                    yield relative / name, status, file


def inspect(root, data, full=False):
    """Read-only facts; None for whatever is missing or unreadable."""
    def fact(read):
        try:
            return read()
        except (OSError, sqlite3.Error, ValueError):
            return None

    def query(path, sql):
        with open_read_only(path) as conn:
            return conn.execute(sql).fetchone()[0]

    def certificate():
        return secret_paths(root, Path(root, '.env').read_text())['tls.crt'].read_text()

    data = Path(data or '/nonexistent')
    database = data / DATABASE
    pending = "SELECT COUNT(*) FROM operations WHERE phase IN ('preparing','dispatching','reconciliation')"
    return {
        'schema': fact(lambda: query(database, 'PRAGMA user_version')),
        'bytes': fact(lambda: database.stat().st_size),
        'integrity': fact(lambda: query(database, 'PRAGMA integrity_check')) if full else None,
        'files': fact(lambda: {name: sum(status.st_size for _, status, file in tree(data / name) if file)
                               for name in FILES if (data / name).is_dir()}) or {},
        'gpu_pending': fact(lambda: query(GPU_JOURNAL, pending)) if GPU_JOURNAL.exists() else 0,
        'certificate': fact(certificate),
        'data_free': free(data) if data.exists() else None,
        'backups_free': free(BACKUPS),
        'backups': fact(lambda: [[path.stat().st_mtime, path.stat().st_size] for path in BACKUPS.glob('*.tar')]),
        'schedule': fact(read_schedule),
    }


def cloudstack_databases():
    """{name: bytes} of CloudStack's databases, or None if they are not on this host."""
    try:
        properties = (CLOUDSTACK / 'management/db.properties').read_text()
    except FileNotFoundError:
        return None
    if not re.search(r'(?m)^db\.cloud\.host=(localhost|127\.0\.0\.1|::1)\s*$', properties):
        return None
    rows = run('mysql', '-NBe', "SELECT table_schema, SUM(data_length + index_length) FROM information_schema.tables "
               "WHERE table_schema IN ('cloud', 'cloud_usage') GROUP BY table_schema", sudo=True)
    found = {name: int(count) for name, count in (line.split('\t') for line in rows.splitlines())}
    if 'cloud' not in found:
        raise Problem("CloudStack is installed here, but root sees no database 'cloud' in MySQL.")
    return found


def dump(databases, path):
    """One consistent dump, as root through MySQL's local socket (or root's own ~/.my.cnf)."""
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600), 'r+b') as out:
        done = subprocess.run(['mysqldump', '--single-transaction', '--quick', '--routines', '--events', '--triggers',
                               '--hex-blob', '--databases', *databases], stdout=out, check=False)
        out.seek(max(0, out.seek(0, os.SEEK_END) - 200))
        if done.returncode or b'\n-- Dump completed' not in out.read():
            raise Problem(f'mysqldump did not finish (exit {done.returncode}); no backup was written.')


def check_archive(path, database):
    """Read a finished archive back: every entry whole and accepted by restore(), the database the checked copy."""
    with path.open('rb') as raw, tarfile.open(fileobj=raw, mode='r:') as tar, database.open('rb') as copy:
        read = {name: hashlib.file_digest(file, 'sha256').digest()
                for name, _, _, _, file in archive_entries(tar, math.inf) if file}
        if read.get(DATABASE) != hashlib.file_digest(copy, 'sha256').digest():
            raise Problem('The archive could not be read back correctly; no backup was written.')


def archive(root, data, target, version, files, uid, gid, databases=None):
    """Write one consistent 0600 archive; the app may keep running. `databases` adds CloudStack's part."""
    root, data = Path(root), Path(data)
    if target is None:
        BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = BACKUPS
    target = Path(target)
    if target.is_dir():
        target /= f'dirigentenstab-{stamp()}.tar'
    if target.exists():
        raise Problem(f'{target} already exists.')
    if not (data / DATABASE).exists():
        raise Problem(f'There is no database in {data}.')
    env = (root / '.env').read_bytes()
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=SCRATCH) as scratch:
        copy, ready = Path(scratch, DATABASE), Path(scratch, 'archive')
        # Not store.backup_database(): that one replaces the pre-migration copies kept beside the database.
        with open_read_only(data / DATABASE) as source, closing(sqlite3.connect(copy)) as target_db:
            source.backup(target_db)
            result, schema = integrity(target_db), target_db.execute('PRAGMA user_version').fetchone()[0]
        if result != 'ok':
            raise Problem(f'The database is damaged ({result}); no backup was written.')
        manifest = {'format': 1, 'created': stamp(), 'version': version, 'schema': schema,
                    'cloudstack': bool(databases)}
        contents = {'manifest.json': json.dumps(manifest).encode(), 'env': env}
        contents.update((name, path.read_bytes()) for name, path in secret_paths(root, env.decode()).items())

        def add(name, file, size, mode=0o600, owner=0, group=0, kind=tarfile.REGTYPE):
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.uid, info.gid, info.type = size, mode, owner, group, kind
            info.mtime = int(time.time())
            tar.addfile(info, file)

        def add_tree(name, folder):
            for path, status, file in tree(folder):
                add(str(PurePosixPath(name, path)), file, status.st_size if file else 0, status.st_mode & 0o777,
                    status.st_uid, status.st_gid, tarfile.REGTYPE if file else tarfile.DIRTYPE)

        with os.fdopen(os.open(ready, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as out:
            with tarfile.open(fileobj=out, mode='w') as tar:
                for name, content in contents.items():
                    add(name, io.BytesIO(content), len(content))
                with copy.open('rb') as file:
                    add(DATABASE, file, copy.stat().st_size)
                for name in [name for name in FILES if files and (data / name).is_dir()]:
                    add_tree(f'files/{name}', data / name)
                if databases:
                    sql = Path(scratch, 'databases.sql')
                    dump(databases, sql)
                    with sql.open('rb') as file:
                        add('cloudstack/databases.sql', file, sql.stat().st_size)
                    sql.unlink()
                    for name in ('management', 'agent'):
                        add_tree(f'cloudstack/etc/{name}', CLOUDSTACK / name)
            out.flush()
            with suppress(PermissionError):  # for example a USB stick without file owners; reported by `private`
                os.fchown(out.fileno(), uid, gid)
            os.fsync(out.fileno())
        check_archive(ready, copy)
        ready.rename(target)
    return {'path': str(target), 'bytes': target.stat().st_size, 'private': not target.stat().st_mode & 0o077}


def holding(data):
    """Root-only folder beside the volume's contents: the app cannot see it, and renames into the volume work."""
    parent = Path(data).parent if Path(data).parent.stat().st_dev == Path(data).stat().st_dev else Path(data)
    folder = parent / 'maintenance'
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder


def archive_entries(tar, free):
    """Every member, after checking all of them: known names only, no links, devices, duplicates or `..`."""
    members, seen = tar.getmembers(), set()
    for member in members:
        parts = PurePosixPath(member.name).parts
        inside = (len(parts) >= 2 and (parts[0] == 'files' and parts[1] in FILES or parts[0] == 'cloudstack')
                  and '..' not in parts and str(PurePosixPath(member.name)) == member.name)
        regular = member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not member.issparse()
        if not (regular and (inside or member.name in (*SMALL, DATABASE)) or inside and member.isdir()):
            raise Problem(f'Refused: the archive has an unexpected entry {member.name!r}.')
        if member.name in seen or member.name in SMALL and member.size > MIB:
            raise Problem(f'Refused: the archive entry {member.name!r} is repeated or too large.')
        seen.add(member.name)
    if sum(member.size for member in members if not member.name.startswith('cloudstack/')) > free - GIB:
        raise Problem('Not enough free disk space to unpack the archive.')
    for member in members:
        yield member.name, member.mode, member.uid, member.gid, None if member.isdir() else tar.extractfile(member)


def folder_entries(folder):
    """The same for a `replaced-*` folder made by swap(), whose database may still have its WAL file."""
    for path, status, file in tree(folder):
        name = str(path)
        if name in (*SMALL, DATABASE, DATABASE + '-wal') or path.parts[:1] == ('files',) and len(path.parts) > 1:
            yield name, status.st_mode, status.st_uid, status.st_gid, file


def unpack(source, stage):
    source, modes = Path(source), []

    def write(entries):
        for name, mode, uid, gid, file in entries:
            if name.startswith('cloudstack/'):  # for a restore by hand, see docs/BACKUP.md
                continue
            path = stage / name
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            if file:
                with path.open('xb') as target:
                    shutil.copyfileobj(file, target, MIB)
            else:
                path.mkdir(exist_ok=True)
            os.chown(path, *((uid, gid) if uid in (0, APP_USER) else (APP_USER, APP_USER)))
            modes.append((path, mode & 0o755))

    if source.is_dir():
        write(folder_entries(source))
    else:
        with source.open('rb') as raw, tarfile.open(fileobj=raw, mode='r:') as tar:
            write(archive_entries(tar, shutil.disk_usage(stage).free))
    for path, mode in modes:  # last: directories may be read-only
        path.chmod(mode)


def key_opens(conn, key):
    """Whether the key decrypts this database, or None when the database holds nothing encrypted yet."""
    from cryptography.fernet import Fernet, InvalidToken
    cipher = Fernet(key.strip())
    for table, column in (('agents', 'credentials'), ('providers', 'api_key'), ('sessions', 'identity')):
        try:
            row = conn.execute(f'SELECT {column} FROM {table} WHERE {column} IS NOT NULL LIMIT 1').fetchone()
        except sqlite3.OperationalError:  # older schema
            continue
        if row:
            try:
                cipher.decrypt(row[0])
                return True
            except InvalidToken:
                return False
    return None


def stage(source, root, data, latest):
    """Unpack and check an archive in a private folder. Nothing in use is touched."""
    base = holding(data)
    for stale in base.glob('restore-*'):
        shutil.rmtree(stale)
    folder = base / f'restore-{stamp()}'
    folder.mkdir(mode=0o700)
    try:
        unpack(source, folder)
        manifest = folder / 'manifest.json'
        details = json.loads(manifest.read_text()) if manifest.exists() else {}
        if not isinstance(details, dict) or not Path(source).is_dir() and details.get('format') != 1:
            raise Problem('Refused: this is not a Dirigentenstab backup this release can read.')
        if not (folder / DATABASE).exists():
            raise Problem('Refused: the backup contains no database.')
        current = Path(root, '.env')
        env = folder / 'env' if (folder / 'env').exists() else current
        if not env.exists() or not env_values(env.read_text()).get('PUBLIC_ORIGIN'):
            raise Problem('Refused: neither the backup nor this checkout has a usable .env.')
        # Root writes the secrets to these paths, so a foreign .env must not choose arbitrary ones.
        known = secret_paths(root, current.read_text()).values() if current.exists() else ()
        for path in secret_paths(root, env.read_text()).values():
            if path not in known and Path(root, 'secrets') not in Path(os.path.normpath(path)).parents:
                raise Problem(f'Refused: the .env in the backup places a secret at {path}, outside secrets/. If that '
                              'is intended, set the same path in the current .env first.')
        key = folder / 'master_key'
        if not key.exists():
            key = secret_paths(root, env.read_text())['master_key']
        with closing(sqlite3.connect(folder / DATABASE)) as conn:
            if (result := integrity(conn)) != 'ok':
                raise Problem(f'Refused: the database in the backup is damaged ({result}).')
            schema = conn.execute('PRAGMA user_version').fetchone()[0]
            if not 0 < schema <= latest:
                raise Problem(f'Refused: the backup has database schema {schema}, the installed release knows '
                              f'1 to {latest}. Update first, then restore.')
            opened = key_opens(conn, key.read_bytes())
            if opened is False:
                raise Problem('Refused: the master key does not open this database.')
            conn.execute('PRAGMA journal_mode=DELETE')  # leaves one self-contained file
        if (folder / 'tls.crt').exists() and (folder / 'tls.key').exists():
            try:
                ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(folder / 'tls.crt', folder / 'tls.key', '')
            except (OSError, ValueError) as exc:
                raise Problem('Refused: the TLS certificate and key in the backup do not match.') from exc
        return {'stage': str(folder), 'schema': schema, 'created': details.get('created'),
                'version': details.get('version'), 'key_checked': bool(opened),
                'cloudstack': bool(details.get('cloudstack')),
                'missing': [name for name in ('env', *SECRETS) if not (folder / name).exists()],
                'files': [name for name in FILES if (folder / 'files' / name).exists()]}
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def discard(folder):
    shutil.rmtree(folder)


def swap(folder, root, data, image=None, only_database=False):
    """Put a checked stage in place with the app stopped; returns the folder holding what it replaced."""
    folder, root, data = Path(folder), Path(root), Path(data)
    aside = holding(data) / f'replaced-{stamp()}'
    (aside / 'files').mkdir(mode=0o700, parents=True)
    aside.chmod(0o700)
    database = data / DATABASE
    # A second name instead of a move: at no point is there no database, which an app start would create anew.
    if database.exists():
        os.link(database, aside / DATABASE)
    for suffix in ('-wal', '-shm'):  # must never be combined with another database
        if Path(f'{database}{suffix}').exists():
            os.rename(f'{database}{suffix}', aside / f'{DATABASE}{suffix}')
    os.chown(folder / DATABASE, APP_USER, APP_USER)
    (folder / DATABASE).chmod(0o600)
    (folder / DATABASE).replace(database)
    os.chown(data, APP_USER, APP_USER)
    skipped = []
    if not only_database:
        for name in FILES:
            if (folder / 'files' / name).exists():
                if (data / name).exists():
                    (data / name).rename(aside / 'files' / name)
                (folder / 'files' / name).rename(data / name)
        env = root / '.env'
        if env.exists():
            write_file(aside / 'env', env.read_bytes(), 0o600)
        text = (folder / 'env' if (folder / 'env').exists() else env).read_text()
        owner = root.stat()
        previous = secret_paths(root, env.read_text() if env.exists() else text)
        write_file(env, with_image(text, image).encode(), 0o600, owner.st_uid, owner.st_gid)
        for name, path in secret_paths(root, text).items():
            if previous[name].exists():
                write_file(aside / name, previous[name].read_bytes(), 0o600)
            if path.is_symlink():  # managed by something else, for example a certificate client
                skipped.append(str(path))
            elif (folder / name).exists():
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                write_file(path, (folder / name).read_bytes(), 0o400, APP_USER, APP_USER)
    os.sync()
    shutil.rmtree(folder)
    return {'aside': str(aside), 'skipped': skipped}


def unit_files(unit):
    return [UNITS / f'{unit}.{kind}' for kind in HELPERS[unit]]


def program(unit):
    return LIBEXEC / (unit if unit == GPU_UNIT else f'{unit}.py')


def helper_files(unit):
    """Everything one helper has on the host. The program is last: by it, `doctor` and `update` see it as installed."""
    settings = {GPU_UNIT: [GPU_CONFIG], WATCHDOG_UNIT: [PLATFORM], BACKUP_UNIT: [SCHEDULE, TRIGGERED]}.get(unit, [])
    return [*unit_files(unit), *settings, program(unit)]


def shared_files(units):
    """The network settings go with the last of the helpers that read them."""
    users = {WATCHDOG_UNIT, *VM_NETWORK}
    if not users & set(units) or any(program(unit).exists() for unit in users - set(units)):
        return []
    return [LIBEXEC / 'network_config.py', NETWORK_CONFIG]


def backup_marker():
    """The schedule's marker in the folder with the archives, which may not be mounted."""
    try:
        return Path(json.loads(SCHEDULE.read_text())['target'], MARKER)
    except (OSError, ValueError, KeyError):
        return None


def gpu_group():
    try:
        return grp.getgrnam(GPU_GROUP).gr_name
    except KeyError:
        return None


def stored_data(root, data):
    """What only `uninstall --data` deletes. The volume itself is Docker's to remove."""
    beside = [folder / 'maintenance' for folder in (Path(data).parent, Path(data))] if data else []
    return [*beside, *(Path(f'{GPU_JOURNAL}{suffix}') for suffix in ('', '-wal', '-shm')), BACKUPS,
            Path(root, 'secrets'), Path(root, '.env')]


def remains(root, data, units):
    """What is still there of these helpers and of the data. Reads only."""
    def present(paths):
        return [str(path) for path in paths if os.path.lexists(path)]

    root = Path(root)
    env = (root / '.env').read_text() if (root / '.env').exists() else ''
    marker = backup_marker()
    return {'helpers': present([path for unit in units for path in helper_files(unit)] + shared_files(units)
                               + ([marker] if marker else [])),
            'group': gpu_group(), 'vm_network': present(program(unit) for unit in VM_NETWORK if unit not in units),
            'data': present(stored_data(root, data)), 'archives': marker and str(marker.parent),
            'elsewhere': present(path for path in secret_paths(root, env).values()
                                 if root / 'secrets' not in Path(os.path.normpath(path)).parents)}


def delete(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def remove_helpers(units):
    """Stop and delete these helpers, or whatever an interrupted installation or removal left of them."""
    shared = shared_files(units)
    for unit in units:
        installed = [path.name for path in unit_files(unit) if path.exists()]
        if installed:
            run('systemctl', 'disable', '--quiet', '--now', *installed, sudo=True)
        if unit in VM_NETWORK and program(unit).exists():
            run('/usr/bin/python3', '-B', program(unit), '--remove', sudo=True)  # its firewall rules
        if unit == BACKUP_UNIT and (marker := backup_marker()):
            with suppress(OSError):  # the folder with the archives may not be mounted
                marker.unlink()
        for path in helper_files(unit):
            delete(path)
    for path in shared:
        delete(path)
    run('systemctl', 'daemon-reload', sudo=True)
    for unit in units:  # or systemd goes on listing one whose last run failed
        run('systemctl', 'reset-failed', *(path.name for path in unit_files(unit)), sudo=True, check=False)
    if GPU_UNIT in units and gpu_group():
        run('groupdel', GPU_GROUP, sudo=True)


def remove_data(root, data):
    for path in stored_data(root, data):
        delete(path)


def own_environment(root):
    """Give the checkout's .venv and bytecode folders to the checkout's owner: setup up to 0.1.44 made them as root.

    Never through a link: nothing if one of these folders is a link, and of a link in them only the link itself.
    """
    owner = os.stat(root)
    for folder in (Path(root, name) for name in ('.venv', 'dirigentenstab/__pycache__', 'scripts/__pycache__')):
        for _, folders, files, fd in os.fwalk(folder) if folder.is_dir() else ():
            for name in ('.', *folders, *files):
                if os.stat(name, dir_fd=fd, follow_symlinks=False).st_uid != owner.st_uid:
                    os.chown(name, owner.st_uid, owner.st_gid, dir_fd=fd, follow_symlinks=False)


def read_schedule():
    try:
        return json.loads(SCHEDULE.read_text())
    except FileNotFoundError:
        return None


def save_schedule(state):
    write_file(SCHEDULE, json.dumps(state, indent=1).encode(), 0o600, 0, 0)


def next_runs(calendar, after, count):
    """Times of the next runs of a systemd calendar expression, which systemd reads in the host's local time."""
    output = run('env', 'LC_ALL=C', 'systemd-analyze', 'calendar', f'--iterations={count}', f'--base-time=@{int(after)}',
                 '--', calendar, check=False)
    if output is None:
        raise Problem(f'systemd does not understand {calendar!r}. Use a time such as 01:00, or a calendar expression '
                      'such as "*-*-* 00/6:00:00"; `systemd-analyze calendar` explains them.')
    # "Original form" and "Normalized form" may have a date of their own. The labels of the runs differ between systemd
    # versions, and the "(in UTC)" lines are left out on a host whose local time is UTC.
    lines = [line for line in output.splitlines() if 'form:' not in line]
    lines = [line for line in lines if '(in UTC):' in line] or lines
    found = re.findall(r': \w+ (\d{4}-\d\d-\d\d [\d:.]+) ', '\n'.join(lines))
    return [datetime.fromisoformat(f'{moment}+00:00').timestamp() for moment in found]


def overdue_after(calendar, good):
    """Two runs in a row without a good backup, and an hour for the second to finish; at least six hours."""
    return max([good + 6 * HOUR, *(moment + HOUR for moment in next_runs(calendar, good, 2))])


def owned(path, kind):
    """Not through links, and only what root alone can change."""
    status = path.lstat()
    return kind(status.st_mode) and status.st_uid == os.geteuid() and not status.st_mode & 0o022


def check_folder(folder, marker):
    """An unmounted drive leaves an empty folder, or another one: neither has this schedule's marker."""
    try:
        good = owned(folder, stat.S_ISDIR) and (folder / MARKER).read_text() == marker
    except OSError:
        good = False
    if not good:
        raise Problem(f'{folder} is not the folder this schedule was set up with, or no longer belongs to root alone. '
                      'Is its drive mounted? After replacing the drive, run `.venv/bin/dirigentenstab schedule TIME --to FOLDER`.')


def mark_folder(folder):
    """Leave a random marker, by which check_folder() recognises the folder, and return it."""
    if not folder.is_dir():
        raise Problem(f'{folder} does not exist. Mount its drive first if it is on one; then create it with '
                      f'`sudo install -d -m 700 {folder}`.')
    if not owned(folder, stat.S_ISDIR):
        raise Problem(f'{folder} must be a folder, not a link, that belongs to root and that nobody else can write to. '
                      f'Create one of its own: `sudo install -d -m 700 {folder / "dirigentenstab"}`.')
    marker, path = secrets.token_hex(16), folder / MARKER
    write_file(path, marker.encode(), 0o600, 0, 0)
    if path.stat().st_mode & 0o077 or path.stat().st_uid != os.geteuid():
        path.unlink()
        raise Problem(f'The file system of {folder} cannot keep files private to root. Mount it so that only root has '
                      'access (for example with umask=077), or choose another one.')
    return marker


def install_schedule(root, **changes):
    """Install or change the schedule; without changes, only bring the installed copy and units up to date."""
    old = read_schedule() or {}
    state = {'keep': 7, **old, 'root': root, **changes}
    if 'target' not in state:
        raise Problem('Name the folder for the archives: --to FOLDER')
    folder, copy = Path(state['target']), program(BACKUP_UNIT)
    timer, service = unit_files(BACKUP_UNIT)
    if 'target' in changes:
        state['marker'] = mark_folder(folder)
        if old and old['target'] != state['target']:
            with suppress(OSError):
                Path(old['target'], MARKER).unlink()
    elif changes:
        check_folder(folder, state['marker'])
    if any(state[name] != old.get(name) for name in ('calendar', 'target')):  # not to be blamed for missed runs
        state['overdue'] = overdue_after(state['calendar'], time.time())
    for parent, mode in ((SCHEDULE.parent, 0o700), (LIBEXEC, 0o755)):
        parent.mkdir(mode=mode, parents=True, exist_ok=True)
    write_file(copy, Path(root, 'dirigentenstab/maintenance.py').read_bytes(), 0o644, 0, 0)
    write_file(service, SERVICE.format(target=folder, program=copy).encode(), 0o644, 0, 0)
    write_file(timer, TIMER.format(calendar=state['calendar']).encode(), 0o644, 0, 0)
    save_schedule(state)
    run('systemctl', 'daemon-reload', sudo=True)
    run('systemctl', 'enable', '--quiet', f'{BACKUP_UNIT}.timer', sudo=True)
    run('systemctl', 'restart', f'{BACKUP_UNIT}.timer', sudo=True)


def remove_schedule():
    """Returns the folder with the archives, which stay."""
    state = read_schedule() or {}
    remove_helpers([BACKUP_UNIT])
    return state.get('target')


def archives(folder):
    """This schedule's own archives, oldest first: exact name, regular file, written by root."""
    return sorted(path for path in folder.iterdir() if SCHEDULED.fullmatch(path.name) and owned(path, stat.S_ISREG))


def sizes(facts, databases):
    """(one archive, everything a run needs): the databases are first copied beside the archive."""
    copies = (facts['bytes'] or 0) + sum((databases or {}).values())
    return copies + sum(facts['files'].values()), 2 * copies + sum(facts['files'].values())


def schedule_facts(root, data):
    """The schedule with what it needs and whether it can work now, or None."""
    state = read_schedule()
    if not state:
        return None
    folder, facts = Path(state['target']), {**state, 'problem': None, 'mount': None, 'databases': None}
    try:
        facts['databases'] = cloudstack_databases()
        check_folder(folder, state['marker'])
        facts['mount'] = next(str(path) for path in (folder, *folder.parents) if path.is_mount())
        facts['same_drive'] = bool(data) and folder.stat().st_dev == Path(data).stat().st_dev
        facts['free'], facts['count'] = shutil.disk_usage(folder).free, len(archives(folder))
    except (Problem, OSError) as exc:
        facts['problem'] = str(exc)
    facts['one'], facts['run'] = sizes(inspect(root, data), facts['databases'])
    if state.get('last'):
        facts['one'] = state['last']['bytes']
    return facts


def scheduled():
    """The timer's run, as root from the installed copy; the exit code tells systemd whether it succeeded."""
    try:
        state = read_schedule()
        if not state:
            raise Problem('There is no schedule.')
        lock(state['root'], wait=HOUR)  # the next run may be a week away
        state = read_schedule()  # it may have been changed until then
        if not state:
            say('The schedule was removed.')
            return 0
        # After a run longer than the interval, systemd at once makes up for the one that was due meanwhile.
        # $TRIGGER_UNIT does not tell: systemd also keeps it for later starts by hand, which must always make a backup.
        ended = state.get('ended')
        if ended and TRIGGERED.exists() and TRIGGERED.stat().st_mtime > ended:
            due = next_runs(state['calendar'], ended, 1)
            if due and time.time() < due[0]:
                state['ended'] = time.time()  # a start by hand from now on comes after this trigger
                save_schedule(state)
                say('Skipped: this run was due while the previous one was still working.')
                return 0
    except (Problem, OSError, ValueError) as exc:
        # Only in the journal: without the lock, saving could undo a change of the schedule made at the same time.
        say(f'FAILED: {exc}')
        return 1
    folder, started = Path(state['target']), time.time()
    try:
        check_folder(folder, state['marker'])
        for left in folder.glob(f'{SCRATCH}*'):  # by a run that was killed; the lock says none is active
            if owned(left, stat.S_ISDIR):
                shutil.rmtree(left)
        data = volume()
        if not data:
            raise Problem(f'The Docker volume {VOLUME} does not exist or Docker does not answer.')
        databases = cloudstack_databases()
        needed = sizes(inspect(state['root'], data), databases)[1] + GIB
        if (free := shutil.disk_usage(folder).free) < needed:
            raise Problem(f'Not enough free disk space in {folder}: {size(free)} free, {size(needed)} needed.')
        version = released(env_values(Path(state['root'], '.env').read_text()).get('IMAGE'))
        made = archive(state['root'], data, folder / f'dirigentenstab-scheduled-{stamp()}.tar', version, True, 0, 0,
                       databases)
        say(f"Backup written: {made['path']} ({size(made['bytes'])})")
        if databases is None:
            say('CloudStack: its databases are not on this host, so they are not in the archive.')
        state.update(last={'at': started, 'path': made['path'], 'bytes': made['bytes']}, error=None,
                     overdue=overdue_after(state['calendar'], started))
        older = [path for path in archives(folder) if str(path) != made['path']]
        for path in older[:max(0, len(older) + 1 - state['keep'])]:
            path.unlink()
            say(f'Deleted, beyond the {state["keep"]} to keep: {path.name}')
    except (Problem, OSError, ValueError, sqlite3.Error, tarfile.TarError) as exc:
        state['error'] = {'at': started, 'text': str(exc) or type(exc).__name__}
        say(f"FAILED: {state['error']['text']}")
    state['ended'] = time.time()
    save_schedule(state)
    return int(bool(state['error']))


ROOT_STEPS = {step.__name__: step for step in (inspect, archive, stage, discard, swap, install_schedule,
                                               remove_schedule, schedule_facts, remains, remove_helpers,
                                               remove_data, own_environment)}


def root_step(action, arguments):
    try:
        return json.dumps({'result': ROOT_STEPS[action](**json.loads(arguments))})
    except (Problem, OSError, ValueError, sqlite3.Error, tarfile.TarError, ImportError) as exc:
        return json.dumps({'error': str(exc) or type(exc).__name__})


def root_main():
    action, arguments = sys.argv[1:]
    for number in SIGNALS:  # these take moments and must not stop halfway; the others clean up after themselves
        moments = action in ('swap', 'install_schedule', 'remove_schedule', 'remove_helpers', 'remove_data')
        signal.signal(number, signal.SIG_IGN if moments else signal.default_int_handler)
    try:
        if action == 'scheduled':
            return scheduled()
        print(root_step(action, arguments))
    except KeyboardInterrupt:
        return 130


# --- Operator side: everything below runs with the operator's own rights. ---

def stop_if_interrupted():
    if interrupted:
        raise Interrupted


def run(*args, sudo=False, source=None, check=True, show=False):
    """Run one command in the checkout and return its output, or None if a probe (check=False) failed.

    Ctrl+C and a lost connection take effect between commands: a root child cannot be killed from here, and must not
    go on working after this process has given up the lock.
    """
    stop_if_interrupted()
    command = [*(['sudo', '--'] if sudo and os.geteuid() else []), *map(str, args)]
    try:
        result = subprocess.run(command, cwd=ROOT, input=source, text=True, check=False,
                                stdout=None if show else subprocess.PIPE, stderr=None if check else subprocess.DEVNULL)
    except OSError as exc:
        if not check:
            return None
        raise Problem(f'Cannot run {command[0]}: {exc.strerror}') from exc
    stop_if_interrupted()
    if result.returncode:
        if check:
            raise Problem(f'`{shlex.join(map(str, args))}` failed (exit {result.returncode}).')
        return None
    return (result.stdout or '').strip()


def as_root(step, check=True, code=None, **arguments):
    # -B: root must not leave bytecode in the checkout's virtual environment.
    output = run(sys.executable, '-I', '-B', '-', step.__name__, json.dumps(arguments), sudo=True,
                 source=code or SOURCE, check=check)
    if output is None:
        return None
    answer = json.loads(output)
    if 'error' in answer:
        raise Problem(answer['error'])
    return answer['result']


def git(*args, check=True):
    return run('git', *args, check=check)


def compose(*args):
    run('docker', 'compose', *args, sudo=True, show=True)


def start_app():
    compose('up', '-d', '--no-build', 'app')


def active(unit):
    return run('systemctl', 'is-active', unit, check=False) is not None


def volume():
    return run('docker', 'volume', 'inspect', '-f', '{{.Mountpoint}}', VOLUME, sudo=True, check=False)


def read_env():
    try:
        return env_values((ROOT / '.env').read_text())
    except OSError as exc:
        raise Problem(f'Cannot read {ROOT / ".env"}: {exc.strerror}. Run setup.sh first.') from exc


def set_image(image):
    path = ROOT / '.env'
    write_file(path, with_image(path.read_text(), image).encode(), 0o600)


def number(version):
    return tuple(map(int, version.split('.')))


def released(image):
    match = re.fullmatch(re.escape(RELEASE_IMAGE) + r'(\d+\.\d+\.\d+)', image or '')
    return match and match[1]


def checkout_version():
    return tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']


def latest_release():
    try:
        with urllib.request.urlopen(urllib.request.Request(LATEST_RELEASE, headers=CLIENT), timeout=15) as reply:
            tag = json.load(reply)['tag_name']
    except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
        raise Problem(f'Cannot read the latest release from GitHub ({exc}).') from exc
    if not re.fullmatch(r'v\d+\.\d+\.\d+', tag):
        raise Problem(f'The latest release has an unexpected tag {tag!r}.')
    return tag[1:]


def healthy(origin):
    """Through PUBLIC_ORIGIN, as browsers do. The certificate may be setup's own, and nothing secret is sent."""
    try:
        request = urllib.request.Request(origin.rstrip('/') + '/healthz', headers=CLIENT)
        with urllib.request.urlopen(request, timeout=5, context=ssl._create_unverified_context()) as reply:
            return json.load(reply).get('status') == 'ok'
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return False


def wait_healthy(origin):
    say(f'Waiting for {origin}/healthz ...')
    deadline, good = time.monotonic() + HEALTH_SECONDS, 0
    while good < 2:  # twice, so a process that dies right after starting does not count
        stop_if_interrupted()
        good = good + 1 if healthy(origin) else 0
        if not good and time.monotonic() > deadline:
            return False
        time.sleep(2)
    return True


def journal_path():
    return ROOT / '.work/maintenance.json'


def read_journal():
    try:
        return json.loads(journal_path().read_text())
    except FileNotFoundError:
        return None


def save_journal(journal, **changes):
    journal.update(changes)
    journal_path().parent.mkdir(exist_ok=True)
    write_file(journal_path(), json.dumps(journal, indent=1).encode(), 0o600)


def clear_journal():
    journal_path().unlink(missing_ok=True)


def recovery(journal):
    if not journal:
        return 'Nothing was changed.'
    if journal['action'] == 'restore':
        return (f"The restore of {journal['source']} is unfinished and the app may be stopped. Run `.venv/bin/dirigentenstab "
                f"restore {shlex.quote(journal['source'])}` again. Whatever it already replaced is kept in the "
                f"replaced-* folders in {journal['holding']}.")
    if journal['phase'] == 'helpers':
        return (f"The app runs {journal['version']}; only the host tools (virtual environment, GPU helper, watchdog, "
                'scheduled backup) are unfinished. Fix the cause and run `.venv/bin/dirigentenstab update` again.')
    backup = f" Backup made before the update: {journal['archive']}" if journal.get('archive') else ''
    return (f"The update to {journal['version']} is unfinished and the app may be stopped. Run `.venv/bin/dirigentenstab update` "
            f"again: it finishes the update or returns to {journal['from_image']}.{backup}")


def lock(root=None, wait=0):
    """Held on the checkout directory until this process ends, so nothing is left behind to clean up."""
    handle, deadline = os.open(root or ROOT, os.O_RDONLY), time.monotonic() + wait
    while True:
        try:
            return fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise Problem('Another update, backup or restore is running.') from None
        time.sleep(5)


def require_owner():
    if ROOT.stat().st_uid != os.geteuid():
        raise Problem('Run this as the owner of the checkout, without sudo; it asks for sudo where needed.')


def differs(installed, source):
    try:
        return installed.read_bytes() != source.read_bytes()
    except FileNotFoundError:
        return True


def gpu_installed():
    return (UNITS / f'{GPU_UNIT}.service').exists()


def gpu_outdated():
    copy = program(GPU_UNIT) / 'app'
    package = [path.relative_to(ROOT) for path in (ROOT / 'dirigentenstab').rglob('*')
               if path.suffix in ('.py', '.sql')]
    return (any(differs(copy / path, ROOT / path) for path in package)
            or any(differs(copy / name, ROOT / 'scripts' / name) for name in ('gpu_helper.py', 'admin.py')))


def watchdog_installed():
    return program(WATCHDOG_UNIT).exists()


def watchdog_outdated():
    scripts = ROOT / 'scripts'
    return (differs(program(WATCHDOG_UNIT), scripts / 'platform_watchdog.py')
            or differs(LIBEXEC / 'network_config.py', scripts / 'network_config.py')
            or any(differs(path, scripts / f'platform-watchdog{path.suffix}') for path in unit_files(WATCHDOG_UNIT)))


def schedule_installed():
    return program(BACKUP_UNIT).exists()


def schedule_outdated():
    return differs(program(BACKUP_UNIT), ROOT / 'dirigentenstab/maintenance.py')


def refresh_host_tools(journal):
    """Match the virtual environment and the installed root helpers to the checkout, in either direction.

    Only after the app of that release is healthy: the GPU helper opens the same database, so a newer helper would
    migrate it under the older app, and an older one refuses a newer schema.
    """
    save_journal(journal, tools=True)
    environment = ROOT / '.venv'
    if environment.exists():
        as_root(own_environment, root=str(ROOT))
        own = environment.stat().st_uid == os.geteuid()
        pip = environment / 'bin/pip'
        say('Updating the virtual environment ...')
        run('env', 'PYTHONDONTWRITEBYTECODE=1', pip, 'install', '--quiet', '-r', 'requirements.lock', sudo=not own)
        if own:  # as root this would leave root-owned files in the checkout
            run(pip, 'install', '--quiet', '--no-deps', '--no-build-isolation', '-e', '.')
    if gpu_installed():
        if as_root(inspect, root=str(ROOT), data=None)['gpu_pending'] != 0:
            raise Problem('A GPU operation is in progress, so the GPU helper was not replaced.')
        say('Updating the GPU helper ...')
        run('env', 'PYTHONDONTWRITEBYTECODE=1', environment / 'bin/python', ROOT / 'scripts/install_gpu_helper.py',
            '--auto', sudo=True, show=True)
        if not active(f'{GPU_UNIT}.socket'):
            raise Problem(f'{GPU_UNIT}.socket is not active after the installation.')
    if watchdog_installed() and watchdog_outdated():
        say('Updating the platform watchdog ...')
        run('env', 'PYTHONDONTWRITEBYTECODE=1', 'python3', ROOT / 'scripts/install_platform_watchdog.py',
            sudo=True, show=True)
    if schedule_installed() and schedule_outdated():
        # The checkout's own version of the step: it knows what belongs to that release.
        code = (ROOT / 'dirigentenstab/maintenance.py').read_text()
        if f'def {install_schedule.__name__}(' in code:
            say('Updating the scheduled backup ...')
            as_root(install_schedule, code=code, root=str(ROOT))
        else:
            say('This release has no scheduled backup. The installed one stays as it is and goes on.')


def stop_writers():
    """Stop the app and a running GPU helper before the database is replaced; returns whether the helper ran."""
    if (ROOT / '.env').exists():
        compose('stop', 'app')
    helper = active(f'{GPU_UNIT}.service')
    if helper:
        run('systemctl', 'stop', f'{GPU_UNIT}.service', sudo=True)
    return helper


def refuse_gpu_work(facts):
    if facts['gpu_pending'] != 0:
        raise Problem('A GPU operation is unfinished, or its record is unreadable: see Platform settings, GPU '
                      'operation recovery.')


def prepare_update(options, env):
    """All checks, and the image download. Returns the journal, or None if there is nothing to do."""
    image, origin = env.get('IMAGE', ''), env['PUBLIC_ORIGIN']
    version = (options.version or latest_release()).removeprefix('v')
    if not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise Problem(f'{version!r} is not a release version such as 0.1.43.')
    installed = released(image)
    if installed == version:
        say(f'Release {version} is already installed.')
        return None
    if installed and number(version) < number(installed):
        raise Problem(f'{version} is older than the installed {installed}. To go back, set IMAGE and restore the '
                      'backup made before the update; see docs/RECOVERY.md.')
    say(f'Checking the update from {image} to {version} ...')
    if git('symbolic-ref', '--short', 'HEAD', check=False) != 'main' or git('status', '--porcelain'):
        raise Problem('The checkout must be on branch main without local changes.')
    git('fetch', '--quiet', 'origin', 'main', 'tag', f'v{version}')
    target, commit = git('rev-parse', f'v{version}^{{commit}}'), git('rev-parse', 'HEAD')
    for what, revision in (('This checkout', commit), (f'Release {version}', target)):
        if git('merge-base', '--is-ancestor', revision, 'origin/main', check=False) is None:
            raise Problem(f'{what} has commits that are not in origin/main.')
    if installed and installed != checkout_version():  # already pulled: the way back is still the installed release
        git('fetch', '--quiet', 'origin', 'tag', f'v{installed}')
        commit = git('rev-parse', f'v{installed}^{{commit}}')
    if not healthy(origin) and not options.allow_unhealthy:
        raise Problem(f'The app does not answer at {origin}/healthz now. Fix it first, or use --allow-unhealthy.')
    data = volume()
    if not data:
        raise Problem(f'The Docker volume {VOLUME} does not exist or Docker does not answer.')
    facts = as_root(inspect, root=str(ROOT), data=data, full=True)
    if facts['integrity'] != 'ok':
        raise Problem(f"The database cannot be read or is damaged: {facts['integrity']}")
    refuse_gpu_work(facts)
    # The volume gets the app's own copy before a migration and, on a rollback, the restored database.
    if (facts['data_free'] < 3 * facts['bytes'] + 3 * GIB or facts['backups_free'] < 2 * facts['bytes'] + GIB):
        raise Problem('Not enough free disk space for the image and the database copies.')
    run('docker', 'pull', RELEASE_IMAGE + version, sudo=True, show=True)
    return {'action': 'update', 'phase': 'prepared', 'version': version, 'commit': target, 'from_image': image,
            'from_commit': commit, 'schema': facts['schema'], 'archive': None}


def switch(journal, origin):
    """Stop, back up, change release, start. Every step can be repeated after an interruption."""
    data = volume()
    # After a migration the archive is the only way back; until then a fresh one also has the latest messages.
    if not journal['archive'] or as_root(inspect, root=str(ROOT), data=data)['schema'] == journal['schema']:
        compose('stop', 'app')
        say('Backing up the database, .env and secrets ...')
        made = as_root(archive, root=str(ROOT), data=data, target=None, version=released(journal['from_image']),
                       files=False, uid=0, gid=0)
        say(f"Backup: {made['path']}")
        save_journal(journal, archive=made['path'])
    save_journal(journal, phase='switch')
    git('reset', '--quiet', '--keep', journal['commit'])
    set_image(RELEASE_IMAGE + journal['version'])
    start_app()
    if not wait_healthy(origin):
        raise Problem(f"Release {journal['version']} did not become healthy (see `docker compose logs app`).")


def roll_back(journal, origin, reason):
    """Return to the previous release. Always ends with a Problem: the update did not succeed."""
    save_journal(journal, phase='rollback')
    say(f"{reason}\nReturning to {journal['from_image']} ...")
    # Before anything uses Compose: the new release's compose.yaml may be what failed.
    git('reset', '--quiet', '--keep', journal['from_commit'])
    set_image(journal['from_image'])
    helper, data = stop_writers(), volume()
    if journal['archive'] and as_root(inspect, root=str(ROOT), data=data)['schema'] != journal['schema']:
        staged = as_root(stage, source=journal['archive'], root=str(ROOT), data=data, latest=journal['schema'])
        save_journal(journal, replaced=f"a replaced-* folder in {Path(staged['stage']).parent}")
        done = as_root(swap, folder=staged['stage'], root=str(ROOT), data=data, only_database=True)
        save_journal(journal, replaced=done['aside'])
    start_app()
    if not wait_healthy(origin):
        raise Problem(f"{reason} {journal['from_image']} was started again but is not healthy either.")
    if journal.get('tools'):
        refresh_host_tools(journal)
    if helper:
        run('systemctl', 'start', f'{GPU_UNIT}.service', sudo=True)
    clear_journal()
    database = (f"The new release had changed the database, so the backup {journal['archive']} was restored. The "
                f"replaced database, with anything written after the update, is kept in {journal['replaced']}."
                if journal.get('replaced') else 'The database had not been migrated and was kept as it is.')
    raise Problem(f"{reason} Back on {journal['from_image']}, which is healthy. {database}")


def update(options):
    require_owner()
    env, journal = read_env(), read_journal()
    origin = env['PUBLIC_ORIGIN'].rstrip('/')
    if journal and journal['action'] == 'restore':
        raise Problem('A restore has to be finished first.')
    if journal and journal['phase'] == 'prepared':
        say('The last update stopped before it changed anything. Starting the app again, then checking anew.')
        start_app()
        wait_healthy(origin)
        clear_journal()
        journal = None
    resumed = journal is not None
    if resumed:
        say(f"Continuing the unfinished update to {journal['version']} (phase: {journal['phase']}).")
    else:
        journal = prepare_update(options, env)
        if not journal:
            return
        save_journal(journal)
    if journal['phase'] == 'rollback':
        roll_back(journal, origin, 'The update had failed and the way back was interrupted.')
    if journal['phase'] != 'helpers':
        try:
            switch(journal, origin)
        except (Problem, OSError) as exc:
            roll_back(journal, origin, str(exc))
    elif not wait_healthy(origin):
        # It was healthy once and may have been used since: going back now could discard work.
        raise Problem(f"The app is not healthy (see `docker compose logs app`). Backup: {journal['archive']}")
    save_journal(journal, phase='helpers')
    refresh_host_tools(journal)
    if not wait_healthy(origin):
        problem = 'The app stopped answering after the host tools were updated.'
        if resumed:
            raise Problem(problem)
        roll_back(journal, origin, problem)
    clear_journal()
    say(f"Release {journal['version']} is installed and healthy. Backup of the previous state: {journal['archive']}")


def size(count):
    return f'{count / GIB:.1f} GiB' if count >= GIB else f'{count / MIB:.1f} MiB'


def backup(options):
    env, data = read_env(), volume()
    if not data:
        raise Problem(f'The Docker volume {VOLUME} does not exist or Docker does not answer.')
    facts = as_root(inspect, root=str(ROOT), data=data)
    say(f"Database: {size(facts['bytes'] or 0)}")
    for name, count in facts['files'].items():
        say(f"{name}: {size(count)}{' (left out: --no-files)' if options.no_files else ''}")
    # An archive you put somewhere yourself is yours, to move on; the default folder is for root only.
    owner = (os.geteuid(), os.getegid()) if options.target else (0, 0)
    made = as_root(archive, root=str(ROOT), data=data, files=not options.no_files, uid=owner[0], gid=owner[1],
                   target=str(Path(options.target).absolute()) if options.target else None,
                   version=released(env.get('IMAGE')))
    say(f"Backup written: {made['path']} ({size(made['bytes'])})")
    say('WARNING: it contains the master key. Whoever has this file can read every stored credential and '
        'conversation. Keep it encrypted, and not only on this host.')
    if not made['private']:
        say('WARNING: this file system cannot restrict access, so other users may read the archive.')


def moment(seconds):
    return time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(seconds))


def span(seconds):
    return f'{seconds / 86400:.1f} days' if seconds >= 2 * 86400 else f'{seconds / HOUR:.0f} hours'


def schedule(options):
    if options.time == 'off':
        require_owner()
        if not schedule_installed():
            say('There is no schedule.')
            return
        say(f'The schedule was removed. Its archives stay in {as_root(remove_schedule)}.')
        return
    if options.time:
        require_owner()
        if len(next_runs(options.time, time.time(), 2)) < 2:
            raise Problem(f'{options.time!r} does not repeat.')
        changes = {'calendar': options.time}
        if options.to:
            changes['target'] = os.path.normpath(Path(options.to).absolute())
            if re.search(r'[\s%"\'\\]', changes['target']):
                raise Problem('Choose a folder without spaces, quotes, % or \\ in its path.')
        if options.keep is not None:
            if options.keep < 1:
                raise Problem('Keep at least 1 archive.')
            changes['keep'] = options.keep
        as_root(install_schedule, root=str(ROOT), **changes)
    elif options.to or options.keep is not None:
        raise Problem('Give the time as well, for example `.venv/bin/dirigentenstab schedule 01:00 --keep 7`.')
    facts = as_root(schedule_facts, root=str(ROOT), data=volume())
    if not facts:
        say('There is no schedule. Example: .venv/bin/dirigentenstab schedule 01:00 --to /mnt/backup/dirigentenstab '
            '--keep 7')
        return
    show_schedule(facts)
    if options.time:
        say(f'To make a backup now: sudo systemctl start {BACKUP_UNIT}.service\n'
            'WARNING: the archives contain the master key. Whoever has one can read every stored credential and '
            'conversation. Encrypt them before they leave this host.')


def show_schedule(facts):
    keep, runs = facts['keep'], next_runs(facts['calendar'], time.time(), facts['keep'] + 1)
    say(f"Time: {facts['calendar']} (local time of this host), next run {moment(runs[0]) if runs else 'never'}")
    if not active(f'{BACKUP_UNIT}.timer'):
        say(f'WARNING: {BACKUP_UNIT}.timer is not active, so nothing runs.')
    if facts['problem']:
        say(f"Folder: {facts['target']}\nWARNING: {facts['problem']}")
    else:
        say(f"Folder: {facts['target']} on the drive mounted at {facts['mount']}, {size(facts['free'])} free, "
            f"{facts['count']} archives")
        if facts['same_drive']:
            say("WARNING: this is the drive with the app's data. If it fails, the archives are lost too, unless they "
                'are uploaded or copied elsewhere.')
    if runs:
        say(f"Keep: {keep}, which reaches back about {span(runs[-1] - runs[0])}. One archive takes about "
            f"{size(facts['one'])}; plan {size(keep * facts['one'] + facts['run'] + GIB)}, including room to write the "
            'next one.')
    say("CloudStack: its databases and settings are included" if facts['databases'] else
        'CloudStack: its databases are not on this host, so back them up where they are')
    last, error = facts.get('last'), facts.get('error')
    say(f"Last good backup: {moment(last['at'])}, {last['path']}" if last else 'Last good backup: none yet')
    if error:
        say(f"WARNING: the run of {moment(error['at'])} failed: {error['text']}")
    if time.time() > facts['overdue']:
        say('WARNING: the backup is overdue.')
    if not watchdog_installed():
        say('The platform watchdog is not installed, so the app cannot show an overdue backup; `doctor` does.')


def confirm(question, word=None):
    """Ask for y or yes; with `word`, only that word typed out counts."""
    signal.signal(signal.SIGINT, signal.default_int_handler)  # Ctrl+C must end the prompt itself
    try:
        answer = input(f'{question} ' if word else f'{question} [y/N] ').strip()
        return answer == word if word else answer.lower() in ('y', 'yes')
    except (EOFError, KeyboardInterrupt):
        say('')
        return False
    finally:
        catch_signals()


def restore(options):
    require_owner()
    source = str(Path(options.archive).absolute())
    env = read_env() if (ROOT / '.env').exists() else {}
    image = env.get('IMAGE') or RELEASE_IMAGE + checkout_version()
    if not volume():
        run('docker', 'volume', 'create', VOLUME, sudo=True)
    data = volume()
    say(f'Checking {source} against {image} ...')
    count = ('import pathlib, dirigentenstab as d; '
             'print(max(int(p.stem) for p in (pathlib.Path(d.__file__).parent / "migrations").glob("*.sql")))')
    latest = int(run('docker', 'run', '--rm', '--network', 'none', image, 'python', '-c', count, sudo=True))
    found = as_root(stage, source=source, root=str(ROOT), data=data, latest=latest)
    say(f"Backup of {found['created'] or 'unknown time'}, release {found['version'] or 'unknown'}, database schema "
        f"{found['schema']} (installed release: {latest}). Extra files: {', '.join(found['files']) or 'none'}.")
    if found['missing']:
        say(f"Not in the backup, the current ones stay: {', '.join(found['missing'])}")
    if found['cloudstack']:
        say("The backup also has CloudStack's databases and settings. They are not restored here; see docs/BACKUP.md.")
    if not found['key_checked']:
        say('WARNING: the database holds nothing encrypted yet, so the master key could not be checked.')
    if as_root(inspect, root=str(ROOT), data=data)['gpu_pending'] != 0:
        say('WARNING: a GPU operation is unfinished; its record in the restored database may be older.')
    if not options.yes and not confirm('Stop the app and replace its database, .env, master key and TLS files?'):
        as_root(discard, folder=found['stage'])
        raise Problem('Cancelled.')
    journal = {'action': 'restore', 'source': source, 'holding': str(Path(found['stage']).parent)}
    save_journal(journal)
    helper = stop_writers()
    done = as_root(swap, folder=found['stage'], root=str(ROOT), data=data, image=image)
    for path in done['skipped']:
        say(f'WARNING: {path} is a link and was not replaced.')
    start_app()
    good = wait_healthy(read_env()['PUBLIC_ORIGIN'].rstrip('/'))
    clear_journal()
    if helper:
        run('systemctl', 'start', f'{GPU_UNIT}.service', sudo=True)
    kept = f"The previous state is kept in {done['aside']}"
    if not good:
        raise Problem(f"The backup is in place, but the app is not healthy (see `docker compose logs app`). {kept}; "
                      f"`.venv/bin/dirigentenstab restore {done['aside']}` brings it back.")
    say(f'Restored and healthy. {kept}; delete that folder once you no longer need it.')


def app_containers():
    """Names of the app's containers, running or not, after checking that they belong to this checkout."""
    if not shutil.which('docker'):
        return []
    names = []
    for line in run('docker', 'ps', '--all', *APP_CONTAINER, '--format',
                    '{{.Names}}\t{{.Label "com.docker.compose.project.working_dir"}}', sudo=True).splitlines():
        name, _, folder = line.partition('\t')
        if folder and Path(folder).resolve() != ROOT and Path(folder, 'compose.yaml').exists():
            raise Problem(f'The app on this host was started from {folder}. Run the command there.')
        names.append(name)
    return names


def uninstall(options):
    """Remove the app and its helpers. Every step skips what is already gone, so it can be repeated at any point."""
    require_owner()
    units = [unit for unit in HELPERS if options.vm_network or unit not in VM_NETWORK]
    containers = app_containers()
    docker = shutil.which('docker')
    networks = run('docker', 'network', 'ls', *APP_LABELS, '--format', '{{.Name}}', sudo=True).split() if docker else []
    data = volume() if docker else None
    refuse_gpu_work(as_root(inspect, root=str(ROOT), data=data))
    found = as_root(remains, root=str(ROOT), data=data, units=units)
    app = [*(f'container {name}' for name in containers), *(f'Docker network {name}' for name in networks),
           *found['helpers'], *([f"system group {found['group']}"] if found['group'] else [])]
    stored = [*([f'Docker volume {VOLUME} with the database: all conversations, settings and credentials']
                if data else []), *found['data']]
    if journal := read_journal():
        say(f'WARNING: {recovery(journal)}')
    if not app and not (options.data and stored):
        say('Nothing of the app is installed on this host.')
    if app:
        say('This will be stopped and removed:\n' + '\n'.join(f'  {item}' for item in app))
    if stored and not options.data:
        say('Your data stays (`uninstall --data` deletes it):\n' + '\n'.join(f'  {item}' for item in stored))
    for path in found['elsewhere']:
        say(f'This secret is outside secrets/ and stays: {path}')
    if found['archives']:
        say(f"The archives of the scheduled backup stay: {found['archives']}")
    if found['vm_network']:
        say("These helpers stay, because the VMs' way to the Internet or your access to them can depend on them "
            '(`uninstall --vm-network` removes them too):\n' + '\n'.join(f'  {path}' for path in found['vm_network']))
    say('CloudStack with its VMs, networks and the accounts made for the agents, Docker with the downloaded images, '
        f"what else setup keeps in {GPU_CONFIG.parent}, such as CloudStack's credentials, and the checkout {ROOT} are "
        'not touched.')
    if not app and not (options.data and stored):
        return
    if app and not confirm('Type "uninstall" to remove the app:', 'uninstall'):
        raise Problem('Cancelled. Nothing was changed.')
    if options.data and stored:
        say('This data will be DELETED for good. Without a backup elsewhere, nothing brings it back:\n'
            + '\n'.join(f'  {item}' for item in stored))
        if not confirm('Type "delete data" to delete it:', 'delete data'):
            raise Problem('Cancelled. Nothing was changed.')
    if containers:
        run('docker', 'stop', *containers, sudo=True)
    try:  # again: agents went on working until now
        refuse_gpu_work(as_root(inspect, root=str(ROOT), data=data))
    except Problem:
        if containers:
            run('docker', 'start', *containers, sudo=True)
        raise
    as_root(remove_helpers, units=units)
    as_root(own_environment, root=str(ROOT))  # so that the checkout can be deleted without sudo
    if containers:
        run('docker', 'rm', *containers, sudo=True)
    for name in networks:
        if run('docker', 'network', 'rm', name, sudo=True, check=False) is None:
            say(f'WARNING: the Docker network {name} is used by another container and stays.')
    if options.data:
        if data:  # first: if another container uses it, nothing is deleted
            run('docker', 'volume', 'rm', VOLUME, sudo=True)
        as_root(remove_data, root=str(ROOT), data=data)
        clear_journal()
        say('The app is uninstalled and its data is deleted. secrets/ is gone with everything in it, also a CloudStack '
            'API key file saved there. A new installation starts from the beginning, with a new '
            ".env: see docs/INSTALLATION.md. The old agents' accounts are still in CloudStack, and setup stops when it "
            'finds them: delete them there if you no longer need them (without an INSTANCE_NAME, the domain Agents and '
            'the account ds-global-admin), or set a new INSTANCE_NAME in .env.')
        return
    say('The app is uninstalled. To install it again: sudo ./setup.sh --install --existing')


def days_left(pem):
    from cryptography import x509
    certificate = x509.load_pem_x509_certificate(pem.encode())
    # Ubuntu 24.04's own python3-cryptography (41) has only the older name, for the same time without a zone.
    end = getattr(certificate, 'not_valid_after_utc', None) or certificate.not_valid_after.replace(tzinfo=UTC)
    return (end - datetime.now(UTC)).days


def cloudstack_api(url):
    request = urllib.request.Request(url + '?command=listCapabilities&response=json', headers=CLIENT)
    try:
        with urllib.request.urlopen(request, timeout=5) as reply:
            status = reply.status
    except urllib.error.HTTPError as exc:  # an unauthenticated call is answered with 401
        status = exc.code
    except OSError as exc:
        yield 'fail', f'API not reachable ({exc})'
        return
    yield ('ok', 'API reachable') if status < 500 and status != 404 else ('fail', f'API answers with status {status}')


def doctor(options):
    failed = []

    def report(level, text):
        say(f'{level:<5} {text}')
        if level == 'fail':
            failed.append(text)

    def check(subject, probe):
        """A part that is missing or broken must not hide the others."""
        try:
            for level, text in probe():
                report(level, f'{subject}: {text}')
        except (Interrupted, KeyboardInterrupt):
            raise
        except Exception as exc:
            report('warn', f'{subject}: could not be checked ({exc or type(exc).__name__})')

    def expiry(pem):
        days = days_left(pem)
        yield 'fail' if days < 0 else 'warn' if days < 30 else 'ok', f'valid for {days} more days'

    def space(free):
        yield 'fail' if free < GIB else 'warn' if free < 5 * GIB else 'ok', f'{size(free)} free'

    env = {}
    try:
        env = read_env()
    except Problem as exc:
        report('fail', str(exc))
    origin = env.get('PUBLIC_ORIGIN', '').rstrip('/')

    def release():
        installed = released(env.get('IMAGE'))
        if not installed:
            yield 'warn', f"IMAGE is {env.get('IMAGE') or 'not set'}, not a published release"
        if installed and installed != checkout_version():
            yield 'warn', f'the checkout is at {checkout_version()}, the app at {installed}'
        latest = latest_release()
        if installed:
            yield (('warn', f'{installed} installed, {latest} available') if number(installed) < number(latest)
                   else ('ok', f'{installed} is the latest'))

    def health():
        yield ('ok', 'answers at PUBLIC_ORIGIN') if healthy(origin) else ('fail', f'no answer at {origin}/healthz')

    def served():
        address = urlsplit(origin)
        yield from expiry(ssl.get_server_certificate((address.hostname, address.port or 443), timeout=5))

    def gpu():
        if not gpu_installed():
            yield 'ok', 'not installed'
            return
        yield ('ok', 'active') if active(f'{GPU_UNIT}.socket') else ('fail', 'its socket is not active')
        if run('systemctl', 'is-failed', f'{GPU_UNIT}.service', check=False) is not None:
            yield 'fail', 'its service has failed'
        if gpu_outdated():
            yield 'warn', 'not the version of this checkout: sudo .venv/bin/python scripts/install_gpu_helper.py --auto'

    def watchdog():
        if not watchdog_installed():
            yield 'ok', 'not installed'
            return
        yield ('ok', 'active') if active(f'{WATCHDOG_UNIT}.timer') else ('fail', 'its timer is not active')
        if watchdog_outdated():
            yield 'warn', 'not the version of this checkout: sudo python3 scripts/install_platform_watchdog.py'
        status = json.loads(PLATFORM_STATUS.read_text())
        if time.time() - status['updated'] > 300:
            yield 'warn', 'its status is older than five minutes'
        elif not status.get('healthy'):
            yield 'warn', 'reports: ' + '; '.join(status.get('issues') or ['platform unhealthy'])

    def timer():
        if not schedule_installed():
            yield 'ok', 'none set up; see `.venv/bin/dirigentenstab schedule` and docs/BACKUP.md'
            return
        yield ('ok', 'timer active') if active(f'{BACKUP_UNIT}.timer') else ('fail', 'its timer is not active')
        if schedule_outdated():
            yield 'warn', 'not the version of this checkout: run `.venv/bin/dirigentenstab schedule TIME` again'

    if journal := read_journal():
        report('warn', recovery(journal))
    check('Release', release)
    if origin:
        check('App', health)
        check('Certificate at PUBLIC_ORIGIN', served)
    if env.get('CLOUDSTACK_URL'):
        check('CloudStack', lambda: cloudstack_api(env['CLOUDSTACK_URL']))
    check('GPU helper', gpu)
    check('Platform watchdog', watchdog)
    check('Scheduled backup', timer)

    data = None if options.no_sudo else volume()
    facts = None if options.no_sudo else as_root(inspect, check=False, root=str(ROOT), data=data, full=True)
    if not facts:
        report('warn', 'Database, backups, certificate file and disk space: not checked, they need sudo')
        return int(bool(failed))

    def database():
        if facts['schema'] is None:
            yield 'fail', 'missing or unreadable'
            return
        known = max(int(path.stem) for path in (ROOT / 'dirigentenstab/migrations').glob('*.sql'))
        yield ('ok' if facts['schema'] <= known else 'fail',
               f"schema {facts['schema']} (checkout: {known}), {size(facts['bytes'])}")
        yield ('ok' if facts['integrity'] == 'ok' else 'fail'), f"integrity: {facts['integrity']}"

    def backups():
        if not facts['backups']:
            yield 'ok' if (facts['schedule'] or {}).get('last') else 'warn', f'none in {BACKUPS}'
            return
        age = (time.time() - max(changed for changed, _ in facts['backups'])) / 86400
        yield 'ok', (f"{len(facts['backups'])} in {BACKUPS}, {size(sum(count for _, count in facts['backups']))}, "
                     f'newest {age:.0f} days old')

    def last_run():
        state = facts['schedule']
        last = f"last good one {moment(state['last']['at'])}" if state.get('last') else 'none yet'
        yield ('fail', f'overdue, {last}') if time.time() > state['overdue'] else ('ok', last)
        if state.get('error'):
            yield 'warn', f"the run of {moment(state['error']['at'])} failed: {state['error']['text']}"

    if not data:
        report('fail', f'Docker does not answer or the volume {VOLUME} is missing')
    else:
        check('Database', database)
        check('Disk space, data', lambda: space(facts['data_free']))
    if facts['certificate']:
        check('Certificate file', lambda: expiry(facts['certificate']))
    else:
        report('warn', 'Certificate file: missing or unreadable')
    check('Disk space, backups', lambda: space(facts['backups_free']))
    check('Backups', backups)
    if schedule_installed():
        check('Scheduled backup', last_run)
    return int(bool(failed))


def catch_signals():
    for signum in SIGNALS:
        signal.signal(signum, lambda received, _: interrupted.append(received))


def main():
    if len(sys.argv) < 2:
        from dirigentenstab.web import main as run_app
        return run_app()
    parser = argparse.ArgumentParser(prog='dirigentenstab', description='Without a command, runs the application. '
                                     'The commands maintain an installation from its checkout on the host.')
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('update', help='install a published release, going back if it is not healthy')
    command.add_argument('version', nargs='?', help='default: the latest release')
    command.add_argument('--allow-unhealthy', action='store_true', help='start even if the app does not answer now')
    command = commands.add_parser('backup', help='write database, .env, master key, TLS and agent files to one file')
    command.add_argument('target', nargs='?', help=f'file or existing folder (default: {BACKUPS})')
    command.add_argument('--no-files', action='store_true', help=f'leave out {" and ".join(FILES)}')
    command = commands.add_parser('schedule', help='back up regularly into a folder; without a time, show the schedule')
    command.add_argument('time', nargs='?', help='daily time such as 01:00, a systemd calendar expression in quotes such '
                         'as "*-*-* 00/6:00:00", or `off`; in the local time of this host')
    command.add_argument('--to', metavar='FOLDER', help='existing folder that belongs to root')
    command.add_argument('--keep', type=int, metavar='N', help='number of archives (default: 7)')
    command = commands.add_parser('restore', help='check a backup completely, then replace the current state with it')
    command.add_argument('archive', help='a backup, or a replaced-* folder kept by an earlier update or restore')
    command.add_argument('--yes', action='store_true', help='do not ask for confirmation')
    command = commands.add_parser('doctor', help='read-only checks; exit code 1 if one fails')
    command.add_argument('--no-sudo', action='store_true', help='skip the checks that need root')
    command = commands.add_parser('uninstall', help='remove the app and its host helpers, after asking; keeps your data')
    command.add_argument('--data', action='store_true', help='also delete the data volume, secrets/, .env and '
                         f'{BACKUPS}, after asking again')
    command.add_argument('--vm-network', action='store_true', help="also remove the helpers for the VMs' Internet and "
                         'Tailscale access')
    options = parser.parse_args()
    if not (ROOT / 'compose.yaml').exists():
        sys.exit('Run this on the host, from the installation\'s checkout.')
    interrupted.clear()
    catch_signals()
    try:
        if options.command != 'doctor' and vars(options).get('time', True):  # both only look
            lock()
        return {'update': update, 'backup': backup, 'schedule': schedule, 'restore': restore, 'doctor': doctor,
                'uninstall': uninstall}[options.command](options)
    except Interrupted:
        changed = options.command in ('update', 'restore')
        say('\nInterrupted. ' + (recovery(read_journal()) if changed else '`.venv/bin/dirigentenstab schedule` shows what is set.'
                                 if options.command == 'schedule' else 'Run `.venv/bin/dirigentenstab uninstall` again to see '
                                 'what is left.' if options.command == 'uninstall' else 'Nothing was changed.'))
        return 130
    except (Problem, OSError) as exc:
        say(f'\nFAILED: {exc}')
        if options.command in ('update', 'restore') and (journal := read_journal()):
            say(recovery(journal))
        return 1


if __name__ == '__main__':
    sys.exit(main() if ROOT else root_main())

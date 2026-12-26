import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from cryptography.fernet import Fernet

# Pre-migration copies kept beside the database, at most one per schema version.
BACKUPS_KEPT = 3


def backup_database(database: Path) -> Path:
    """Copy the database consistently beside itself (mode 0600) and drop surplus older copies."""
    source = sqlite3.connect(database, timeout=15)
    partial = None
    try:
        version = source.execute('PRAGMA user_version').fetchone()[0]
        stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')
        target = database.with_name(f'{database.name}.backup-{stamp}-v{version}')
        partial = target.with_name(target.name + '.partial')
        os.close(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        copy = sqlite3.connect(partial)
        try:
            source.backup(copy)
        finally:
            copy.close()
        if os.geteuid() == 0:  # root setup/recovery tools: leave the copy to the application's user
            owner = database.stat()
            os.chown(partial, owner.st_uid, owner.st_gid)
        with partial.open('rb') as file:
            os.fsync(file.fileno())
        partial.replace(target)
    finally:
        source.close()
        if partial:
            partial.unlink(missing_ok=True)
    # A migration that keeps failing restarts the app repeatedly: replacing the copy of the same schema version
    # keeps those restarts from pushing out the copy made before the upgrade began.
    older = sorted((path for path in database.parent.glob(f'{database.name}.backup-*')
                    if path != target and not path.name.endswith('.partial')), reverse=True)
    same = [path for path in older if path.name.endswith(f'-v{version}')]
    for path in same + [path for path in older if path not in same][BACKUPS_KEPT - 1:]:
        path.unlink(missing_ok=True)
    return target


class Store:
    def __init__(self, database: str, key_file: str):
        self.path = Path(database)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cipher = Fernet(Path(key_file).read_bytes().strip())
        migrations = sorted((Path(__file__).parent / 'migrations').glob('*.sql'))
        latest = int(migrations[-1].stem)
        with self.connect() as conn:
            conn.autocommit = True  # otherwise executescript commits first and gives up the lock
            if self._version(conn, latest) < latest:
                # One process checks, copies and migrates; another waits here and then finds nothing left to do.
                conn.execute('BEGIN IMMEDIATE')
                version = self._version(conn, latest)
                # Version 0 is a fresh database: nothing to preserve.
                if 0 < version < latest:
                    try:
                        backup_database(self.path)
                    except (OSError, sqlite3.Error) as exc:
                        raise RuntimeError(f'Could not copy the database before migrating it ({exc}); nothing was '
                                           'changed. Free disk space or fix permissions, then start again.') from exc
                for migration in migrations:
                    if int(migration.stem) > version:
                        conn.executescript(migration.read_text())
                conn.execute(f'PRAGMA user_version={latest}')
                conn.execute('COMMIT')
            conn.execute('PRAGMA journal_mode=WAL')
        os.chmod(self.path, 0o600)

    @staticmethod
    def _version(conn, latest):
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version > latest:
            raise RuntimeError(
                f'Database schema version {version} is newer than this Dirigentenstab release knows ({latest}). '
                'Run the newer release again, or stop the app and restore the copy made before the upgrade; '
                'see docs/RECOVERY.md.')
        return version

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def all(self, sql, args=()):
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(sql, args)]

    def one(self, sql, args=()):
        rows = self.all(sql, args)
        return rows[0] if rows else None

    def execute(self, sql, args=()):
        with self.connect() as conn:
            return conn.execute(sql, args).rowcount

    def seal(self, value):
        return self.cipher.encrypt(json.dumps(value).encode())

    def open(self, value):
        return json.loads(self.cipher.decrypt(value))

    def audit(self, actor, operation, target='', status='ok'):
        self.execute('INSERT INTO audit(created,actor,operation,target,status) VALUES(?,?,?,?,?)',
                     (time.time(), actor, operation, target, status))

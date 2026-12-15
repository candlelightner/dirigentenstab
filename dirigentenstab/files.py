"""VM file transfers over the managed SFTP connection: session-bound download grants and upload helper."""
import asyncio
from contextlib import suppress
import posixpath
import os
import re
import secrets
import shlex
import shutil
import stat
import tempfile
import time
from datetime import datetime, timezone
from urllib.parse import quote

import asyncssh
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from .images import MEDIA_TYPES, validate_image

PREFIX = '/vm-files/'
GRANT_SECONDS = 60
MAX_UPLOAD = 100 * 1024 * 1024
CHUNK = 256 * 1024
UPLOAD_LIMIT_TEXT = f'{MAX_UPLOAD // 1024 // 1024} MiB'
PASTE_DIR = '/tmp/dirigentenstab-pastes'


def paste_command(agent_id, name):
    """Fixed command that writes stdin into the agent's container; `agent_id` is service-validated, `name` hub-generated."""
    script = f'umask 077; [ ! -L {PASTE_DIR} ] && mkdir -p {PASTE_DIR} && cat > {PASTE_DIR}/{name} && chmod 600 {PASTE_DIR}/{name}'
    return f'sudo -n docker exec -i -u dev {shlex.quote('ws-' + agent_id)} sh -c {shlex.quote(script)}'


async def store_paste(conn, media_type, data, agent_id=None):
    """Write a validated image to the terminal target (agent container over `conn`, or the VM by SFTP); returns its path."""
    validate_image(media_type, data)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    name = f'paste-{stamp}-{secrets.token_hex(4)}.{MEDIA_TYPES[media_type]}'
    path = f'{PASTE_DIR}/{name}'
    if agent_id:
        async with asyncio.timeout(30):
            result = await conn.run(paste_command(agent_id, name), input=data, check=False, encoding=None)
        if result.returncode:
            raise OSError('Could not write the image in the agent container')
    else:
        async with asyncio.timeout(30):
            async with conn.start_sftp_client() as sftp:
                try:
                    info = await sftp.lstat(PASTE_DIR)
                except (asyncssh.SFTPNoSuchFile, FileNotFoundError):
                    await sftp.makedirs(PASTE_DIR, exist_ok=True)
                    info = await sftp.lstat(PASTE_DIR)
                if not stat.S_ISDIR(info.permissions or 0):
                    raise OSError(f'{PASTE_DIR} is not a directory')
                await sftp.chmod(PASTE_DIR, 0o700)
                async with sftp.open(path, 'wb') as out:
                    await out.write(data)
                await sftp.chmod(path, 0o600)
    return path


def use_spool_dir(path):
    """Spool uploads on disk (the data volume) instead of the small /tmp tmpfs; wipe leftovers from a previous run."""
    if os.path.islink(path) or (os.path.exists(path) and (not os.path.isdir(path) or os.stat(path).st_uid != os.getuid())):
        raise RuntimeError(f'Upload spool {path} is not a directory owned by this user')
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, mode=0o700, exist_ok=True)
    tempfile.tempdir = path


def disposition(path):
    name = re.sub(r'[\x00-\x1f\x7f"\\]', '', posixpath.basename(path)) or 'download'
    return f'attachment; filename="{name.encode("ascii", "replace").decode().replace("?", "_")}"; filename*=UTF-8\'\'{quote(name)}'


async def store_upload(sftp, directory, upload, overwrite=False):
    """Stream one NiceGUI upload into `directory`; the caller asks before overwriting."""
    name = upload.name
    if not name or name in {'.', '..'} or '/' in name or '\0' in name:
        raise ValueError(f'Invalid file name: {name!r}')
    if upload.size() > MAX_UPLOAD:
        raise ValueError(f'{name} exceeds the {UPLOAD_LIMIT_TEXT} upload limit')
    target = posixpath.join(directory, name)
    mode = None
    if not overwrite:
        try:
            await asyncio.wait_for(sftp.lstat(target), timeout=15)
            raise FileExistsError(name)
        except (asyncssh.SFTPNoSuchFile, FileNotFoundError):
            pass
    else:
        try:
            attrs = await asyncio.wait_for(sftp.lstat(target), timeout=15)
        except (asyncssh.SFTPNoSuchFile, FileNotFoundError):
            pass
        else:
            if stat.S_ISREG(attrs.permissions or 0) and attrs.permissions is not None:
                mode = attrs.permissions & 0o777
    temp = posixpath.join(directory, f'.upload-{secrets.token_hex(8)}')
    try:
        async with asyncio.timeout(30):
            handle = await sftp.open(temp, 'wb', attrs=asyncssh.SFTPAttrs(permissions=0o600))
        async with handle:
            chunks = upload.iterate(chunk_size=CHUNK)
            while True:
                async with asyncio.timeout(30):
                    chunk = await anext(chunks, None)
                if chunk is None:
                    break
                async with asyncio.timeout(30):
                    await handle.write(chunk)
        async with asyncio.timeout(15):
            if mode is not None and mode != 0o600:
                await sftp.chmod(temp, mode)
            if overwrite:
                await sftp.posix_rename(temp, target)
            else:
                try:
                    await sftp.rename(temp, target)
                except asyncssh.SFTPFailure:
                    raise FileExistsError(name) from None
    except BaseException:
        with suppress(Exception):
            async with asyncio.timeout(10):
                await sftp.remove(temp)
        raise


class VMFiles:
    def __init__(self, service):
        self.service = service
        self.grants = {}

    def grant(self, identity, vm_id, path):
        now = time.time()
        self.grants = {key: grant for key, grant in self.grants.items() if grant[3] > now}
        if len(self.grants) >= 256:
            raise ValueError('Too many pending downloads; retry shortly')
        token = secrets.token_urlsafe(32)
        self.grants[token] = (identity['_session'], vm_id, path, now + GRANT_SECONDS)
        return PREFIX + token

    def install(self, app):
        """Install behind the application's existing SessionGuard middleware."""
        @app.get(PREFIX + '{token}')
        async def download(request: Request, token: str):
            identity = request.scope.get('ds_identity', {})
            grant = self.grants.pop(token, None)  # Single use.
            if not grant or grant[3] <= time.time() or identity.get('_session') != grant[0]:
                raise HTTPException(403, 'Download link expired')
            _, vm_id, path, _ = grant
            conn = None
            try:
                async with asyncio.timeout(30):
                    conn, _ = await self.service.open_vm_connection(identity, vm_id, 'vm-file-download')
                    sftp = await conn.start_sftp_client()
                    attrs = await sftp.stat(path)
                    if not stat.S_ISREG(attrs.permissions or 0):
                        raise ValueError('Only regular files can be downloaded')
                    handle = await sftp.open(path, 'rb')
            except BaseException as exc:  # Failed authorization, SFTP error, or cancellation: never leak a 500 or connection.
                if conn:
                    conn.close()
                if not isinstance(exc, Exception):
                    raise
                refused = isinstance(exc, (PermissionError, ValueError))
                raise HTTPException(403 if refused else 404, str(exc) if refused else 'File unavailable') from None

            async def stream():
                try:
                    while True:
                        async with asyncio.timeout(30):
                            chunk = await handle.read(CHUNK)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    conn.close()

            return StreamingResponse(stream(), media_type='application/octet-stream', headers={
                'content-disposition': disposition(path), **({'content-length': str(attrs.size)} if attrs.size is not None else {})})

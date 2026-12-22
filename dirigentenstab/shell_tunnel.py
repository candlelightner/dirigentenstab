"""Hub-held reverse SSH forward that lets agent-shell containers reach the hub's MCP endpoint however the hub is exposed.

The hub keeps one SSH connection to the designated shell host and asks sshd to listen on the shell network's gateway
address. Each forwarded connection is handled here and piped to a restricted in-process server (MCP export and /healthz only) on a private unix socket, so containers speak plain
HTTP over the VM-local bridge while SSH carries it to the hub. Per-agent bearer keys still authorize every call.
"""

import asyncio
from contextlib import suppress
import logging
import os
import shutil
import tempfile

import asyncssh
import uvicorn
from starlette.responses import PlainTextResponse

from .shell_image import grants

SHELL_TUNNEL_PORT = 3901
SWEEP_SECONDS = 30
GATEWAY = "{{(index .IPAM.Config 0).Gateway}}"
log = logging.getLogger(__name__)


class Restricted:
    """Forward only the MCP export and /healthz to the app; everything else (login, UI, websockets) is a 404."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '')
        if scope['type'] == 'http' and (path == '/healthz' or path == '/mcp' or path.startswith('/mcp/')):
            return await self.app(scope, receive, send)
        if scope['type'] == 'http':
            return await PlainTextResponse('Not found', status_code=404)(scope, receive, send)
        if scope['type'] == 'websocket':
            await receive()
            await send({'type': 'websocket.close', 'code': 1008})


async def retire_withdrawn(service, conn):
    """Remove agent containers that still hold a secret or login that was withdrawn since they were created.

    A container's environment is fixed when it is created and its terminal session lasts for days, so waiting for the
    next terminal open (which recreates it) would keep a revoked secret in use. Homes are volumes and stay.
    """
    from .service import SHELL_AGENT, SHELL_ENV_DIR
    listed = await conn.run('sudo -n docker ps -a --filter label=dirigentenstab.grants --format "{{.Names}}"', check=False)
    for name in listed.stdout.split() if not listed.returncode else ():
        agent_id = name.removeprefix('ws-')
        if not name.startswith('ws-') or not SHELL_AGENT.fullmatch(agent_id):
            continue
        agent = service.store.one('SELECT * FROM agents WHERE id=?', (agent_id,))
        lock = service._shell_locks.setdefault(agent_id, asyncio.Lock())
        if not agent or lock.locked():  # not one of this hub's agents, or being (re)created right now
            continue
        async with lock:
            found = await conn.run(f"sudo -n docker inspect -f '{{{{index .Config.Labels \"dirigentenstab.grants\"}}}}' {name}", check=False)
            held = set(found.stdout.strip().split(',')) - {''} if not found.returncode else set()
            if not held:
                continue
            try:
                # A revoked agent may hold nothing; its ancestry can no longer be verified, so it is not asked for.
                withdrawn = not agent['enabled'] or 'logins' in held and not service.shell_share_logins()
                if not withdrawn and held - {'logins'}:  # asks CloudStack for the agent's ancestry, so only when needed
                    withdrawn = bool(held - {'logins'} - set(grants((await service.shell_secrets(agent))[2], False)))
            except Exception as exc:  # unverifiable now: the next sweep tries again
                log.warning('Shell grant check for %s failed: %s', agent_id, type(exc).__name__)
                continue
            if withdrawn:
                service.close_agent_terminal_sessions(agent_id, 'withdrawn')
                service.store.audit('hub', 'retire-agent-shell', agent_id)
                await conn.run(f'sudo -n docker rm -f {name}', check=False)
                await conn.run(f'sudo -n rm -f {SHELL_ENV_DIR}/{agent_id}.env', check=False)


class ShellTunnel:
    def __init__(self, service, interval=15):
        self.service, self.interval = service, interval
        self.supervisor = self.worker = self.local = self.socket = None
        self.host, self.up, self.error = '', False, 'not connected yet'
        self.retry = asyncio.Event()

    async def start(self, app):
        """Serve `app` (restricted) on a private unix socket and start following the designated host."""
        if not self.local:
            directory = tempfile.mkdtemp(prefix='dirigentenstab-tunnel-', dir='/tmp')  # mode 0700; short path avoids AF_UNIX 107-byte limit
            self.socket = os.path.join(directory, 'app.sock')
            config = uvicorn.Config(Restricted(app), uds=self.socket, lifespan='off', log_level='warning')
            config.load()
            self.local = uvicorn.Server(config)  # startup/shutdown only: serve() would take over the process's signal handlers
            self.local.lifespan = config.lifespan_class(config)
            await self.local.startup()
        if not self.supervisor or self.supervisor.done():
            self.supervisor = asyncio.create_task(self._supervise())

    async def stop(self):
        tasks = [task for task in (self.supervisor, self.worker) if task]
        self.supervisor = self.worker = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        self.host, self.up = '', False
        if self.local:
            self.local.should_exit = True
            await self.local.shutdown()
            shutil.rmtree(os.path.dirname(self.socket), ignore_errors=True)
            self.local = self.socket = None

    async def pipe(self, reader, writer):
        """Relay one forwarded connection to the restricted local server."""
        if not self.socket:
            writer.close()
            return
        try:
            upstream_reader, upstream_writer = await asyncio.open_unix_connection(self.socket)
        except OSError:
            writer.close()
            return

        async def copy(source, target):
            try:
                while data := await source.read(65536):
                    target.write(data)
                    await target.drain()
                if getattr(target, 'can_write_eof', lambda: False)():
                    target.write_eof()
                else:
                    target.close()
            except (OSError, asyncssh.Error):
                target.close()
        try:
            await asyncio.gather(copy(reader, upstream_writer), copy(upstream_reader, writer))
        finally:
            upstream_writer.close()
            writer.close()

    async def follow(self, host):
        """Hold the tunnel to `host` (restart when it changes or died); stop when empty."""
        if host == self.host and (not host or (self.worker and not self.worker.done())):
            return
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        self.host, self.up, self.error, self.worker = host, False, 'not connected yet', None
        if host:
            self.retry.set()
            self.worker = asyncio.create_task(self._hold(host))

    async def wait_ready(self, seconds=10):
        """'' once the tunnel is up, else the last reason, after waiting up to `seconds`."""
        self.retry.set()
        for _ in range(int(seconds * 5)):
            if self.up:
                return ''
            await asyncio.sleep(0.2)
        return self.error

    async def _supervise(self):
        while True:
            try:
                await self.follow(await self.service.agent_shell_host())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # ambiguous or unresolvable designation: no tunnel until it is settled
                log.warning('Shell tunnel host lookup failed: %s', exc)
                await self.follow('')
            await asyncio.sleep(self.interval)

    async def _hold(self, host):
        delay = 2
        while True:
            try:
                await self._serve(host)
                self.error, delay = 'the SSH connection to the shell host closed', 2
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.error = (str(exc) or type(exc).__name__)[:200]
                log.warning('Shell tunnel: %s', self.error)
            self.up = False
            self.retry.clear()
            try:
                await asyncio.wait_for(self.retry.wait(), delay)
            except TimeoutError:
                pass
            delay = min(delay * 2, 30)

    async def _serve(self, host):
        record = self.service.store.one('SELECT * FROM vm_access WHERE vm_id=?', (host,))
        if not record:
            raise RuntimeError('the shell host has no managed SSH access')
        from .service import SHELL_NETWORK
        address, _ = await self.service.vm_address(await self.service.agent(record['owner_agent']), host)
        conn = await self.service.ssh_connect(address, record, keepalive_interval=15, keepalive_count_max=3)
        try:
            await self._sweep(conn)  # before the forward, so it also runs where sshd refuses that
            async with asyncio.timeout(20):
                found = await conn.run(f"sudo -n docker network inspect -f '{GATEWAY}' {SHELL_NETWORK}", check=False)
            gateway = found.stdout.strip()
            if found.returncode or not gateway:
                raise RuntimeError('the shell network does not exist')
            try:
                async with asyncio.timeout(20):
                    await conn.start_server(lambda *_: self.pipe, gateway, SHELL_TUNNEL_PORT)
            except asyncssh.ChannelListenError:
                raise RuntimeError(f'sshd refused to listen on {gateway}:{SHELL_TUNNEL_PORT}') from None
            async with asyncio.timeout(20):
                bound = await conn.run(f"ss -H -ltn 'sport = :{SHELL_TUNNEL_PORT}'", check=False)
            if not bound.returncode and f'{gateway}:{SHELL_TUNNEL_PORT}' not in bound.stdout:
                raise RuntimeError('sshd did not listen on the shell network gateway (GatewayPorts clientspecified missing)')
            self.up, self.error = True, ''
            closed = asyncio.ensure_future(conn.wait_closed())
            try:
                while not (await asyncio.wait({closed}, timeout=SWEEP_SECONDS))[0]:
                    await self._sweep(conn)
            finally:
                closed.cancel()
        finally:
            conn.close()

    async def _sweep(self, conn):
        try:
            async with asyncio.timeout(60):
                await retire_withdrawn(self.service, conn)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never takes the tunnel down
            log.warning('Shell grant sweep failed: %s', type(exc).__name__)

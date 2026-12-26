import atexit
import base64
import faulthandler
import hashlib
import hmac
import json
import os
import shutil
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from urllib.parse import parse_qsl

import pytest

import dirigentenstab  # noqa: F401 -- before any test imports nicegui: decides on its JSON library


@pytest.fixture
def owners(monkeypatch):
    """Changing owners needs root: {(device, inode): user ID} of files that seem to belong to somebody else."""
    seen, real = {}, os.stat

    def stat(path, **options):
        status = real(path, **options)
        return os.stat_result([*status[:4], seen.get((status.st_dev, status.st_ino), status.st_uid), *status[5:10]])

    def chown(path, uid, gid, **options):
        status = real(path, **options)
        seen[status.st_dev, status.st_ino] = uid

    def give(*paths, uid=0):
        for path in paths:
            chown(path, uid, uid, follow_symlinks=False)
    monkeypatch.setattr(os, 'stat', stat)
    monkeypatch.setattr(os, 'chown', chown)
    return SimpleNamespace(give=give, seen=seen)


@pytest.fixture
def root_environment(owners):
    """Makes the .venv that setup up to 0.1.44 left, with links to files of root outside it."""
    def make(checkout):
        environment, outside = checkout / '.venv', checkout.parent / 'outside'
        (environment / 'bin').mkdir(parents=True)
        (outside / 'folder').mkdir(parents=True)
        for path in (environment / 'bin/pip', environment / 'bin/python', outside / 'file', outside / 'folder/file'):
            path.touch()
        (environment / 'link').symlink_to(outside / 'file')
        (environment / 'folder').symlink_to(outside / 'folder')
        inside, others = [environment, *environment.rglob('*')], [outside, *outside.rglob('*')]
        assert len(inside) == 6 and len(others) == 4
        owners.give(*inside, *others)
        return inside, others
    return make


def java_encode(value):
    """java.net.URLEncoder.encode(value, UTF-8).replaceAll("\\+", "%20"), written independently of the signing code."""
    keep = b'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-*_'
    return ''.join(chr(byte) if byte in keep else f'%{byte:02X}' for byte in value.encode())


def cloudstack_signature(values, secret):
    """The signature ApiServer.verifyRequest of CloudStack 4.23 computes for the parameters it received."""
    unsigned = '&'.join(f'{name}={java_encode(values[name])}' for name in sorted(values) if name.lower() != 'signature')
    return base64.b64encode(hmac.new(secret.encode(), unsigned.lower().encode(), hashlib.sha1).digest()).decode()


@pytest.fixture
def cloudstack():
    """A CloudStack API stand-in that verifies signatures; set `answer(values)` to (status, JSON object or bytes)."""
    fake = SimpleNamespace(requests=[], credentials={'apikey': 'unit-api-key', 'secretkey': 'unit-secret-key'},
                           answer=lambda values: (200, {values['command'].lower() + 'response': {'success': True}}))

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def do_GET(self):  # an unsigned probe, as doctor and setup send it
            self.send_response(401)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0))).decode()
            values = dict(parse_qsl(body, keep_blank_values=True))
            fake.requests.append(SimpleNamespace(values=values, path=self.path, connection=self.client_address,
                                                 headers=dict(self.headers)))
            valid = (values.get('apikey') == fake.credentials['apikey'] and values.get('signatureversion') == '3'
                     and values.get('signature') == cloudstack_signature(values, fake.credentials['secretkey']))
            status, payload = fake.answer(values) if valid else (401, {'errorresponse': {
                'errorcode': 401, 'errortext': 'unable to verify user credentials and/or request signature'}})
            if status is None:  # the change may have been applied, but the answer is lost
                self.close_connection = True
                return
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Set-Cookie', 'JSESSIONID=must-not-be-kept; Path=/')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    Thread(target=server.serve_forever, daemon=True).start()
    fake.settings = SimpleNamespace(cloudstack_url=f'http://127.0.0.1:{server.server_port}/client/api')
    yield fake
    server.shutdown()
    server.server_close()

stderr = None


def pytest_configure():
    global stderr
    stderr = os.dup(2)  # tests run with their output captured
    # The maintenance commands ask for root themselves. No test may get it, also where sudo needs no password.
    blocked = tempfile.mkdtemp(prefix='no-sudo-')
    atexit.register(shutil.rmtree, blocked, ignore_errors=True)
    with open(os.path.join(blocked, 'sudo'), 'w') as stub:
        stub.write('#!/bin/sh\necho "A test called sudo: $*" >&2\nexit 97\n')
    os.chmod(stub.name, 0o755)
    os.environ['PATH'] = blocked + os.pathsep + os.environ['PATH']


def pytest_runtest_logstart():
    # A process that starts no test for 90 seconds prints its stacks. Unlike a timeout per test this also explains a
    # worker that hangs between two tests. The processes take turns, because their output would mix.
    worker = int(os.environ.get('PYTEST_XDIST_WORKER', 'gw-1').removeprefix('gw'))
    faulthandler.dump_traceback_later(90 + 2 * worker, file=stderr)


def pytest_collection_modifyitems(config, items):
    shard = os.environ.get('BROWSER_SHARD')
    if not shard:
        return
    index, count = (int(part) for part in shard.split('/'))
    browser = [item for item in items if item.get_closest_marker('browser')]
    dropped = {id(item) for n, item in enumerate(browser) if n % count != index - 1}
    config.hook.pytest_deselected(items=[item for item in items if id(item) in dropped])
    items[:] = [item for item in items if id(item) not in dropped]

"""The connection test names the real cause and never shows the key or a header value."""

import json
import socket
import ssl
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from fake_anthropic import serve

from dirigentenstab import runtime
from dirigentenstab.provider_check import explain
from dirigentenstab.store import Store

KEY, HEADER = 'sk-live-0123456789abcdef', 'gateway-header-value'


@pytest.fixture
def store(tmp_path):
    master = tmp_path / 'master'
    master.write_bytes(Fernet.generate_key())
    return Store(str(tmp_path / 'state.db'), str(master))


def row(store, url, protocol='chat', key=KEY):
    return {'id': 'p', 'protocol': protocol, 'base_url': url, 'api_key': store.seal(key), 'timeout_seconds': 10,
            'extra_headers': store.seal({'X-Gateway': HEADER})}


@contextmanager
def server(status, body, models=None):
    """Answers every request with `status` and `body`; `models` is the model list, or None for the same error."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.reply(*((200, {'data': [{'id': m} for m in models]}) if models is not None else (status, body)))

        def do_POST(self):
            self.rfile.read(int(self.headers['content-length']))
            self.reply(status, body)

        def reply(self, code, payload):
            data = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header('content-type', 'text/html' if isinstance(payload, str) else 'application/json')
            self.send_header('content-length', str(len(data)))
            self.send_header('x-should-retry', 'false')
            if 300 <= code < 400:
                self.send_header('location', 'http://127.0.0.1:1/elsewhere')
            self.end_headers()
            self.wfile.write(data)
    web = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    Thread(target=web.serve_forever, daemon=True).start()
    try:
        yield f'http://127.0.0.1:{web.server_address[1]}'
    finally:
        web.shutdown()
        web.server_close()


@pytest.mark.parametrize('protocol', ['chat', 'responses', 'anthropic'])
@pytest.mark.parametrize('status,message,expected', [
    (401, 'Incorrect API key provided: sk-live-****cdef.', 'rejected the API key'),
    (403, f'Key {KEY} may not use this model', 'has no access'),
    (404, 'The model `m` does not exist', 'The model m was not found'),
    (404, 'Not here', 'nothing at this path'),
    (429, 'Slow down', 'rate limit'),
    (429, 'You exceeded your current quota', 'no credit'),
    (400, 'Your credit balance is too low', 'no credit'),
    (402, 'Payment required', 'no credit'),
    (400, f'Tools unsupported with {HEADER}', 'refused the request (HTTP 400)'),
    (503, 'Overloaded', 'overloaded (HTTP 503)'),
])
async def test_status_errors_name_the_cause_with_the_providers_words(store, protocol, status, message, expected):
    with server(status, {'error': {'message': message, 'type': 'x'}}, models=['other']) as url:
        result = await runtime.test_provider(row(store, url + '/v1', protocol), 'm', store)
    assert expected in result['error'] and 'Provider: “' in result['error'], result
    assert result['reachable'] and not result['tool_calling']
    for secret in (KEY, HEADER, '****', 'cdef'):
        assert secret not in str(result)


@pytest.mark.parametrize('protocol', ['chat', 'anthropic'])
async def test_wrong_path_redirect_and_a_web_page_are_told_apart(store, protocol):
    with server(404, '<html>nginx</html>') as url:
        error = (await runtime.test_provider(row(store, url, protocol), 'm', store))['error']
    assert 'nothing at this path' in error and 'usually ends in /v1' in error and 'nginx' not in error
    with server(302, '') as url:
        assert 'redirects' in (await runtime.test_provider(row(store, url + '/v1', protocol), 'm', store))['error']
    with server(200, '<html>Welcome</html>') as url:
        error = (await runtime.test_provider(row(store, url + '/v1', protocol), 'm', store))['error']
    assert 'not in the form this protocol uses' in error and 'Welcome' not in error


async def test_an_address_without_a_server_and_an_unknown_name(store):
    with socket.socket() as free:
        free.bind(('127.0.0.1', 0))
        port = free.getsockname()[1]
    result = await runtime.test_provider(row(store, f'http://127.0.0.1:{port}/v1'), 'm', store)
    assert f'Nothing answers at 127.0.0.1:{port}' in result['error'] and not result['reachable']
    result = await runtime.test_provider(row(store, 'http://no-such-host.invalid/v1', 'anthropic'), 'm', store)
    assert 'The name no-such-host.invalid was not found' in result['error']


def test_certificate_tls_and_timeouts(store):
    def caused(outer, inner):
        outer.__cause__ = inner
        return outer
    provider = row(store, 'https://models.example/v1')
    untrusted = ssl.SSLCertVerificationError(1, 'certificate verify failed')
    untrusted.verify_message = 'self-signed certificate'
    assert explain(caused(httpx.ConnectError('x'), untrusted), provider, store) == (
        'The certificate of models.example is not trusted (self-signed certificate). '
        'Use a valid certificate and the name it was issued for.')
    assert 'plain HTTP' in explain(caused(httpx.ConnectError('x'), ssl.SSLError(1, 'WRONG_VERSION_NUMBER')), provider, store)
    assert 'did not respond' in explain(httpx.ConnectTimeout('x'), provider, store)
    assert 'within 10 seconds' in explain(caused(RuntimeError('x'), httpx.ReadTimeout('x')), provider, store)
    assert KEY not in explain(RuntimeError(f'leak {KEY}'), provider, store)


async def test_claude_works_and_a_wrong_protocol_or_model_is_named(store):
    def reply(body):
        last = body['messages'][-1]['content'][0]
        if last['type'] == 'tool_result':
            return [{'type': 'text', 'text': last['content'][0]['text']}]
        nonce = last['text'].split('value ')[1].split(',')[0]
        return [{'type': 'tool_use', 'id': 'toolu_1', 'name': 'probe', 'input': {'value': nonce}}]
    with serve(reply) as fake:
        good = row(store, fake.url + '/v1', 'anthropic', key='test-key')
        assert await runtime.test_provider(good, 'claude-new', store) == {
            'reachable': True, 'authenticated': True, 'model_available': True, 'tool_calling': True, 'error': None}
        assert (await runtime.test_provider({**good, 'base_url': fake.url}, 'claude-new', store))['tool_calling']  # /v1 is optional
        assert 'The model claude-typo was not found' in (await runtime.test_provider(good, 'claude-typo', store))['error']
        assert 'Enter a model ID' in (await runtime.test_provider(good, '', store))['error']
        wrong = await runtime.test_provider({**good, 'protocol': 'chat'}, 'claude-new', store)
        assert 'nothing at this path' in wrong['error'] and 'Check the protocol (OpenAI-compatible' in wrong['error']
        fake.reply = lambda body: [{'type': 'text', 'text': 'pong'}]
        assert 'did not call the test tool' in (await runtime.test_provider(good, 'claude-new', store))['error']


async def test_only_a_platform_administrator_saves_and_the_address_rules_still_hold(store):
    from dirigentenstab.service import Service
    service = Service(store, SimpleNamespace())
    root = {'userid': 'root', 'type': 1}
    saved = await service.save_provider(root, 'Claude', 'anthropic', 'https://api.anthropic.com/v1', KEY, 'm')
    assert store.one('SELECT protocol FROM providers WHERE id=?', (saved,))['protocol'] == 'anthropic'
    for protocol, url in (('claude', 'https://api.anthropic.com'), ('anthropic', 'file:///etc/passwd'),
                          ('anthropic', 'https://user:pass@api.anthropic.com')):
        with pytest.raises(ValueError):
            await service.save_provider(root, 'Bad', protocol, url, KEY, 'm')
    with pytest.raises(PermissionError):
        await service.save_provider({'userid': 'x', 'type': 2}, 'No', 'anthropic', 'https://api.anthropic.com', KEY, 'm')

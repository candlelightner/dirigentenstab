"""A local stand-in for Anthropic's Messages API, for tests: records requests, counts cache hits the way the
documentation describes them, and refuses thinking blocks whose earlier conversation was changed."""

import copy
import hashlib
import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

LEVELS = {name: {'supported': True} for name in ('low', 'medium', 'high', 'xhigh', 'max')}
MODELS = [
    {'type': 'model', 'id': 'claude-new', 'display_name': 'Claude New', 'max_input_tokens': 1000000, 'max_tokens': 128000,
     'capabilities': {'effort': {'supported': True, **LEVELS},
                      'thinking': {'supported': True, 'types': {'adaptive': {'supported': True},
                                                               'disabled': {'supported': False}}}}},
    {'type': 'model', 'id': 'claude-switchable', 'display_name': 'Claude Switchable', 'max_input_tokens': 1000000,
     'max_tokens': 64000, 'capabilities': {'effort': {'supported': True, 'low': {'supported': True}, 'max': None},
                                           'thinking': {'types': {'adaptive': {'supported': True},
                                                                  'disabled': {'supported': True}}}}},
    {'type': 'model', 'id': 'claude-old', 'display_name': 'Claude Old', 'max_input_tokens': 200000, 'max_tokens': 64000,
     'capabilities': {'effort': {'supported': False},
                      'thinking': {'types': {'adaptive': {'supported': False}, 'enabled': {'supported': True}}}}},
]


def _digest(blocks):
    return hashlib.sha256(json.dumps(blocks, sort_keys=True).encode()).hexdigest()


def flatten(body):
    """The prompt in cache order (tools, system, messages) as blocks, and the positions marked for caching."""
    blocks, marks = [], []
    system = body.get('system') or []
    sections = [('tools', body.get('tools') or []),
                ('system', [{'type': 'text', 'text': system}] if isinstance(system, str) else system)]
    for message in body['messages']:
        content = message['content']
        sections.append((message['role'], [{'type': 'text', 'text': content}] if isinstance(content, str) else content))
    for section, items in sections:
        for item in items:
            item = copy.deepcopy(item)
            marked = item.pop('cache_control', None)
            blocks.append([section, item])
            if marked:
                marks.append(len(blocks))
    return blocks, marks


class FakeAnthropic:
    def __init__(self, reply, *, key='test-key', check_thinking=True):
        self.reply, self.key, self.check_thinking = reply, key, check_thinking
        self.requests, self.usage, self.cache = [], [], set()

    def _account(self, body):
        """Tokens read from and written to the cache; one token per block character, to keep the sums obvious."""
        blocks, marks = flatten(body)
        assert len(marks) <= 4, 'the API accepts at most four cache breakpoints'
        size = [len(json.dumps(block)) for block in blocks]
        read = max((end for mark in marks for end in range(mark, max(0, mark - 20), -1)
                    if _digest(blocks[:end]) in self.cache), default=0)
        self.cache.update(_digest(blocks[:mark]) for mark in marks)
        last = max([read, *marks])
        return {'input_tokens': sum(size[last:]), 'cache_read_input_tokens': sum(size[:read]),
                'cache_creation_input_tokens': sum(size[read:last]), 'output_tokens': 7}

    def _stale_thinking(self, body):
        blocks, _ = flatten(body)
        return any(item.get('type') == 'thinking' and item['signature'] != _digest(self._turn(blocks[:index]))
                   for index, (_, item) in enumerate(blocks))

    @staticmethod
    def _turn(blocks):
        while blocks and blocks[-1][0] == 'assistant':  # a signature covers what came before its own answer
            blocks = blocks[:-1]
        return blocks

    def answer(self, body, headers):
        """(status, payload) for one Messages request."""
        def error(status, kind, message):
            return status, {'type': 'error', 'error': {'type': kind, 'message': message}}
        self.requests.append(body)
        if headers.get('x-api-key') != self.key:
            return error(401, 'authentication_error', 'invalid x-api-key')
        if body['model'] not in {model['id'] for model in MODELS}:
            return error(404, 'not_found_error', 'model: ' + body['model'])
        if self.check_thinking and self._stale_thinking(body):
            return error(400, 'invalid_request_error', 'messages.1.content.0: Invalid thinking block. '
                         'The block is bound to a different conversation.')
        content = self.reply(body)
        if isinstance(content, tuple):
            return error(*content)
        signature = _digest(flatten(body)[0])
        content = [{**block, 'signature': signature} if block['type'] == 'thinking' else block for block in content]
        usage = self._account(body)
        self.usage.append(usage)
        stop = 'tool_use' if any(block['type'] == 'tool_use' for block in content) else 'end_turn'
        return 200, {'id': f'msg_{len(self.requests)}', 'type': 'message', 'role': 'assistant', 'model': body['model'],
                     'content': content, 'stop_reason': stop, 'stop_sequence': None, 'usage': usage}

    @staticmethod
    def events(message):
        start = {**message, 'content': [], 'stop_reason': None, 'usage': {**message['usage'], 'output_tokens': 1}}
        yield {'type': 'message_start', 'message': start}
        yield {'type': 'ping'}
        for index, block in enumerate(message['content']):
            if block['type'] == 'error':  # an error inside the open stream
                yield {'type': 'error', 'error': block['error']}
                return
            empty, deltas = {
                'text': lambda b: ({'text': ''}, [{'type': 'text_delta', 'text': b['text']}]),
                'thinking': lambda b: ({'thinking': '', 'signature': ''}, [
                    {'type': 'thinking_delta', 'thinking': b['thinking']},
                    {'type': 'signature_delta', 'signature': b['signature']}]),
                'tool_use': lambda b: ({'input': {}}, [
                    {'type': 'input_json_delta', 'partial_json': json.dumps(b['input'])}]),
            }[block['type']](block)
            yield {'type': 'content_block_start', 'index': index, 'content_block': {**block, **empty}}
            for delta in deltas:
                yield {'type': 'content_block_delta', 'index': index, 'delta': delta}
            yield {'type': 'content_block_stop', 'index': index}
        yield {'type': 'message_delta', 'delta': {'stop_reason': message['stop_reason'], 'stop_sequence': None},
               'usage': {'output_tokens': message['usage']['output_tokens']}}
        yield {'type': 'message_stop'}


@contextmanager
def serve(reply, **options):
    fake = FakeAnthropic(reply, **options)
    fake.paths, fake.headers = [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, body, kind='application/json'):
            self.send_response(status)
            self.send_header('content-type', kind)
            self.send_header('content-length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def record(self):
            fake.paths.append(self.path)
            fake.headers.append({name.lower(): value for name, value in self.headers.items()})

        def do_GET(self):
            self.record()
            if self.path.split('?')[0] != '/v1/models':
                return self.send(404, b'Not Found', 'text/plain')
            if self.headers.get('x-api-key') != fake.key:
                return self.send(401, json.dumps({'type': 'error', 'error': {
                    'type': 'authentication_error', 'message': 'invalid x-api-key'}}).encode())
            self.send(200, json.dumps({'data': MODELS, 'has_more': False}).encode())

        def do_POST(self):
            self.record()
            body = json.loads(self.rfile.read(int(self.headers['content-length'])))
            if self.path.split('?')[0] != '/v1/messages':
                return self.send(404, b'Not Found', 'text/plain')
            status, payload = fake.answer(body, self.headers)
            if status != 200 or not body.get('stream'):
                return self.send(status, json.dumps(payload).encode())
            self.send(200, ''.join(f'event: {event["type"]}\ndata: {json.dumps(event)}\n\n'
                                   for event in fake.events(payload)).encode(), 'text/event-stream')

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    fake.url = f'http://127.0.0.1:{server.server_address[1]}'
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()

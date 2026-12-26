"""Claude through its own API, against a local fake that records what is really sent (see scripts/fake_anthropic.py)."""

import asyncio
import base64
import json
import sqlite3
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fake_anthropic import MODELS, flatten, serve
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart, ThinkingPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from test_runtime import service as runtime_service  # noqa: F401

from dirigentenstab import runtime, thinking
from dirigentenstab.health import load_provider_usage, usage_rows
from dirigentenstab.store import Store

HUMAN = {'userid': 'human'}


@pytest.fixture
def service(runtime_service):  # noqa: F811
    return runtime_service


def text(value):
    return {'type': 'text', 'text': value}


def tool(number, name='execute_api', **args):
    return {'type': 'tool_use', 'id': f'toolu_{number}', 'name': name,
            'input': args or {'command': 'listVirtualMachines', 'params': {'page': number}}}


def thought(value):
    return {'type': 'thinking', 'thinking': value}


def steps(count):
    """An agent that thinks, calls a tool `count` times and then answers, in every turn."""
    def reply(body):
        done = 0
        for message in reversed(body['messages']):
            if message['role'] == 'user' and any(b['type'] == 'tool_result' for b in message['content']):
                done += 1
            elif message['role'] == 'user':
                break
        number = sum(m['role'] == 'assistant' for m in body['messages'])
        return [thought(f'Thought {number}'), tool(number) if done < count else text('Finished')]
    return reply


def use_claude(service, fake, model='claude-new', **agent):
    service.store.execute('UPDATE providers SET protocol=?,base_url=?,api_key=?',
                          ('anthropic', fake.url + '/v1', service.store.seal('test-key')))
    service.store.execute("UPDATE agents SET model=?", (model,))
    for column, value in agent.items():
        service.store.execute(f'UPDATE agents SET {column}=?', (value,))


def provider(service):
    return service.store.one('SELECT * FROM providers')


async def test_every_step_of_a_run_reads_the_whole_earlier_prompt_from_the_cache(service):
    with serve(steps(6)) as fake:
        use_claude(service, fake)
        result = await runtime.Runtime(service).chat(HUMAN, 'parent', None, 'Inspect everything')
    assert result['output'].endswith('Finished') and len(fake.requests) == 7
    for before, after in zip(fake.requests, fake.requests[1:], strict=False):
        old, marks = flatten(before)
        new, _ = flatten(after)
        assert new[:len(old)] == old, 'a later step changed something that was already sent'
        assert len(marks) == 3 and marks[-1] == len(old)  # tools, system prompt, end of the history
        assert before['tools'][-1]['cache_control'] and before['system'][-1]['cache_control']
    for before, after in zip(fake.usage, fake.usage[1:], strict=False):
        assert after['cache_read_input_tokens'] == before['cache_read_input_tokens'] + before['cache_creation_input_tokens']
        assert after['input_tokens'] == 0  # nothing at the full price but the marked, newly written part
    run = service.store.one('SELECT events FROM chat_runs')
    events = [e for e in service.store.open(run['events']) if e['type'] == 'model_request']
    assert [e['cache_read_tokens'] for e in events] == [u['cache_read_input_tokens'] for u in fake.usage]
    assert [e['cache_write_tokens'] for e in events] == [u['cache_creation_input_tokens'] for u in fake.usage]
    assert [e['input_tokens'] for e in events] == [
        u['input_tokens'] + u['cache_read_input_tokens'] + u['cache_creation_input_tokens'] for u in fake.usage]
    assert {e['output_tokens'] for e in events} == {7}
    cached = sum(u['cache_read_input_tokens'] for u in fake.usage)
    assert f'{cached:,} in from cache' in usage_rows(load_provider_usage(service.store)['provider'])[0]


async def test_the_next_turn_reads_the_earlier_turns_from_the_cache_and_keeps_valid_thinking(service):
    with serve(steps(2)) as fake:
        use_claude(service, fake)
        manager = runtime.Runtime(service)
        first = await manager.chat(HUMAN, 'parent', None, 'One')
        count = len(fake.requests)
        await manager.chat(HUMAN, 'parent', first['conversation_id'], 'Two')
    assert len(fake.requests) == 2 * count  # no request had to be repeated
    assert fake.usage[count]['cache_read_input_tokens'] >= fake.usage[count - 1]['cache_read_input_tokens']
    replayed = [b for m in fake.requests[-1]['messages'] for b in m['content'] if b['type'] == 'thinking']
    assert len(replayed) == 5 and all(b['signature'] for b in replayed)


async def test_the_hub_note_stays_where_it_was_first_sent(service):
    service.store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                          ('busy', 'parent', 'human', 'Busy', 1, service.store.seal([])))
    with serve(steps(4)) as fake:
        use_claude(service, fake)
        manager = runtime.Runtime(service)
        service.store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) '
                              "VALUES('other','busy','running','parent',1,1,?)", (service.store.seal([]),))
        service.store.execute("UPDATE chat_runs SET status='running' WHERE id='other'")
        result = await manager.chat(HUMAN, 'parent', None, 'Look')
        restored = await manager.restore(HUMAN, result['conversation_id'])
    assert len(fake.requests) == 5  # thinking stayed valid: nothing was refused and sent again
    for body in fake.requests:
        assert 'Active conversations for this agent: 2' in str(body['messages'][0])
        assert 'Active conversations' not in str(body['messages'][1:])
    assert all(u['input_tokens'] == 0 for u in fake.usage)
    assert 'Active conversations' not in str(restored['messages'])


async def test_changed_history_drops_old_thinking_once_and_the_run_goes_on(service):
    with serve(steps(2)) as fake:
        use_claude(service, fake)
        manager = runtime.Runtime(service)
        first = await manager.chat(HUMAN, 'parent', None, 'One')
        count = len(fake.requests)
        service.store.execute("UPDATE agents SET instructions='A new system prompt'")
        result = await manager.chat(HUMAN, 'parent', first['conversation_id'], 'Two')
    assert result['output'].endswith('Finished')
    assert len(fake.requests) == count + 4  # one refused request, then three steps
    refused, repeated = fake.requests[count:count + 2]
    assert 'thinking' in str(refused['messages']) and "'type': 'thinking'" not in str(repeated['messages'])
    # Thinking of the new turn is valid and stays.
    assert "'type': 'thinking'" in str(fake.requests[-1]['messages'][-2])
    saved = await manager.restore(HUMAN, first['conversation_id'])
    assert 'Thought 0' in str(saved['messages'])  # only the request leaves it out, never the archive


async def test_history_from_another_provider_and_back(service, monkeypatch):
    history = [
        ModelRequest(parts=[UserPromptPart('Start')]),
        ModelResponse(parts=[ThinkingPart('Foreign reasoning', provider_name='deepseek'), TextPart('\n'),
                             ToolCallPart('execute_api', {'command': 'x', 'params': {}}, tool_call_id='functions.execute_api:0')]),
        ModelRequest(parts=[ToolReturnPart('execute_api', 'ok', tool_call_id='functions.execute_api:0')]),
        ModelResponse(parts=[TextPart('Done')]),
    ]
    service.store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)', (
        'old', 'parent', 'human', 'Old', 1, service.store.seal(json.loads(ModelMessagesTypeAdapter.dump_json(history)))))
    with serve(steps(1)) as fake:
        use_claude(service, fake)
        manager = runtime.Runtime(service)
        assert (await manager.chat(HUMAN, 'parent', 'old', 'Go on'))['output'].endswith('Finished')
    assistant, answer = fake.requests[0]['messages'][1:3]
    assert [b['type'] for b in assistant['content']] == ['text', 'tool_use']  # foreign thinking as text, blank text gone
    assert assistant['content'][1]['id'] == answer['content'][0]['tool_use_id'] == 'functions_execute_api_0'
    seen = []

    async def other(messages, info):
        seen.append(messages)
        yield 'Back'
    monkeypatch.setattr(runtime, 'build_model', lambda *args: FunctionModel(stream_function=other))
    assert (await manager.chat(HUMAN, 'parent', 'old', 'And again'))['output'].endswith('Back')
    assert 'Thought' in str(seen[0])


async def test_images_reach_claude_as_image_blocks(service):
    pixel = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==')
    with serve(lambda body: [text('A pixel')]) as fake:
        use_claude(service, fake)
        manager = runtime.Runtime(service)
        accepted = await manager.submit(HUMAN, 'parent', None, 'What is this?', images=[('image/png', pixel)])
        await manager.active[accepted['operation_id']]
    blocks = fake.requests[0]['messages'][0]['content']
    image = next(b for b in blocks if b['type'] == 'image')
    assert image['source']['media_type'] == 'image/png' and image['source']['type'] == 'base64'


async def test_an_interrupted_run_resumes_with_claude(service):
    failing = [True]

    def reply(body):
        if len(body['messages']) == 3 and failing:
            failing.clear()
            return 400, 'invalid_request_error', 'broken on purpose'
        return steps(2)(body)
    with serve(reply) as fake:
        use_claude(service, fake)
        manager = runtime.Runtime(service)
        with pytest.raises(ValueError):
            await manager.chat(HUMAN, 'parent', None, 'Work')
        run = service.store.one('SELECT * FROM chat_runs')
        assert run['status'] == 'failed'
        result = await manager.resume(HUMAN, run['id'])
    assert result['output'].endswith('Finished')
    assert [m['role'] for m in fake.requests[-1]['messages'][:3]] == ['user', 'assistant', 'user']


async def test_compaction_leaves_room_for_thinking_and_the_run_continues(service):
    def reply(body):
        if 'Summarize the supplied conversation data' in str(body.get('system')):
            return [thought('Hm'), text('Earlier work: one VM checked.')]
        return [thought('Next'), text('Answer ' + 'x' * 3000)]
    with serve(reply) as fake:
        use_claude(service, fake)
        manager = runtime.Runtime(service)
        conversation = None
        for prompt in ('One', 'Two', 'Three'):
            conversation = (await manager.chat(HUMAN, 'parent', conversation, prompt))['conversation_id']
        await manager.compact_now(HUMAN, conversation)
        assert (await manager.chat(HUMAN, 'parent', conversation, 'Four'))['output'].startswith('Answer')
    summary = next(b for b in fake.requests if 'Summarize the supplied' in str(b.get('system')))
    assert summary['max_tokens'] == 8192 and 'cache_control' not in str(summary)  # used once: writing a cache costs extra
    assert 'Earlier work: one VM checked.' in str(fake.requests[-1]['messages'][0])


async def test_model_list_gives_context_window_output_limit_and_thinking_levels(service):
    with serve(lambda body: [text('ok')]) as fake:
        use_claude(service, fake)
        manager = runtime.Runtime(service)
        assert await manager.models(HUMAN, 'provider') == [m['id'] for m in MODELS]
        limits = await manager.context_limits(HUMAN, 'provider', 'claude-new')
        assert (limits['context_window'], limits['response_reserve']) == (1000000, 128000)
        options = {m['id']: list((await manager.thinking_capabilities(HUMAN, 'provider', m['id']))['options']) for m in MODELS}
        assert options == {'claude-new': ['default', 'low', 'medium', 'high', 'xhigh', 'max'],
                           'claude-switchable': ['default', 'off', 'low'], 'claude-old': ['default']}
        assert fake.paths[0] == '/v1/models?limit=1000'
        assert fake.headers[0]['x-api-key'] == 'test-key' and fake.headers[0]['anthropic-version'] == '2023-06-01'
        assert 'authorization' not in fake.headers[0]
        await manager.chat(HUMAN, 'parent', None, 'Hi')
        assert fake.requests[-1]['max_tokens'] == 128000
        # A model the list does not know still gets the limit the API requires.
        row = {**provider(service), 'id': 'provider'}
        await runtime.Agent(runtime.build_model(row, 'claude-old', service.store)).run('Hi')
        assert fake.requests[-1]['max_tokens'] == 8192


@pytest.mark.parametrize('level,expected', [
    ('default', (None, None)), ('off', ({'type': 'disabled'}, None)),
    ('high', ({'type': 'adaptive'}, {'effort': 'high'})), ('max', ({'type': 'adaptive'}, {'effort': 'max'}))])
async def test_thinking_level_reaches_the_request(service, level, expected):
    with serve(lambda body: [text('ok')]) as fake:
        use_claude(service, fake)
        row = provider(service)
        await runtime.Agent(runtime.build_model(row, 'claude-new', service.store),
                            model_settings=thinking.model_settings(row, 'claude-new', level)).run('Hi')
    body = fake.requests[0]
    assert (body.get('thinking'), body.get('output_config')) == expected


async def test_extra_headers_timeout_and_key_reach_claude_and_the_environment_does_not(service, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'from-the-environment')
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'http://127.0.0.1:1')
    with serve(lambda body: [text('ok')]) as fake:
        use_claude(service, fake)
        service.store.execute('UPDATE providers SET extra_headers=?,timeout_seconds=77', (
            service.store.seal({'User-Agent': 'Custom/1', 'x-session': '{{conversation_id}}'}),))
        model = runtime.build_model(provider(service), 'claude-new', service.store, 'talk')
        assert model.settings['timeout'] == 77 and model.client.api_key == 'test-key'
        await runtime.Agent(model).run('Hi')
    assert fake.headers[0]['user-agent'] == 'Custom/1' and fake.headers[0]['x-session'] == 'talk'
    assert fake.headers[0]['x-api-key'] == 'test-key'


async def test_an_overload_inside_the_stream_is_retried_and_a_refused_request_is_not(service, monkeypatch):
    monkeypatch.setattr(runtime, 'RETRY_BASE', 0.01)
    answers = [[{'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'Overloaded'}}], [text('Recovered')]]
    with serve(lambda body: answers.pop(0)) as fake:
        use_claude(service, fake)
        manager = runtime.Runtime(service)
        assert (await manager.chat(HUMAN, 'parent', None, 'Hi'))['output'].endswith('Recovered')
        assert len(fake.requests) == 2
        fake.reply = lambda body: (400, 'invalid_request_error', 'Your credit balance is too low')
        with pytest.raises(ValueError, match='HTTP 400'):
            await manager.chat(HUMAN, 'parent', None, 'Hi')
        assert len(fake.requests) == 3


def test_migration_keeps_providers_and_everything_that_refers_to_them(tmp_path):
    key, path = tmp_path / 'master', tmp_path / 'old.db'
    key.write_bytes(Fernet.generate_key())
    conn = sqlite3.connect(path)
    for file in sorted((Path(runtime.__file__).parent / 'migrations').glob('*.sql')):
        if int(file.stem) <= 34:
            conn.executescript(file.read_text())
    conn.execute('PRAGMA user_version=34')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.executemany('INSERT INTO providers VALUES(?,?,?,?,?,?,?,?)', [
        ('b', 'Second', 'chat', 'http://x/v1', b'key-b', 'm', b'headers', 90),
        ('a', 'First', 'responses', 'https://y/v1', b'key-a', '', None, None)])
    conn.executemany('INSERT INTO agents(id,name,domain_id,account_id,user_id,credentials,provider_id,compaction_provider_id) '
                     'VALUES(?,?,?,?,?,?,?,?)', [('one', 'One', 'd1', 'a', 'u', b'c', 'b', 'a'), ('two', 'Two', 'd2', 'a', 'u', b'c', None, None)])
    conn.execute("INSERT INTO provisioning(id,name,model,instructions,updated,provider_id) VALUES('p','P','m','',0,'a')")
    conn.execute("INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES('c','one','h','T',1,x'00')")
    conn.commit()

    def dump(connection):
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        # A later migration changes provisioning itself; tests/test_domain_agents.py covers that.
        schema = connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name<>'providers' "
                                    "AND tbl_name<>'provisioning' ORDER BY name").fetchall()
        return {name: connection.execute(f'SELECT {"id,name,provider_id" if name == "provisioning" else "*"} FROM {name}').fetchall()
                for name in tables}, schema
    before = dump(conn)
    conn.close()
    store = Store(str(path), str(key))
    conn = sqlite3.connect(path)
    assert dump(conn) == before  # rows and their order, indexes, triggers and the references in other tables
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 36
    assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
    conn.close()
    store.execute("UPDATE providers SET protocol='anthropic' WHERE id='a'")
    with pytest.raises(sqlite3.IntegrityError):
        store.execute("UPDATE providers SET protocol='other' WHERE id='a'")
    with pytest.raises(sqlite3.IntegrityError):
        store.execute("DELETE FROM providers WHERE id='b'")  # still referenced


async def test_every_model_connection_closes_after_its_last_use(service, monkeypatch):
    """Runs (also retried, stopped and failed ones), titles, compactions and the connection test leave nothing open."""
    clients = []
    build = runtime.build_model

    def recorded(*args):
        model = build(*args)
        clients.append(model.client)
        return model
    monkeypatch.setattr(runtime, 'build_model', recorded)
    monkeypatch.setattr(runtime, 'RETRY_BASE', 0.01)
    monkeypatch.setattr(runtime, 'RETRY_WINDOW', 60)
    service.summary_settings = lambda: {'provider_id': 'provider', 'model': 'claude-old', 'prompt': ''}
    overloaded, asked = [[{'type': 'error', 'error': {'type': 'overloaded_error', 'message': 'Overloaded'}}]], asyncio.Event()

    def reply(body):
        if body['messages'][-1]['content'][-1].get('text') == 'Wait':
            loop.call_soon_threadsafe(asked.set)
            time.sleep(0.3)
        if overloaded and body['model'] == 'claude-new':
            return overloaded.pop()
        return [text('Answer ' + 'x' * 3000)]

    async def closed(count):
        while manager.background_tasks:
            await asyncio.gather(*manager.background_tasks)
        assert len(clients) == count and all(client.is_closed() for client in clients)

    loop = asyncio.get_running_loop()
    with serve(reply) as fake:
        use_claude(service, fake)
        manager = runtime.Runtime(service)
        conversation = (await manager.chat(HUMAN, 'parent', None, 'One'))['conversation_id']
        await closed(3)  # two attempts and the title
        await manager.chat(HUMAN, 'parent', conversation, 'Two')
        await closed(4)
        await manager.compact_now(HUMAN, conversation)
        await closed(5)
        use_claude(service, fake, auto_compact_percent=50, compaction_provider_id='provider', compaction_model='claude-old')
        await manager.chat(HUMAN, 'parent', conversation, 'Three')
        await closed(7)  # a summary model of its own
        started = await manager.submit(HUMAN, 'parent', conversation, 'Wait')
        await asyncio.wait_for(asked.wait(), 10)
        await manager.stop(HUMAN, started['operation_id'])
        await closed(9)
        monkeypatch.setattr(service, 'context', None)  # fails before the model exists
        with pytest.raises(ValueError):
            await manager.chat(HUMAN, 'parent', conversation, 'Four')
        await closed(9)
        await runtime.test_provider(provider(service), 'claude-new', service.store)
        await closed(10)

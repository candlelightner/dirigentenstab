"""Run slots: how many runs use their model at once, and that long waits do not hold one."""
import asyncio
import json
from types import MethodType, SimpleNamespace

import pytest
from pydantic_ai.messages import ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from test_runtime import service  # noqa: F401 -- shared fixture

from dirigentenstab import runtime
from dirigentenstab.limits import Slots, check_host_memory
from dirigentenstab.service import Service

HUMAN = {'userid': 'human'}


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110 -- polls plain state
            await asyncio.sleep(0.005)


@pytest.fixture
def env(service, monkeypatch):  # noqa: F811
    """Each run starts a guest command that ends when its event is set, then answers."""
    monkeypatch.setattr(runtime, 'LONG_WAIT', 0.02)
    monkeypatch.setattr(runtime, 'RETRY_WINDOW', 0)
    e = SimpleNamespace(service=service, commands={}, in_model=0, peak=0, answered=[], answer=None)

    async def model(messages, info):
        e.in_model += 1
        e.peak = max(e.peak, e.in_model)
        try:
            await asyncio.sleep(0.01)
            name = [p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)][0]
            if any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
                if e.answer:
                    await e.answer.wait()
                e.answered.append(name)
                yield f'{name} done'
            else:
                yield {0: DeltaToolCall(name='run_vm_command', tool_call_id=name,
                                        json_args=json.dumps({'vm_id': 'vm', 'command': name}))}
        finally:
            e.in_model -= 1

    async def run_vm_command(agent_id, vm_id, command, *args):
        await e.commands.setdefault(command, asyncio.Event()).wait()
        return {'executed': True, 'exit_code': 0, 'stdout': command}
    monkeypatch.setattr(runtime, 'build_model', lambda *args: FunctionModel(stream_function=model))
    e.manager = runtime.Runtime(service)
    e.manager.guest.run_vm_command = run_vm_command

    async def submit(name):
        return await e.manager.submit(HUMAN, 'parent', None, name)
    e.submit = submit

    def checkpoint(run):
        row = service.store.one('SELECT * FROM chat_runs WHERE id=?', (run['operation_id'],))
        return row['status'], service.store.open(row['checkpoint'])
    e.checkpoint = checkpoint
    return e


async def test_slots_are_given_in_order_and_follow_a_changed_limit():
    slots, order = Slots(1), []

    async def user(name):
        await slots.acquire()
        order.append(name)
    await slots.acquire()
    users = [asyncio.create_task(user(name)) for name in 'abcd']
    await asyncio.sleep(0)
    users[1].cancel()
    slots.release()
    await asyncio.sleep(0.01)
    assert order == ['a'] and slots.used == 1
    slots.resize(3)
    await asyncio.sleep(0.01)
    assert order == ['a', 'c', 'd'] and slots.used == 3
    slots.resize(1)  # nobody loses a slot, but none is given out until enough have come back
    late = asyncio.create_task(user('late'))
    for used in (2, 1):
        slots.release()
        await asyncio.sleep(0.01)
        assert slots.used == used and not late.done()
    slots.release()
    await late
    assert slots.used == 1


async def test_slot_given_to_a_run_stopped_in_the_same_moment_is_passed_on():
    slots = Slots(1)
    await slots.acquire()
    stopped, waiting = (asyncio.create_task(slots.acquire()) for _ in range(2))
    await asyncio.sleep(0)
    slots.release()
    stopped.cancel()
    await asyncio.gather(stopped, waiting, return_exceptions=True)
    assert stopped.cancelled() and not waiting.cancelled() and slots.used == 1


async def test_long_commands_free_slots_and_model_use_never_exceeds_the_limit(env):
    env.manager.resize_slots(2)
    runs = [await env.submit(f'run{n}') for n in range(7)]
    await until(lambda: len(env.commands) == 7)  # all commands run although only two runs may use a model
    await until(lambda: env.manager.slots.used == 0)
    assert not env.manager.queued
    for command in env.commands.values():
        command.set()
    results = await asyncio.gather(*(env.manager.active[run['operation_id']] for run in runs))
    assert [result['output'] for result in results] == [f'run{n} done' for n in range(7)]
    assert env.peak == 2 and env.manager.slots.used == 0 and not env.manager.queued


async def test_short_tools_keep_the_slot(env, monkeypatch):
    monkeypatch.setattr(runtime, 'LONG_WAIT', 60)
    env.manager.resize_slots(1)
    first = await env.submit('first')
    await until(lambda: 'first' in env.commands)
    second = await env.submit('second')
    await until(lambda: second['operation_id'] in env.manager.queued)
    env.commands['first'].set()
    await env.manager.active[first['operation_id']]
    await until(lambda: 'second' in env.commands)
    assert env.answered == ['first']
    env.commands['second'].set()
    await env.manager.active[second['operation_id']]


@pytest.mark.parametrize('interrupt', ['stop', 'send now', 'configuration'])
async def test_run_waiting_to_get_its_slot_back_can_be_interrupted_and_keeps_its_result(env, interrupt):
    env.manager.resize_slots(1)
    run = await env.submit('first')
    await until(lambda: 'first' in env.commands and env.manager.slots.used == 0)
    env.answer = asyncio.Event()
    other = await env.submit('other')
    await until(lambda: 'other' in env.commands)
    env.commands['other'].set()
    await until(lambda: env.in_model)  # the other run now holds the only slot
    env.commands['first'].set()
    await until(lambda: run['operation_id'] in env.manager.queued)
    status, saved = env.checkpoint(run)
    action, = saved['mutations'].values()
    assert status == 'running' and action['status'] == 'complete' and action['result']['stdout'] == 'first'
    async with asyncio.timeout(3):
        if interrupt == 'stop':
            assert (await env.manager.stop(HUMAN, run['operation_id']))['status'] == 'interrupted'
        elif interrupt == 'send now':
            await env.manager.enqueue(HUMAN, 'parent', run['conversation_id'], 'Never mind')
            queued, = env.manager.queue(run['conversation_id'])
            assert (await env.manager.send_now(HUMAN, 'parent', run['conversation_id'], queued['id']))['status'] == 'running'
        else:
            await env.manager.pause_agents(['parent'])
    status, saved = env.checkpoint(run)
    assert status == 'interrupted' and saved['reason'] == {
        'stop': 'stopped', 'send now': 'new_message', 'configuration': 'configuration'}[interrupt]
    assert [item['status'] for item in saved['mutations'].values()] == ['complete']
    messages = env.service.store.open(env.service.store.one(
        'SELECT messages FROM conversations WHERE id=?', (run['conversation_id'],))['messages'])
    assert 'tool-return' in [part['part_kind'] for message in messages for part in message['parts']]
    env.answer.set()
    if interrupt == 'configuration':
        await env.manager.resume_agents(['parent'])
    await asyncio.gather(*env.manager.active.values())
    assert env.manager.slots.used == 0 and not env.manager.queued
    if interrupt != 'configuration':
        assert await env.manager.active.get(other['operation_id'], asyncio.sleep(0)) is None
    assert ('first' in env.answered) == (interrupt != 'stop')  # the first prompt stays part of the conversation


async def test_a_tool_that_uses_a_model_itself_keeps_the_slot(env, monkeypatch):
    env.service.store.execute("INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES('old','parent','human','t',1,?)",
                              (env.service.store.seal([{'kind': 'request', 'parts': [
                                  {'part_kind': 'user-prompt', 'content': 'Earlier', 'timestamp': '2026-01-01T00:00:00Z'}]}]),))
    used = []

    async def summarize(*args, **kwargs):
        await asyncio.sleep(0.06)
        used.append(env.manager.slots.used)
        return 'Summary'

    async def model(messages, info):
        if any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
            yield 'Done'
        else:
            yield {0: DeltaToolCall(name='get_conversation_context', json_args='{"conversation_id":"old"}', tool_call_id='c')}
    monkeypatch.setattr(runtime, 'summarize_conversation', summarize)
    monkeypatch.setattr(runtime, 'build_model', lambda *args: FunctionModel(stream_function=model))

    async def spec(*args, **kwargs):
        return {}, 'm', True
    monkeypatch.setattr(env.manager, '_summary_model_spec', spec)
    assert (await env.manager.chat(HUMAN, 'parent', None, 'Look'))['output'] == 'Done'
    assert used == [1]


async def test_a_deployment_refused_for_memory_after_a_slow_check_is_rejected_and_the_run_goes_on(env, monkeypatch):
    """The check waits for CloudStack without a slot; its refusal is no uncertain outcome and leaks no slot."""
    checking, answer = asyncio.Event(), asyncio.Event()
    host = SimpleNamespace(memory_admitted=[], platform_status=lambda: {
        'stale': False, 'updated': 0, 'resources': {'memory': {'available_mb': 4096, 'min_available_mb': 3072},
                                                    'local_host_ids': ['host'], 'only_local_host': True}})

    async def read(command, params):
        checking.set()
        await answer.wait()
        return {'serviceoffering': [{'id': 'offering', 'memory': 2048}]}

    async def execute(agent_id, command, params):
        await check_host_memory(host, read, command, params)
        raise AssertionError('dispatched')
    returned = []

    async def model(messages, info):
        returned.extend(p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart))
        if returned:
            yield 'chose another way'
        else:
            yield {0: DeltaToolCall(name='execute_api', tool_call_id='deploy', json_args=json.dumps(
                {'command': 'deployVirtualMachine', 'params': {'serviceofferingid': 'offering'}}))}
    monkeypatch.setattr(runtime, 'build_model', lambda *args: FunctionModel(stream_function=model))
    env.service.execute = execute
    env.manager.resize_slots(1)
    run = await env.submit('deploy')
    task = env.manager.active[run['operation_id']]
    await checking.wait()
    await until(lambda: env.manager.slots.used == 0)
    answer.set()
    assert (await task)['output'] == 'chose another way'
    assert 'Host memory is low' in returned[0]['error']
    status, state = env.checkpoint(run)
    assert status == 'completed' and [item['status'] for item in state['mutations'].values()] == ['rejected']
    assert env.manager.slots.used == 0 and not env.manager.queued and not host.memory_admitted


async def test_platform_setting_is_validated_saved_and_effective_at_once(env):
    env.service.save_run_slots = MethodType(Service.save_run_slots, env.service)
    env.service.run_slots = MethodType(Service.run_slots, env.service)
    owner = {'userid': 'human', 'type': 1}
    assert env.service.run_slots() == 4 == env.manager.slots.limit and env.manager.guest.slots.limit == 16
    for value in (0, 33, 2.0, '5', True, None):
        with pytest.raises(ValueError, match='from 1 to 32'):
            env.service.save_run_slots(owner, value)
    for identity in ({'userid': 'human', 'type': 2}, owner | {'_agent_id': 'parent'}):
        with pytest.raises(PermissionError):
            env.service.save_run_slots(identity, 5)
    env.service.save_run_slots(owner, 1)
    env.answer = asyncio.Event()
    for name in ('a', 'b'):
        env.commands[name] = asyncio.Event()
        env.commands[name].set()
    for name in 'ab':
        await env.submit(name)
    await until(lambda: env.in_model and env.manager.queued)
    env.service.save_run_slots(owner, 2)
    await until(lambda: env.in_model == 2)
    env.answer.set()
    await asyncio.gather(*env.manager.active.values())
    assert runtime.Runtime(env.service).slots.limit == 2

"""Which part of a long conversation the chat shows."""
from dirigentenstab.web_chat import CONTEXT, PAGE, one_card_per_call, page_start, search_hit


def call(identifier, run='run', content=None):
    return 'activity', {'type': 'tool_call', 'operation_id': run, 'call_id': identifier, 'content': content or {'n': identifier}}


def result(identifier, run='run'):
    return 'activity', {'type': 'tool_result', 'operation_id': run, 'call_id': identifier, 'content': 'out ' + identifier}


def test_a_result_joins_its_call_and_the_card_stays_where_the_call_was():
    blocks = one_card_per_call([call('a') + ('time-a',), call('b') + ('time-b',), result('a') + ('later',),
                                ('notice', 'Escalation declined', None), result('b') + ('later',)])
    assert [(kind, rest) for kind, _, *rest in blocks] == [
        ('activity', ['time-a']), ('activity', ['time-b']), ('notice', [None])]
    assert blocks[0][1]['type'] == 'tool_result'
    assert blocks[0][1]['content'] == {'request': {'n': 'a'}, 'result': 'out a'}
    assert blocks[1][1]['content'] == {'request': {'n': 'b'}, 'result': 'out b'}


def test_same_call_id_of_another_run_is_another_card_and_a_lone_result_keeps_its_content():
    blocks = one_card_per_call([call('a'), result('a'), call('a', run='next'), result('lost')])
    assert len(blocks) == 3
    assert blocks[1][1]['type'] == 'tool_call'
    assert blocks[2][1]['content'] == 'out lost'


def test_a_conversation_opens_with_its_newest_blocks():
    keys = list(range(500))
    assert page_start(keys, []) == 500 - PAGE
    assert page_start(keys[:3], []) == 0


def test_what_is_loaded_stays_loaded_while_the_conversation_grows():
    keys = list(range(500))
    shown = keys[440:]
    assert page_start(keys + [500, 501], shown) == 440
    # Its first block is gone (a rewritten history): as many blocks as before, never fewer than a page.
    assert page_start(keys, ['gone'] + keys[300:]) == 500 - 201
    assert page_start(keys, ['gone']) == 500 - PAGE


def test_a_search_hit_before_the_loaded_part_is_loaded_with_some_context():
    keys = list(range(500))
    assert page_start(keys, [], target=100) == 100 - CONTEXT
    assert page_start(keys, [], target=2) == 0
    assert page_start(keys, [], target=499) == 500 - PAGE  # already in the newest page
    assert page_start(keys, keys[440:], target=10) == 10 - CONTEXT


def test_search_hit_is_the_oldest_message_that_holds_the_query():
    parts = [('human', 'Restart the Proxy'), call('proxy')[:2], ('agent', 'The proxy restarted'), ('notice', 'proxy')]
    assert search_hit(parts, '  proxy ') == 0
    assert search_hit(parts, 'restarted') == 2
    assert search_hit(parts, 'elsewhere') is None

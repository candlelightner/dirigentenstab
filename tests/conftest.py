import faulthandler
import os

stderr = None


def pytest_configure():
    global stderr
    stderr = os.dup(2)  # tests run with their output captured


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

#!/usr/bin/env python3
"""Retake the images of README.md: the real application on the browser-test fixture, with a made-up story.

    python scripts/readme_images.py            # all images into docs/screenshots
    python scripts/readme_images.py gpus       # only the named ones

Needs the test dependencies and Playwright's Chromium, see docs/TESTING.md. Nothing here is real, and nothing outside a
temporary directory is read: the server is scripts/browser_fixture.py, CloudStack and the model are fakes.
"""

import argparse
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(PROJECT), str(PROJECT / 'scripts')]

import browser_fixture as fixture  # noqa: E402

MAIN, ADMIN = fixture.APP_ROOT_AGENT, fixture.GLOBAL_ADMIN_AGENT
GB = 1024


def uid(number):
    return f'5d1c7a42-90be-4f36-8a17-{number:012x}'


# --- The story: a small company runs its online shop, its data work and its office services with agents. ---

def domain(number, name, parent, level, vms, cpus, memory, storage):
    """Each resource is (used, limit); memory in GB."""
    return {'id': uid(number), 'name': name, 'path': 'ROOT/Agents/' + name.replace(' ', '-'), 'parentdomainid': parent, 'level': level,
            'vmtotal': vms[0], 'vmlimit': vms[1], 'cputotal': cpus[0], 'cpulimit': cpus[1],
            'memorytotal': memory[0] * GB, 'memorylimit': memory[1] * GB,
            'primarystoragetotal': storage[0], 'primarystoragelimit': storage[1]}


DOMAINS = [
    {'id': fixture.ROOT_DOMAIN, 'name': 'ROOT', 'path': 'ROOT', 'level': 0},
    domain(0xd0, 'Agents', fixture.ROOT_DOMAIN, 1, (11, 24), (38, 64), (116, 192), (1240, 3000)),
    domain(0xd1, 'Online Shop', uid(0xd0), 2, (4, 4), (10, 16), (24, 32), (220, 400)),
    domain(0xd2, 'Shop Testing', uid(0xd1), 3, (2, 2), (4, 8), (8, 12), (80, 120)),
    domain(0xd3, 'Data Science', uid(0xd0), 2, (4, 6), (20, 32), (72, 96), (760, 1500)),
    domain(0xd4, 'Image Recognition', uid(0xd3), 3, (2, 3), (12, 16), (48, 64), (520, 1000)),
    domain(0xd5, 'Office Services', uid(0xd0), 2, (2, 4), (4, 8), (12, 24), (220, 500)),
]
AGENTS = [(MAIN, uid(0xd0), 'Main Agent'), (ADMIN, fixture.ROOT_DOMAIN, 'Global Admin'),
          ('online-shop', uid(0xd1), 'Online Shop'), ('shop-testing', uid(0xd2), 'Shop Testing'),
          ('data-science', uid(0xd3), 'Data Science'), ('image-recognition', uid(0xd4), 'Image Recognition'),
          ('office-services', uid(0xd5), 'Office Services')]
MACHINES = [  # number, name, owner, state, is a workspace
    (0xa0, 'agent-shells', MAIN, 'Running', False),
    (0xa1, 'shop-web-1', 'online-shop', 'Running', False),
    (0xa2, 'shop-db-1', 'online-shop', 'Running', False),
    (0xa3, 'shop-test-1', 'shop-testing', 'Running', False),
    (0xa4, 'ws-codex', 'shop-testing', 'Running', True),
    (0xa5, 'reports-1', 'data-science', 'Running', False),
    (0xa6, 'ws-claude', 'data-science', 'Running', True),
    (0xa7, 'training-1', 'image-recognition', 'Running', False),
    (0xa8, 'labeling-1', 'image-recognition', 'Stopped', False),
    (0xa9, 'files-1', 'office-services', 'Running', False),
    (0xaa, 'wiki-1', 'office-services', 'Running', False),
]
VMS = [{'id': uid(number), 'name': name, 'state': state,
        **({'tags': [{'key': 'dirigentenstab-workspace', 'value': 'coding'}]} if workspace else {})}
       for number, name, _, state, workspace in MACHINES]
CPU = [12, 9, 8, 7, 7, 8, 11, 18, 26, 31, 34, 38, 41, 37, 35, 36, 42, 55, 63, 58, 44, 30, 22, 17]
VM_USAGE = [{'timestamp': f'2026-01-01T{hour:02d}:00:00+0000', 'cpuused': f'{cpu}%', 'memorykbs': 8 * 2**20,
             'memoryintfreekbs': (5 - cpu / 40) * 2**20, 'networkkbsread': 9 * cpu, 'networkkbswrite': 31 * cpu}
            for hour, cpu in enumerate(CPU)]
GPUS = {
    'gpus': [{'address': f'0000:{address}:00.0', 'name': 'NVIDIA Corporation TU104GL [Tesla T4]', 'managed': True, 'memory': 16384,
              'slices': [{'uuid': f'{address}-{n}', 'profile': profile, 'memory': memory} for n in range(16384 // memory)]}
             for address, profile, memory in (('3b', 'GRID T4-8Q', 8192), ('af', 'GRID T4-8Q', 8192))],
    'devices': [{'busaddress': name, 'gpudevicetype': 'MDEV', 'managedstate': 'Managed', 'state': 'Allocated' if vm else 'Free',
                 **({'virtualmachineid': uid(vm)} if vm else {})}
                for name, vm in (('3b-0', 0xa7), ('3b-1', 0xa5), ('af-0', 0xa6), ('af-1', 0))],
    'profiles': [], 'operations': [],
    'pools': [{'uuid': 'af-1', 'domain_id': uid(0xd3), 'profile': 'nvidia-232'}]}
PLATFORM = {'version': 1, 'healthy': True, 'issues': [], 'actions': [], 'hosts': [], 'system_vms': [],
            'capacity': {'cpu_allocated_pct': 59, 'memory_allocated_pct': 60, 'local_storage_used_pct': 41,
                         'cpu_threshold_pct': 85, 'memory_threshold_pct': 85}}

LIMIT_REQUEST = {'command': 'updateResourceLimit',
                 'description': 'Allow the Online Shop agent 5 virtual machines instead of 4, for a second web server.',
                 'reason': 'My CloudStack domain is limited to 4 virtual machines and all 4 are in use. '
                           'Only an administrator above my domain can raise this limit.',
                 'params': {'domainid': uid(0xd1), 'resourcetype': 0, 'max': 5}}


def ran(vm, command, output, seconds):
    return ('run_vm_command', {'vm_id': uid(vm), 'command': command}, {'exit_code': 0, 'stdout': output}, seconds)


# (agent, title, minutes since the last answer, has the owner seen it, [question, tool calls, answer] per turn)
CONVERSATIONS = [
    ('online-shop', 'Slow order search', 6, True, [
        ('The shop gets slow every evening. Please find the cause and fix it.', [
            ran(0xa2, "psql shop -c 'EXPLAIN ANALYZE SELECT * FROM orders WHERE email = ...'", 'Seq Scan on orders', 4.07),
            ran(0xa2, "psql shop -c 'CREATE INDEX CONCURRENTLY ON orders (email)'", 'CREATE INDEX', 38.15),
        ], '**Fixed.** Every order search read all 2.1 million orders. I added the missing index to the database.\n\n'
           '- An order search now takes 0.04 seconds, before it took 3.8 seconds\n- The CPU load of the database fell from 94 % to 21 %'),
        ('Great! Please add a second web server for the sale next week.', [
            ('request_escalation', LIMIT_REQUEST, {'status': 'pending'}, 0.02),
        ], 'My limit in CloudStack is 4 virtual machines, and all 4 are in use. **Please approve a fifth one**, then I set it up.'),
    ]),
    ('office-services', 'Backup check', 25, True, [
        ('Did the backup work last night?', [
            ran(0xa9, 'restic check', 'no errors were found', 47.9),
        ], '**Yes.** The backup of `files-1` finished at 02:14 without errors: 182 GB in total, 1.3 GB new.'),
        ('Please restore budget.xlsx from Monday.', [
            ran(0xa9, './restore.sh monday budget.xlsx', 'restored 1 file', 6.4),
        ], 'Done: `budget (Monday).xlsx`\n\nI did not change the current file.'),
    ]),
    ('image-recognition', 'Training on the new photos', 3, True, [
        ('Train the model again with the new product photos. Use only one GPU slice.', [
            ran(0xa7, 'nvidia-smi --query-gpu=name,memory.total --format=csv', 'GRID T4-8Q, 8192 MiB', 0.84),
            ran(0xa7, 'python train.py --data photos-new --epochs 20 --resume last.pt', 'accuracy 0.964', 586.3),
        ], '**The new model is better.** It recognizes 96.4 % of the test photos correctly, before it was 93.1 %.\n\n'
           '- 12,400 new photos, 20 rounds, just under 10 minutes\n- Used: one slice with 8 GB on `training-1`\n'
           '- The other GPU work kept running\n\nThe old model is still there as `model-previous.pt`.'),
    ]),
    ('data-science', 'Weekly sales report', 95, False, [
        ('Create the sales report every Monday.', [], 'The first report is ready.')]),
]

BOLD, DIM, GREEN, RED, CYAN, YELLOW, RESET = (f'\x1b[{code}m' for code in (1, 90, 32, 31, 36, 33, 0))
SESSION = f"""\
{GREEN}{BOLD}dev@shop-testing{RESET}:{CYAN}{BOLD}~/shop{RESET}$ git switch -c fix/order-search
Switched to a new branch 'fix/order-search'
{GREEN}{BOLD}dev@shop-testing{RESET}:{CYAN}{BOLD}~/shop{RESET}$ claude

{BOLD}> The order search finds nothing when somebody types the e-mail with capital letters. Write a test, then fix it.{RESET}

{GREEN}●{RESET} I start with a test that shows the problem.

{GREEN}●{RESET} {BOLD}Update{RESET}(tests/test_orders.py)
  {DIM}41{RESET}  {GREEN}+ def test_search_ignores_capital_letters(shop):{RESET}
  {DIM}42{RESET}  {GREEN}+     order = shop.add_order(email="kim@example.com"){RESET}
  {DIM}43{RESET}  {GREEN}+     assert shop.search_orders("Kim@example.com") == [order]{RESET}

{GREEN}●{RESET} {BOLD}Bash{RESET}(pytest -q tests/test_orders.py)
  {RED}FAILED{RESET} tests/test_orders.py::test_search_ignores_capital_letters - assert [] == [<Order 1>]
  {RED}1 failed{RESET}, 17 passed in 1.92s

{GREEN}●{RESET} The test fails as expected. Orders store the address in small letters, but the search uses it as typed.

{GREEN}●{RESET} {BOLD}Update{RESET}(shop/orders.py)
  {DIM}88{RESET}    def search_orders(self, email):
  {DIM}89{RESET}  {RED}-     return self.db.orders.where(email=email){RESET}
  {DIM}89{RESET}  {GREEN}+     return self.db.orders.where(email=email.strip().lower()){RESET}

{GREEN}●{RESET} {BOLD}Bash{RESET}(pytest -q)
  {GREEN}214 passed{RESET} in 11.37s

{GREEN}●{RESET} Fixed, and all 214 tests pass. Old orders need no change.

{BOLD}> Good. Commit it.{RESET}

{GREEN}●{RESET} {BOLD}Bash{RESET}(git commit -am "Ignore capital letters in the order search")
  [fix/order-search 3f2a91c] Ignore capital letters in the order search
   2 files changed, 5 insertions(+), 1 deletion(-)

{BOLD}>{RESET} """

FILES = {'config': None, 'public': None, 'releases': None, 'uploads': None, 'deploy.sh': 1_840, 'nginx.conf': 3_310,
         'package.json': 2_175, 'README.txt': 4_096, 'server.js': 18_730, 'sitemap.xml': 96_400}


# --- The server: the fixture with this story in place of its own data. ---

async def story_shell(process):
    """What the terminal shows; it starts by clearing the greeting of the fixture."""
    import asyncssh
    process.stdout.write(b'\x1b[2J\x1b[3J\x1b[H' + SESSION.replace('\n', '\r\n').encode())
    while True:
        try:
            if not await process.stdin.read(1024):
                return
        except asyncssh.TerminalSizeChanged:
            continue


def serve(state, port):
    fixture.DOMAINS, fixture.AGENTS, fixture.VMS, fixture.VM_USAGE = DOMAINS, AGENTS, VMS, VM_USAGE
    fixture.VM_OWNERS = [(uid(number), owner) for number, _, owner, _, _ in MACHINES]
    fixture.fixture_shell = story_shell
    sys.argv = ['browser_fixture.py', '--state-dir', str(state), '--port', str(port)]
    fixture.main()


def seed(state):
    """Conversations, the waiting approval, files and status, written beside the running server as the browser tests do."""
    from dirigentenstab.store import Store
    store, now = Store(str(state / 'browser.db'), str(state / 'master')), time.time()
    store.execute("INSERT INTO platform_settings VALUES('agent_shell_host',?)", (uid(0xa0),))
    for number, (agent, title, minutes, seen, turns) in enumerate(CONVERSATIONS):
        conversation, messages, runs = uid(0xc0 + number), [], []
        for index, (question, calls, answer) in enumerate(turns):
            at = now - 60 * minutes - 900 * (len(turns) - 1 - index)
            asked, stamp = (datetime.fromtimestamp(t, UTC).isoformat() for t in (at - 9 - sum(call[3] for call in calls), at))
            run, events = f'{agent}-run-{index}', []
            messages.append({'kind': 'request', 'parts': [{'part_kind': 'user-prompt', 'content': question, 'timestamp': asked}]})
            for step, (name, arguments, result, seconds) in enumerate(calls):
                call = {'name': name, 'call_id': f'{run}-{step}', 'operation_id': run, 'target': arguments['command'][:80]}
                events += [{'type': 'tool_call', 'content': arguments, **call},
                           {'type': 'tool_result', 'content': result, 'duration': seconds, 'summary': 'Finished', 'failed': False, **call}]
                messages += [{'kind': 'response', 'timestamp': stamp, 'parts': [
                                 {'part_kind': 'tool-call', 'tool_name': name, 'tool_call_id': call['call_id'], 'args': arguments}]},
                             {'kind': 'request', 'parts': [{'part_kind': 'tool-return', 'tool_name': name, 'tool_call_id': call['call_id'],
                                                            'content': result, 'timestamp': stamp}]}]
            messages.append({'kind': 'response', 'timestamp': stamp, 'parts': [{'part_kind': 'text', 'content': answer}]})
            runs.append((run, conversation, 'completed', agent, at, at, store.seal(events)))
        store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                      (conversation, agent, fixture.HUMAN_ID, title, runs[0][4], store.seal(messages)))
        for row in runs:
            store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)', row)
        if seen:
            store.execute('INSERT INTO conversation_seen VALUES(?,?,?)', (fixture.HUMAN_ID, conversation, now))
        if agent == 'online-shop':
            store.execute('INSERT INTO escalation_requests(id,agent_id,conversation_id,run_id,call_id,human_id,command,description,reason,'
                          "params,status,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?,?)",
                          (uid(0xe1), agent, conversation, run, run + '-1', fixture.HUMAN_ID, LIMIT_REQUEST['command'],
                           LIMIT_REQUEST['description'], LIMIT_REQUEST['reason'], store.seal(LIMIT_REQUEST['params']), at, at))
    folder = state / 'vm-files/srv/shop'
    folder.mkdir(parents=True)
    for name, size in FILES.items():
        path = folder / name
        path.mkdir() if size is None else path.write_bytes(bytes(size))
        os.utime(path, (1794000000, 1794000000 + 86400 * (len(name) % 5) + 97 * len(name)))
    (state / 'gpu-status.json').write_text(json.dumps(GPUS))
    (state / 'platform-status.json').write_text(json.dumps(PLATFORM | {'updated': now}))


# --- The camera. ---

def start(state):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    environment = {k: v for k, v in os.environ.items() if not k.startswith(('PYTEST_', 'NICEGUI_'))}
    log = (state / 'server.log').open('w')
    process = subprocess.Popen([sys.executable, __file__, '--serve', str(state), str(port)], stdout=log, stderr=subprocess.STDOUT,
                               env=environment | {'DIRIGENTENSTAB_BROWSER_FIXTURE': '1', 'TZ': 'UTC'})
    url = f'https://localhost:{port}'
    for _ in range(600):
        try:
            with urllib.request.urlopen(url + '/healthz', context=ssl._create_unverified_context(), timeout=1):
                return process, url
        except OSError:
            if process.poll() is not None:
                break
            time.sleep(0.1)
    process.kill()
    sys.exit('The fixture did not start:\n' + (state / 'server.log').read_text())


SIDEBAR = 'dirigentenstab.sidebar.' + fixture.HUMAN_ID
RESOURCES = 'dirigentenstab.resources.' + fixture.HUMAN_ID
# name: (address, sidebar views, resources panel open, text that is there once the page is complete)
IMAGES = {
    'workspace': ('/?agent=online-shop', ['Agents'], False, 'then I set it up'),
    'vms': ('/?agent=online-shop', ['VMs', 'Workspaces'], False, 'then I set it up'),
    'terminal': ('/?view=terminal&agent=shop-testing', ['Agents'], False, '2 files changed'),
    'approval': ('/?agent=online-shop&approval=Online+Shop', ['Agents'], False, 'Permission needed:'),
    'gpus': ('/?agent=image-recognition', ['Agents'], True, 'free for Data Science'),
    'mobile': ('/?agent=office-services', ['Agents'], False, 'I did not change the current file.'),
}


def take(browser, url, name, output):
    address, views, resources, ready = IMAGES[name]
    phone = name == 'mobile'
    context = browser.new_context(
        viewport={'width': 390, 'height': 844} if phone else {'width': 1440, 'height': 900}, device_scale_factor=2, is_mobile=phone,
        has_touch=phone, color_scheme='light', reduced_motion='reduce', locale='en-US', timezone_id='UTC', ignore_https_errors=True)
    # What the owner would have chosen once and the browser remembers: sidebar views, open branches, open panel.
    sidebar = {'view': views, 'aliases': False, 'all_domains': False, 'sort': 'Name', 'expanded': ['agent:' + row[0] for row in AGENTS]}
    context.add_init_script(f'localStorage.setItem({json.dumps(SIDEBAR)}, {json.dumps(json.dumps(sidebar))});'
                            f'localStorage.setItem({json.dumps(RESOURCES)}, {json.dumps("open" if resources else "closed")});')
    page = context.new_page()
    page.goto(url + '/login')
    page.get_by_label('Username', exact=True).fill('alice')
    page.get_by_label('Password', exact=True).fill('browser-fixture-password')
    page.get_by_role('button', name='Sign in', exact=True).click()
    page.get_by_role('button', name='Agent details', exact=True).wait_for()
    page.goto(url + address)
    page.get_by_text(ready).last.wait_for()
    page.wait_for_function("window.did_handshake && !document.querySelector('.sidebar-tabs .q-btn.disabled')")
    if name == 'vms':
        page.locator('.q-tree').get_by_text('shop-web-1', exact=True).click()
        page.locator('.terminal-pane').get_by_text('Files', exact=True).click()
        path = page.get_by_label('Path', exact=True)
        page.wait_for_function("document.querySelector('.files-pane input').value === '/'")
        path.fill('/srv/shop')
        path.press('Enter')
        page.get_by_text('sitemap.xml').wait_for()
    page.evaluate('document.fonts.ready')
    page.wait_for_timeout(3000)  # transitions, message times (every 2 s) and markers (every second)
    if not phone and name != 'approval':
        page.get_by_role('button', name='Refresh hierarchy', exact=True).click()  # 'updated 0 s ago'
        page.wait_for_timeout(700)
    # Whole rows in the small scrolling areas of the sidebar.
    if resources:
        page.get_by_text('GPUs', exact=True).evaluate('el => el.scrollIntoView()')
        page.locator('.q-tree__node--selected').evaluate("el => el.scrollIntoView({block: 'end'})")
    if name == 'vms':
        page.locator('.q-drawer .q-scrollarea__container').first.evaluate('el => el.scrollTop = el.scrollHeight - el.clientHeight - 14')
    page.mouse.move(0, 0)
    page.evaluate('document.activeElement?.blur()')
    page.wait_for_timeout(1500)  # scroll bars hide after a second
    page.screenshot(path=output / f'{name}.png', animations='disabled', caret='hide')
    context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('names', nargs='*', help='images to take, all by default')
    parser.add_argument('--output', type=Path, default=PROJECT / 'docs/screenshots')
    args = parser.parse_args()
    if unknown := set(args.names) - set(IMAGES):
        parser.error(f'Unknown image {", ".join(sorted(unknown))}; choose from {", ".join(IMAGES)}')
    from playwright.sync_api import sync_playwright
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
        process, url = start(state := Path(directory))
        try:
            seed(state)
            # Without this switch Chromium restarts every request because of the fixture's own certificate.
            browser = playwright.chromium.launch(args=['--ignore-certificate-errors'])
            for name in args.names or IMAGES:
                take(browser, url, name, args.output)
                print(args.output / f'{name}.png', (args.output / f'{name}.png').stat().st_size // 1024, 'KB')
            browser.close()
        finally:
            process.terminate()
            process.wait(timeout=20)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--serve']:
        serve(Path(sys.argv[2]), int(sys.argv[3]))
    else:
        main()

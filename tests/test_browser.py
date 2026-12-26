"""Real Chromium + NiceGUI browser tests; infrastructure/model providers are CI fixtures."""

import asyncio
import base64
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import weakref
from pathlib import Path

import pytest

playwright = pytest.importorskip('playwright.async_api', reason='Browser job installs Playwright separately')
pytestmark = pytest.mark.browser
from browser_evidence import browser_evidence  # noqa: E402, F401  (autouse fixture: artifacts of a failed test)


@pytest.fixture(autouse=True)
def fixture_certificate_accepted(monkeypatch):
    """The fixture server's certificate is self-signed. ignore_https_errors alone overrides each error by restarting
    the request, and Chromium gives up after 32 restarts (ERR_TOO_MANY_RETRIES): now and then a stylesheet went
    missing, the page was laid out wrong and clicks landed nowhere. With this switch the errors never arise."""
    launch = playwright.BrowserType.launch

    async def launch_accepting(browser_type, *args, **kwargs):
        if browser_type.name == 'chromium':
            kwargs['args'] = [*kwargs.get('args', []), '--ignore-certificate-errors']
        return await launch(browser_type, *args, **kwargs)

    monkeypatch.setattr(playwright.BrowserType, 'launch', launch_accepting)


@pytest.fixture(autouse=True)
def closing_menus_take_no_clicks(monkeypatch):
    """A closed menu stays on the page for 300 ms while it fades, and drops every click. A menu reopened within that time
    first shows its old copy, because the new one needs an answer from the server: clicks on its items were lost. Without
    pointer events the old copy fails Playwright's hit test, and click() waits for the new one."""
    goto = playwright.Page.goto
    prepared = weakref.WeakSet()

    async def goto_prepared(page, *args, **kwargs):
        if page not in prepared:
            prepared.add(page)
            await page.add_init_script("""{ const sheet = new CSSStyleSheet();
                sheet.replaceSync('.q-menu[class*="-leave-active"], .q-menu[class*="-leave-active"] * { pointer-events: none !important }');
                document.adoptedStyleSheets.push(sheet); }""")
        return await goto(page, *args, **kwargs)

    monkeypatch.setattr(playwright.Page, 'goto', goto_prepared)


async def test_browser_accepts_the_fixture_certificate_without_retrying(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page()  # no ignore_https_errors: only the launch switch can let this load
        await page.goto(url + '/login')
        await page.get_by_role('button', name='Sign in', exact=True).wait_for()
        await browser.close()


@pytest.mark.parametrize('engine', ['chromium', 'firefox'])
async def test_browser_click_held_across_a_server_update_still_selects(browser_app, engine):
    # NiceGUI before 3.19 rebuilt every template slot (the tree labels) on each update, so a click that spanned one
    # was lost. The sidebar status line ("updated N s ago") is updated every few seconds.
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await getattr(p, engine).launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await page.get_by_label('Search agents and domains', exact=True).fill('Research Admin')
        await tree_settled(page)
        label = page.locator('.q-tree').get_by_text('Research Admin', exact=True)
        await label.hover()
        status = page.locator('.q-drawer').get_by_text('CloudStack connected')
        before = await status.inner_text()
        await page.mouse.down()
        await playwright.expect(status).not_to_have_text(before, timeout=15000)  # status is refreshed every 5 s
        await page.mouse.up()
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await browser.close()


def start_fixture(tmp_path):
    """Start the fixture on a free port. A port freed by bind(0) can be taken by another xdist worker before the
    server binds it, so retry on a new port when the server dies with 'address already in use'."""
    project = Path(__file__).resolve().parent.parent
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(('PYTEST_', 'NICEGUI_'))}
    for attempt in range(5):
        # A failed attempt has already seeded the database and master key: start from an empty state directory,
        # or the retry dies on 'UNIQUE constraint failed: providers.name'.
        for leftover in tmp_path.iterdir():
            shutil.rmtree(leftover) if leftover.is_dir() else leftover.unlink()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        log = (tmp_path / 'browser-server.log').open('w')
        process = subprocess.Popen(
            [sys.executable, str(project / 'scripts/browser_fixture.py'), '--state-dir', str(tmp_path), '--port', str(port)],
            cwd=project, env={**environment, 'DIRIGENTENSTAB_BROWSER_FIXTURE': '1',
                              'PYTHONPATH': str(project)}, stdout=log, stderr=subprocess.STDOUT,
        )
        url = f'https://localhost:{port}'
        started = time.monotonic()
        last_error = None
        # Imports, migrations and TLS setup can exceed 12 seconds on shared CI storage, and 30 seconds on a CPU-starved
        # machine (4 xdist workers plus Chromium on 4 vCPUs). The loop leaves as soon as the server answers or dies.
        while time.monotonic() - started < 60:
            if process.poll() is not None:
                text = (tmp_path / 'browser-server.log').read_text()
                if 'address already in use' in text.lower() and attempt < 4:
                    break
                pytest.fail('Browser fixture failed to start:\n' + text)
            try:
                with urllib.request.urlopen(url + '/healthz', context=ssl._create_unverified_context(), timeout=1):
                    return process, log, url
            except (OSError, urllib.error.URLError) as exc:
                last_error = repr(exc)
                time.sleep(0.1)
        else:
            process.kill()
            pytest.fail(f'Browser fixture did not become ready after {time.monotonic() - started:.1f}s; '
                        f'last health probe: {last_error}\n' + (tmp_path / 'browser-server.log').read_text())
        log.close()


@pytest.fixture
def browser_app(tmp_path):
    process, log, url = start_fixture(tmp_path)
    try:
        yield url, tmp_path
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        log.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_vm_file_browser_lists_downloads_uploads_and_restores(browser_app, width, height):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)
        await page.goto(url + '/?vm=00000000-0000-0000-0000-000000000004&mode=files')
        pane = page.locator('.terminal-pane')
        files = pane.locator('.files-pane')
        await files.get_by_text('docs', exact=True).wait_for()
        await files.get_by_text(re.compile(r'^long-name-x+\.txt$')).wait_for()
        await playwright.expect(pane.get_by_label('Path', exact=True)).to_have_value('/')
        await playwright.expect(pane.get_by_role('button', name='Parent directory', exact=True)).to_be_disabled()
        # Directories first, then files.
        names = await files.locator('.q-item__label:not(.q-item__label--caption)').all_inner_texts()
        assert names[0] == 'docs'
        await files.get_by_text('docs', exact=True).click()
        await playwright.expect(pane.get_by_label('Path', exact=True)).to_have_value('/docs')
        await playwright.expect(pane.get_by_role('button', name='Parent directory', exact=True)).to_be_enabled()
        async with page.expect_download() as download:
            await pane.get_by_role('button', name='Download report.txt', exact=True).click()
        saved = await download.value
        await saved.save_as(state / f'download-{width}.txt')
        assert (saved.suggested_filename, (state / f'download-{width}.txt').read_text()) == ('report.txt', 'fixture report\n')
        await files.locator('input[type=file]').set_input_files(
            files=[{'name': 'upload.txt', 'mimeType': 'text/plain', 'buffer': b'uploaded'}])
        await files.locator('.q-list').get_by_text('upload.txt', exact=True).wait_for()
        assert (state / 'vm-files' / 'docs' / 'upload.txt').read_bytes() == b'uploaded'
        await files.locator('input[type=file]').set_input_files(
            files=[{'name': 'upload.txt', 'mimeType': 'text/plain', 'buffer': b'again'}])
        await page.get_by_text('Overwrite upload.txt?', exact=True).wait_for()
        await page.get_by_role('button', name='Cancel', exact=True).click()
        assert (state / 'vm-files' / 'docs' / 'upload.txt').read_bytes() == b'uploaded'
        huge = state / 'huge.bin'
        with huge.open('wb') as out:
            out.truncate(100 * 1024 * 1024 + 1)  # Sparse; Playwright caps in-memory buffers at 50 MB.
        await files.locator('input[type=file]').set_input_files(huge)
        await page.get_by_text('File too large (limit 100 MiB per file)', exact=True).wait_for()
        assert not (state / 'vm-files' / 'docs' / 'huge.bin').exists()
        await pane.get_by_role('button', name='Parent directory', exact=True).click()
        await playwright.expect(pane.get_by_label('Path', exact=True)).to_have_value('/')
        await playwright.expect(pane.get_by_role('button', name='Parent directory', exact=True)).to_be_disabled()
        await pane.get_by_label('Path', exact=True).fill('/b.txt')
        await pane.get_by_label('Path', exact=True).press('Enter')
        await pane.locator('[data-marker="terminal_error"], .text-red-600').filter(visible=True).wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert await files.evaluate('el => el.scrollWidth <= el.clientWidth')
        await page.screenshot(path=str(state / f'files-{width}x{height}.png'), full_page=True)
        await page.wait_for_function('location.search.endsWith("&mode=files")')
        await page.reload()
        await wait_ready(page)
        await files.get_by_text('docs', exact=True).wait_for()
        await playwright.expect(pane.get_by_role('button', name='Files', exact=True)).to_have_attribute('aria-pressed', 'true')
        await browser.close()


async def wait_ready(page):
    """Socket connected and, on the app page, the sidebar restored."""
    await page.wait_for_function(
        """() => window.socket?.connected && window.did_handshake
            && !document.querySelector('.sidebar-tabs .q-btn.disabled')""")


def view_tab(page, name):
    """A sidebar view toggle: Agents, VMs, Workspaces or Skills."""
    return page.locator('.q-drawer .sidebar-tabs').get_by_role('button', name=name, exact=True)


async def sidebar_restored(page):
    """The saved view choice has been applied: the toggles are enabled."""
    # By class, not by role: on a narrow screen the closed drawer is still the one being restored.
    await playwright.expect(page.locator('.q-drawer .sidebar-tabs .q-btn:not(.disabled)')).to_have_count(4)


async def expect_views(page, *shown):
    for name in ('Agents', 'VMs', 'Workspaces', 'Skills'):
        await playwright.expect(view_tab(page, name)).to_have_attribute('aria-pressed', str(name in shown).lower())


async def open_tab(page, name):
    """Switch the open settings dialog to a tab."""
    await page.get_by_role('dialog').get_by_role('tab', name=name, exact=True).click()


async def login(page, url):
    await page.goto(url + '/login')
    await page.get_by_label('Username', exact=True).fill('alice')
    await page.get_by_label('Password', exact=True).fill('browser-fixture-password')
    await page.get_by_role('button', name='Sign in', exact=True).click()
    await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Main Agent', exact=True).wait_for()
    await wait_ready(page)


def conversation_name(title):
    """Option name of a conversation whose marker (if any) precedes its title."""
    return re.compile(r'(^|\s)' + re.escape(title) + r'( · Pinned)? · [^·]+$')


async def filter_conversations(page, text):
    """Type into the conversation select as a person does: open it first. While the list is closed, a changed label
    (marker, age) replaces the text of the field, also between the two steps of fill(): the filter was then appended to
    the label and matched nothing."""
    select = page.get_by_label('Conversation', exact=True)
    if await select.get_attribute('aria-expanded') != 'true':
        await select.click()
    await playwright.expect(select).to_have_attribute('aria-expanded', 'true')
    await select.fill(text)


async def click_settled(locator):
    """Click once the element has stopped moving inside the viewport. Drawer and dialog transitions can leave an
    otherwise visible, stable-looking element offscreen or under a fading overlay, which makes click() retry until
    it times out."""
    page = locator.page
    await locator.wait_for()
    box = None
    for _ in range(50):
        await locator.scroll_into_view_if_needed()
        prev, box = box, await locator.bounding_box()
        size = page.viewport_size
        if box and prev == box and box['x'] >= 0 and box['y'] >= 0 \
                and box['x'] + box['width'] <= size['width'] and box['y'] + box['height'] <= size['height']:
            break
        await page.wait_for_timeout(50)
    await locator.click()


async def open_sidebar(page):
    """Open the agent drawer unless it is open. Wait for Quasar's show-if-above transition first: a drawer that is
    mid-close still counts as visible, so deciding early skipped the click and left it offscreen."""
    search = page.get_by_label('Search agents and domains', exact=True)
    box = None
    for _ in range(50):
        prev, box = box, await page.locator('.q-drawer').bounding_box()
        if prev == box:
            break
        await page.wait_for_timeout(100)
    if not await search.is_visible():
        await click_settled(page.get_by_role('button', name='Open agent hierarchy', exact=True))
    await search.wait_for()
    # Visible is not yet in place: on a phone the drawer still slides in, and what is measured now is off.
    await page.wait_for_function('document.querySelector(".q-drawer").getBoundingClientRect().x >= 0')


async def tree_settled(page):
    # The server persists the view before it sends the new nodes, and the tree animates its height
    # while expanding: its children overflow the clipped scroll area (and its scrollbar thumb
    # intercepts pointer events) until it is done.
    await page.wait_for_function(
        """() => { const t = document.querySelector('.q-drawer .q-tree') || document.querySelector('.q-tree');
            if (!t) return false;
            const settled = t.getBoundingClientRect().height + 1 >= t.scrollHeight
                && !t.querySelector('.q-slide-transition-enter-active, .q-slide-transition-leave-active, .q-transition--fade-enter-active');
            if (!settled) return false;
            const key = Math.round(t.getBoundingClientRect().height) + ':' + t.scrollHeight;
            const stable = t.__settledKey === key; t.__settledKey = key; return stable; }""")


async def click_tree_node(page, name):
    node = page.locator('.q-tree').get_by_text(name, exact=True)
    await node.wait_for()
    await tree_settled(page)
    # tree_settled can pass before the server applies the search filter: the nodes then sit inside clipped, still
    # expanding slide containers (rect is non-empty, but hit-testing reaches the search field or status label beneath).
    # Click only once the node is scrolled within the scroll area, hit-testable and has stopped moving.
    # Re-resolve the element on every poll: the tree may re-render it.
    await page.evaluate('window.__clickKey = null')
    await page.wait_for_function(
        """name => { const el = [...document.querySelectorAll('.q-tree span')].find(e => e.textContent.trim() === name && e.getClientRects().length);
            if (!el) return false;
            el.scrollIntoView({block: 'center'});
            const r = el.getBoundingClientRect(), at = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
            const key = name + r.x + ':' + r.y, stable = window.__clickKey === key; window.__clickKey = key;
            return stable && at && (el.contains(at) || el.closest('.q-tree__node-header')?.contains(at)); }""", arg=name)
    await node.click()


async def select_agent(page, name):
    await open_sidebar(page)
    search = page.get_by_label('Search agents and domains', exact=True)
    await search.fill(name)
    await click_tree_node(page, name)
    if page.viewport_size['width'] < 900:  # the drawer closes on narrow widths only
        await search.wait_for(state='hidden')
    await page.get_by_role('button', name='Agent details', exact=True).get_by_text(name, exact=True).wait_for()


async def ensure_navigation_open(page):
    # After a reload the drawer follows show-if-above: open on desktop, closed on mobile.
    close = page.get_by_role('button', name='Close agent hierarchy', exact=True)
    if not await close.is_visible():
        await page.get_by_role('button', name='Open agent hierarchy', exact=True).click()
    await close.wait_for()


async def open_configuration(page):
    await page.get_by_role('button', name='Agent details', exact=True).click()
    await page.locator('.agent-details').get_by_role('button', name='Configure', exact=True).click()


async def test_browser_secure_login_direct_chat_history_provider_and_logout(browser_app):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        page = await context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('console', lambda message: errors.append(message.text)
                if message.type == 'error' and 'Error while converting' in message.text else None)
        await login(page, url)
        cookie = next(cookie for cookie in await context.cookies() if cookie['name'] == 'ds_session')
        assert cookie['httpOnly'] and cookie['secure'] and cookie['sameSite'] == 'Strict'
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill('Inspect the research VM')
        await page.get_by_role('button', name='Send', exact=True).click()
        output = 'Infrastructure checked. The research VM is running.'
        await page.get_by_text(output, exact=True).wait_for()
        await page.get_by_text('execute_api · Completed', exact=False).first.click()
        assert await page.get_by_text('execute_api', exact=False).count() >= 1
        from scripts.browser_fixture import PRIVATE_VALUES
        content = await page.content()
        assert all(secret not in content for secret in PRIVATE_VALUES)
        await page.get_by_role('button', name='New conversation', exact=True).click()
        await page.get_by_text(output, exact=True).wait_for(state='detached')
        await filter_conversations(page, 'Inspect the research VM')
        await page.get_by_role('option', name=conversation_name('Inspect the research VM')).click()
        await page.get_by_text(output, exact=True).wait_for()
        await open_sidebar(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Model providers', exact=True).click()
        await page.get_by_label('Base URL (including /v1)', exact=True).wait_for()
        await page.get_by_label('Summary model provider', exact=True).wait_for()
        await page.get_by_role('button', name='Close', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await page.evaluate('window.scrollTo(0, 0)')
        await page.screenshot(path=str(state / 'desktop.png'), full_page=True)
        await page.set_viewport_size({'width': 390, 'height': 844})
        await page.locator('.q-drawer--mobile').wait_for(state='attached')
        await page.get_by_label('Search agents and domains', exact=True).wait_for(state='hidden')
        await page.locator('.agent-details').get_by_role('button', name='Configure', exact=True).wait_for(state='hidden')
        await page.evaluate('window.scrollTo(0, 0)')
        assert await page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
        await page.screenshot(path=str(state / 'mobile.png'), full_page=True)
        assert not errors
        assert await page.locator('.q-header').get_by_role('button', name='Sign out').count() == 0
        assert await page.locator('[data-mark="hub_activity"]').count() == 0
        await page.get_by_role('button', name='Open agent hierarchy', exact=True).click()
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Sign out', exact=True).click()
        await page.get_by_role('button', name='Sign in', exact=True).wait_for()
        assert not any(cookie['name'] == 'ds_session' for cookie in await context.cookies())
        await browser.close()


async def test_browser_ctrl_enter_sends_message_and_enter_adds_newline(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await (await browser.new_context(ignore_https_errors=True)).new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        message = page.get_by_label('Message', exact=True)
        await message.fill('Inspect the research VM')
        await message.press('Enter')
        assert await message.input_value() == 'Inspect the research VM\n'
        output = page.get_by_text('Infrastructure checked. The research VM is running.', exact=True)
        assert await output.count() == 0
        await message.press('Control+Enter')
        await output.wait_for()
        assert await message.input_value() == ''
        await browser.close()


async def test_browser_composer_draft_survives_reload_and_clears_on_send(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await (await browser.new_context(ignore_https_errors=True)).new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        message = page.get_by_label('Message', exact=True)
        await message.fill('Draft for a new conversation')
        await page.wait_for_timeout(700)
        await page.reload()
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await playwright.expect(message).to_have_value('Draft for a new conversation')
        await message.press('Control+Enter')
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await message.fill('Follow-up draft')
        await page.get_by_role('button', name='New conversation', exact=True).click()
        await playwright.expect(message).to_have_value('')
        await message.fill('Second draft')
        await filter_conversations(page, 'Draft for a new conversation')
        await page.get_by_role('option', name=conversation_name('Draft for a new conversation')).click()
        await playwright.expect(message).to_have_value('Follow-up draft')
        await page.wait_for_timeout(700)
        await page.reload()
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await playwright.expect(message).to_have_value('Follow-up draft')
        await message.press('Control+Enter')
        await page.wait_for_timeout(500)
        await page.reload()
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await playwright.expect(message).to_have_value('')
        await browser.close()


async def test_browser_remembers_last_open_conversation_per_agent(browser_app):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True)
        page = await context.new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        message = page.get_by_label('Message', exact=True)
        for title in ('First research conversation', 'Second research conversation'):
            await message.fill(title)
            await page.get_by_role('button', name='Send', exact=True).click()
            await page.get_by_text(title, exact=True).last.wait_for()
            await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
            await page.get_by_role('button', name='New conversation', exact=True).click()
        await filter_conversations(page, 'First research conversation')
        await page.get_by_role('option', name=conversation_name('First research conversation')).click()
        await page.locator('.q-message').get_by_text('First research conversation', exact=True).wait_for()
        await message.fill('Unsent research draft')
        await select_agent(page, 'Main Agent')
        await message.fill('Main conversation')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await select_agent(page, 'Research Admin')
        await playwright.expect(message).to_have_value('Unsent research draft')
        await page.locator('.q-message').get_by_text('First research conversation', exact=True).wait_for()
        assert await page.get_by_text('Second research conversation', exact=True).count() == 0
        await page.reload()
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await page.locator('.q-message').get_by_text('First research conversation', exact=True).wait_for()
        await ensure_navigation_open(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Sign out', exact=True).click()
        await page.get_by_role('button', name='Sign in', exact=True).wait_for()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await page.locator('.q-message').get_by_text('First research conversation', exact=True).wait_for()
        from dirigentenstab.store import Store
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        main_conversation = store.one("SELECT value FROM platform_settings WHERE name LIKE 'last_conversation:%' "
                                      "AND name NOT LIKE '%:research'")['value']
        for invalid_id in ('deleted-conversation', main_conversation):
            store.execute("UPDATE platform_settings SET value=? WHERE name LIKE 'last_conversation:%:research'",
                          (invalid_id,))
            await select_agent(page, 'Main Agent')
            await select_agent(page, 'Research Admin')
            await page.locator('.q-message').get_by_text('Second research conversation', exact=True).wait_for()
        await page.get_by_role('button', name='New conversation', exact=True).click()
        await message.fill('New draft')
        await select_agent(page, 'Main Agent')
        await select_agent(page, 'Research Admin')
        await playwright.expect(message).to_have_value('New draft')
        assert await page.locator('.q-message').count() == 0
        await page.reload()
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        assert await page.locator('.q-message').count() == 0
        await browser.close()


async def test_browser_disabled_cloudstack_human_loses_existing_socket_access(browser_app):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True)
        page = await context.new_page()
        await login(page, url)
        (state / 'human-disabled').touch()
        # The activity timer revalidates the socket session and redirects automatically; the native re-check runs every 30 s.
        await page.get_by_role('button', name='Sign in', exact=True).wait_for(timeout=60000)
        response = await context.request.get(url + '/')
        assert response.url.endswith('/login')
        await browser.close()


async def test_browser_provider_switch_replaces_only_the_previous_default_model(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await open_configuration(page)
        model = page.get_by_label('Model ID', exact=True)
        await page.get_by_text('2 models available.', exact=False).wait_for()
        await playwright.expect(model).to_have_value('fixture-model')
        provider = page.get_by_label('Model provider', exact=True)
        for name, expected, value in [('Empty', 'No models discovered', ''), ('Local fixture', '2 models available', 'fixture-model')]:
            await provider.click()  # the previous provider's default model follows the provider
            await page.get_by_role('option', name=name, exact=True).click()
            await page.get_by_text(expected, exact=False).last.wait_for()
            await playwright.expect(model).to_have_value(value)
        await browser.close()


@pytest.mark.parametrize('engine', ['chromium', 'firefox'])
async def test_mobile_deep_agent_switch_markdown_keyboard_and_models(browser_app, engine):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await getattr(p, engine).launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': 390, 'height': 844},
                                            is_mobile=engine == 'chromium', has_touch=True)
        page = await context.new_page()
        await login(page, url)
        message = page.get_by_label('Message', exact=True)
        assert await message.is_visible()
        assert await page.get_by_role('button', name='Send', exact=True).is_disabled()
        assert (await message.bounding_box())['x'] < 100
        for name in ('Team 11 Level 3', 'Team 2 Level 3'):
            try:
                await select_agent(page, name)
            except Exception:
                await page.screenshot(path=str(state / 'selection-failure.png'), full_page=True)
                raise
            assert (await message.bounding_box())['x'] < 100
            assert await page.evaluate('window.scrollY === 0')
        await select_agent(page, 'Team 2 Level 3')  # re-selecting the open agent closes the drawer too
        await open_configuration(page)
        model = page.get_by_label('Model ID', exact=True)
        await page.get_by_text('2 models available.', exact=False).wait_for()
        provider = page.get_by_label('Model provider', exact=True)
        await model.fill('custom-private-model')
        await model.press('Enter')
        for name, expected in [('Unsupported', 'custom Model ID'), ('Empty', 'No models discovered'),
                               ('Unauthorized', 'rejected authentication'), ('Local fixture', '2 models available')]:
            await provider.click()
            await page.get_by_role('option', name=name, exact=True).click()
            await page.get_by_text(expected, exact=False).last.wait_for()
            assert await model.input_value() == 'custom-private-model'
        await page.get_by_role('button', name='Save', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await page.reload()
        await wait_ready(page)
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Team 2 Level 3', exact=True).wait_for()
        await open_configuration(page)
        await page.get_by_label('Model ID', exact=True).wait_for()
        await playwright.expect(page.get_by_label('Model ID', exact=True)).to_have_value('custom-private-model')
        await page.get_by_role('button', name='Cancel', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await message.fill('markdown stress')
        try:
            await page.get_by_role('button', name='Send', exact=True).click()
        except Exception:
            await page.screenshot(path=str(state / 'submission-failure.png'), full_page=True)
            print('Textarea at failed submission:', await message.input_value())
            raise
        await page.get_by_role('heading', name='Infrastructure report', exact=True).wait_for()
        await playwright.expect(page.get_by_role('button', name='Stop conversation', exact=True)).not_to_be_visible()
        await playwright.expect(page.locator('.thinking-indicator')).not_to_be_visible()
        assert await page.locator('.conversation .run-status').count() == 0
        assert await page.locator('.markdown table').count() == 1
        assert await page.locator('.markdown pre code').count() == 1
        assert not await page.evaluate('window.injected === true')
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert await page.locator('.messages .q-scrollarea__container').evaluate('el => el.scrollWidth <= el.clientWidth')
        await page.screenshot(path=str(state / 'mobile-chat.png'), full_page=True)
        await message.focus()
        # Android Chrome can shrink only visualViewport, and can move focus during keyboard animation.
        await page.evaluate('''() => {
            Object.defineProperty(visualViewport,'height',{configurable:true,get:()=>480});
            visualViewport.dispatchEvent(new Event('resize'));
            document.activeElement.blur();
        }''')
        await page.locator('.agent-details').wait_for(state='hidden')
        assert await page.evaluate('innerHeight') == 844
        box = await message.bounding_box()
        assert box and box['y'] + box['height'] <= 480
        await page.screenshot(path=str(state / 'mobile-visual-keyboard.png'), full_page=True)
        await page.evaluate("delete visualViewport.height;visualViewport.dispatchEvent(new Event('resize'))")
        await page.get_by_role('button', name='Agent details', exact=True).wait_for()
        await open_configuration(page)
        await page.get_by_label('Model ID', exact=True).wait_for()
        await page.evaluate('''() => {
            Object.defineProperty(visualViewport,'height',{configurable:true,get:()=>480});
            visualViewport.dispatchEvent(new Event('resize'));
        }''')
        cancel = page.get_by_role('button', name='Cancel', exact=True)
        await cancel.scroll_into_view_if_needed()
        dialog = await page.locator('.q-dialog__inner > .q-card').bounding_box()
        cancel_box = await cancel.bounding_box()
        await page.screenshot(path=str(state / 'mobile-config-keyboard.png'), full_page=True)
        assert dialog and dialog['y'] >= 0 and dialog['y'] + dialog['height'] <= 480
        assert cancel_box and cancel_box['y'] + cancel_box['height'] <= 480
        await cancel.click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await page.evaluate("delete visualViewport.height;visualViewport.dispatchEvent(new Event('resize'))")
        await message.focus()
        await page.set_viewport_size({'width': 390, 'height': 480})
        await page.locator('.agent-details').wait_for(state='hidden')
        await page.wait_for_function('() => { const r = document.querySelector(".composer")?.getBoundingClientRect(); return r && r.bottom <= 480; }')
        box = await message.bounding_box()
        await page.screenshot(path=str(state / 'mobile-keyboard.png'), full_page=True)
        assert box and box['y'] + box['height'] <= 480, await page.evaluate('''() => ({
            viewport:visualViewport.height, elements:[...document.querySelectorAll('.q-header,.nicegui-content,.workspace,.conversation,.composer')]
            .map(el=>({class:el.className,rect:el.getBoundingClientRect().toJSON(),min:getComputedStyle(el).minHeight}))})''')
        await page.set_viewport_size({'width': 390, 'height': 844})
        await page.get_by_role('button', name='Open agent hierarchy', exact=True).click()
        await page.get_by_label('Search agents and domains', exact=True).fill('Team')
        await page.locator('.q-tree').get_by_text('Research Admin', exact=True).wait_for()
        await page.screenshot(path=str(state / 'mobile-drawer.png'), full_page=True)
        await browser.close()


async def test_browser_long_task_completes_without_budget_pause_and_restores(browser_app):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await page.get_by_label('Message', exact=True).fill('bounded lifecycle')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Bounded lifecycle complete', exact=True).wait_for()
        assert await page.get_by_role('button', name='Continue saved task', exact=True).count() == 0
        await playwright.expect(page.get_by_role('button', name='Stop conversation', exact=True)).not_to_be_visible()
        await playwright.expect(page.locator('.thinking-indicator')).not_to_be_visible()
        assert await page.locator('.conversation .run-status').count() == 0
        await playwright.expect(page.get_by_text('Tools: 5', exact=False)).not_to_be_visible()
        await page.get_by_role('button', name='Run details', exact=True).click()
        await page.get_by_text('Tools: 5', exact=False).wait_for()
        assert await page.locator('.messages .q-scrollarea__container').evaluate('el => el.scrollWidth <= el.clientWidth')
        box = await page.get_by_label('Message', exact=True).bounding_box()
        assert box['y'] + box['height'] <= 844
        await page.screenshot(path=str(state / 'long-task-completed.png'), full_page=True)
        await page.get_by_label('Message', exact=True).fill('Inspect resources in a second turn')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await page.get_by_text('Bounded lifecycle complete', exact=True).wait_for()
        await page.reload()
        await wait_ready(page)
        await filter_conversations(page, 'bounded lifecycle')
        await page.get_by_role('option', name=conversation_name('bounded lifecycle')).click()
        await page.get_by_text('Bounded lifecycle complete', exact=True).wait_for()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        assert await page.get_by_text('Inspect resources in a second turn', exact=True).count() == 1
        await browser.close()


async def test_cloudstack_dashboard_header_mobile_and_platform_configuration(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        link = page.get_by_role('link', name='CloudStack Dashboard', exact=True).filter(visible=True)
        await link.wait_for()
        assert await link.get_attribute('href') == 'https://cloudstack.tailnet.invalid/client/'
        assert await link.get_attribute('target') == '_blank'
        assert 'noopener' in await link.get_attribute('rel')
        await page.set_viewport_size({'width': 390, 'height': 844})
        await page.locator('.q-drawer--mobile').wait_for(state='attached')
        await page.get_by_label('Search agents and domains', exact=True).wait_for(state='hidden')
        await page.get_by_role('button', name='Open agent hierarchy', exact=True).click()
        await page.get_by_label('Search agents and domains', exact=True).wait_for()
        await page.get_by_role('button', name='Close agent hierarchy', exact=True).click()
        await page.get_by_label('Search agents and domains', exact=True).wait_for(state='hidden')
        await page.get_by_role('button', name='Open agent hierarchy', exact=True).click()
        await link.wait_for()
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Platform settings', exact=True).click()
        limit = page.get_by_label('Open escalation requests per agent', exact=True)
        await playwright.expect(limit).to_have_value('3')
        await limit.fill('2')
        slots = page.get_by_label('Runs at the same time', exact=True)
        await playwright.expect(slots).to_have_value('4')
        await slots.fill('6')
        await page.get_by_label('CloudStack Dashboard URL', exact=True).fill('https://another.tailnet.invalid/client')
        await page.get_by_role('button', name='Save', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        assert await link.get_attribute('href') == 'https://another.tailnet.invalid/client/'
        await page.reload()
        await wait_ready(page)
        await page.get_by_role('button', name='Open agent hierarchy', exact=True).click()
        await link.wait_for()
        assert await link.get_attribute('href') == 'https://another.tailnet.invalid/client/'
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Platform settings', exact=True).click()
        await playwright.expect(limit).to_have_value('2')
        await playwright.expect(slots).to_have_value('6')
        await browser.close()


async def test_owner_sets_and_deletes_write_only_secret_on_mobile(browser_app):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await page.get_by_role('button', name='Open agent hierarchy', exact=True).click()
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Platform settings', exact=True).click()
        await open_tab(page, 'Secrets')
        name = page.get_by_label('Secret name', exact=True)
        await name.fill('GH_TOKEN')
        await name.press('Enter')
        await page.get_by_label('Value (never shown again)', exact=True).fill('ghp_browser_secret_value')
        await page.get_by_role('button', name='Set secret', exact=True).click()
        await page.get_by_text('Secret saved.').wait_for()
        assert await page.get_by_label('Value (never shown again)', exact=True).input_value() == ''
        assert 'ghp_browser_secret_value' not in await page.content()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        from dirigentenstab.store import Store
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        assert [row['name'] for row in store.all('SELECT name FROM secrets')] == ['GH_TOKEN']
        await page.get_by_role('button', name='Delete secret', exact=True).click()
        await page.get_by_text('Secret deleted.').wait_for()
        assert store.all('SELECT name FROM secrets') == []
        await browser.close()


async def test_configure_gpu_section_widens_ancestors_on_save_and_has_no_overflow(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await page.get_by_role('button', name='Settings', exact=True).click()
        assert await page.get_by_role('button', name='GPU policies', exact=True).count() == 0
        await page.keyboard.press('Escape')
        await open_configuration(page)
        await open_tab(page, 'GPU')
        await page.get_by_text('GPUs owned by this agent', exact=True).wait_for()
        assert await page.get_by_text('Loading GPU settings…').count() == 0
        await page.get_by_text('GPUs owned by this agent', exact=True).scroll_into_view_if_needed()
        await page.get_by_label('Allowed vGPU profiles', exact=True).fill('GRID P40-8Q')
        await page.get_by_role('option', name='GRID P40-8Q', exact=True).click()
        await page.keyboard.press('Escape')
        await page.get_by_label('Max vGPUs (-1 = unlimited)', exact=True).fill('1')
        await page.get_by_label('Max vGPUs (-1 = unlimited)', exact=True).press('Tab')
        for width, height in [(1440, 900), (390, 844)]:
            await page.set_viewport_size({'width': width, 'height': height})
            assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
            assert await page.locator('.q-dialog .q-card').evaluate('el => el.scrollWidth <= el.clientWidth')
        await page.screenshot(path=str(state / 'gpu-configure-mobile.png'), full_page=True)
        await page.get_by_role('button', name='Save', exact=True).click()
        confirm = page.get_by_text('Widen ancestor GPU policies?', exact=True)
        await confirm.wait_for()
        assert await page.get_by_text('Global Admin: allow GRID P40-8Q').count() == 1
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.screenshot(path=str(state / 'gpu-widen-confirm-mobile.png'), full_page=True)
        await page.get_by_role('button', name='Widen and save', exact=True).click()
        await confirm.wait_for(state='hidden')
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        policies = json.loads(store.one("SELECT value FROM platform_settings WHERE name='fixture_gpu_policies'")['value'])
        assert policies['main-domain']['max_allocations'] == 1
        assert policies['main-domain']['profiles'] == ['nvidia-51']
        assert policies['00000000-0000-0000-0000-000000000001']['profiles'] == ['nvidia-51']
        await browser.close()


async def test_configure_gpu_section_releases_a_free_owned_gpu(browser_app):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await open_configuration(page)
        await open_tab(page, 'GPU')
        await page.get_by_text('GPUs owned by this agent', exact=True).wait_for()
        await page.get_by_text('00000000-0000-0000-0000-0000000000a1').first.wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.get_by_role('button', name='Release', exact=True).click()
        await page.get_by_text('GPU released; it is now free and unassigned.').wait_for()
        assert await page.get_by_role('button', name='Release', exact=True).count() == 0
        await browser.close()


async def test_browser_agent_system_prompt_and_mcp_settings_persist(browser_app):
    from dirigentenstab.limits import APP_ROOT_AGENT
    from dirigentenstab.store import Store

    url, state = browser_app
    secret = 'tvly-browser-fixture-mcp-credential'
    prompt = 'Answer infrastructure questions in German and ask before deleting resources.'
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        page = await context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        await login(page, url)
        await open_configuration(page)
        await open_tab(page, 'Access')
        owner_access = page.get_by_role('checkbox', name='Access owner SSH public key', exact=True)
        await playwright.expect(owner_access).to_be_checked()
        await owner_access.click()
        await open_tab(page, 'Prompt')
        await page.get_by_label('System prompt', exact=True).fill(prompt)
        await page.get_by_role('button', name='Save', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await open_configuration(page)
        await open_tab(page, 'Prompt')
        await playwright.expect(page.get_by_label('System prompt', exact=True)).to_have_value(prompt)
        await open_tab(page, 'Access')
        await playwright.expect(owner_access).not_to_be_checked()
        await open_tab(page, 'Tools')
        await page.get_by_role('button', name='MCP tools', exact=True).click()
        await page.get_by_label('Server name', exact=True).fill('Tavily web search')
        await page.get_by_label('HTTPS Streamable HTTP endpoint', exact=True).fill('https://mcp.tavily.com/mcp')
        bearer = page.get_by_label('API key / bearer token (blank keeps existing)', exact=True)
        assert await bearer.get_attribute('type') == 'password'
        await bearer.fill(secret)
        await page.get_by_role('button', name='Save server settings', exact=True).click()
        await page.get_by_text('2 tools available.', exact=False).wait_for()
        assert await bearer.input_value() == ''
        search_tool = page.get_by_role('checkbox', name='tavily_search', exact=True)
        extract_tool = page.get_by_role('checkbox', name='tavily_extract', exact=True)
        await search_tool.wait_for()
        assert await search_tool.get_attribute('aria-checked') == 'false'
        assert await extract_tool.get_attribute('aria-checked') == 'false'
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        assert store.all('SELECT * FROM mcp_assignments') == []
        await search_tool.click()
        await page.get_by_role('checkbox', name='tavily_search', exact=True, checked=True).wait_for()
        await page.get_by_role('button', name='Save assigned tools', exact=True).click()
        await page.get_by_text('Assigned tools saved for this agent.', exact=True).wait_for()
        server = store.one('SELECT * FROM mcp_servers')
        assert server['url'] == 'https://mcp.tavily.com/mcp'
        assert store.open(server['token']) == secret and secret.encode() not in server['token']
        assert json.loads(store.one('SELECT tools FROM mcp_assignments WHERE agent_id=?', (APP_ROOT_AGENT,))['tools']) == ['tavily_search']
        assert store.one('SELECT instructions FROM agents WHERE id=?', (APP_ROOT_AGENT,))['instructions'] == prompt
        assert secret not in await page.content()

        await page.set_viewport_size({'width': 390, 'height': 844})
        await page.reload()
        await wait_ready(page)
        await open_configuration(page)
        await open_tab(page, 'Prompt')
        await playwright.expect(page.get_by_label('System prompt', exact=True)).to_have_value(prompt)
        await open_tab(page, 'Access')
        await playwright.expect(owner_access).not_to_be_checked()
        await open_tab(page, 'Tools')
        await page.get_by_role('button', name='MCP tools', exact=True).click()
        await page.get_by_role('checkbox', name='tavily_search', exact=True, checked=True).wait_for()
        assert await extract_tool.get_attribute('aria-checked') == 'false'
        (state / 'mcp-unavailable').touch()
        await page.get_by_role('button', name='Refresh tools', exact=True).click()
        await page.get_by_text('Your selections are preserved.', exact=False).wait_for()
        assert await search_tool.get_attribute('aria-checked') == 'true'
        assert json.loads(store.one('SELECT tools FROM mcp_assignments WHERE agent_id=?', (APP_ROOT_AGENT,))['tools']) == ['tavily_search']
        (state / 'mcp-unavailable').unlink()
        assert await bearer.input_value() == ''
        await page.get_by_role('checkbox', name='Clear saved bearer token', exact=True).click()
        await page.get_by_role('checkbox', name='Clear saved bearer token', exact=True, checked=True).wait_for()
        await page.get_by_role('button', name='Save server settings', exact=True).click()
        await page.get_by_text('2 tools available.', exact=False).wait_for()
        assert store.open(store.one('SELECT token FROM mcp_servers')['token']) == ''
        await page.screenshot(path=str(state / 'mcp-settings.png'), full_page=True)
        await page.get_by_role('button', name='Delete server', exact=True).click()
        await page.get_by_text('Tavily web search is still in use', exact=True).wait_for()
        await page.get_by_text('Used by: Main Agent.', exact=False).wait_for()
        await page.get_by_role('dialog').last.get_by_role('button', name='Close', exact=True).click()
        await page.get_by_text('Tavily web search is still in use', exact=True).wait_for(state='hidden')
        await page.get_by_role('button', name='Close MCP tools', exact=True).click()
        await page.get_by_role('button', name='Cancel', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await select_agent(page, 'Research Admin')
        await open_configuration(page)
        await open_tab(page, 'Access')
        await playwright.expect(owner_access).to_be_disabled()
        await playwright.expect(owner_access).not_to_be_checked()
        await page.get_by_text('Disabled by an ancestor. The saved selection is retained.', exact=True).wait_for()
        assert store.one("SELECT owner_ssh_key_enabled FROM agents WHERE id='research'")['owner_ssh_key_enabled'] == 1
        await page.screenshot(path=str(state / 'owner-key-inherited-disabled-mobile.png'), full_page=True)
        assert not errors
        await browser.close()


async def test_browser_header_agent_details_and_sidebar_selection_on_desktop_and_mobile(browser_app):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        details = page.locator('.agent-details')
        opener = page.locator('.q-header').get_by_role('button', name='Agent details', exact=True)
        configure = details.get_by_role('button', name='Configure', exact=True)
        subgroup = details.get_by_role('button', name='Create subgroup', exact=True)
        for width, height in [(1440, 900), (390, 844)]:
            await page.set_viewport_size({'width': width, 'height': height})
            if width <= 900:
                await page.locator('.q-drawer--mobile').wait_for(state='attached')
            toggle = page.locator('.q-header').get_by_role('button', name='Open agent hierarchy', exact=True)
            await playwright.expect(toggle).to_be_visible()
            await playwright.expect(opener).to_be_visible()
            assert await page.get_by_label('Agent', exact=True).count() == 0
            assert await page.get_by_label('Chat directly with an agent', exact=True).count() == 0
            assert await page.locator('.workspace .agent-details').count() == 0
            controls = page.locator('.conversation-controls')
            assert await controls.get_by_label('Conversation', exact=True).is_visible()
            assert await controls.get_by_role('button', name='New conversation', exact=True).is_visible()
            assert await controls.evaluate('el => el.parentElement.firstElementChild === el')
            assert await page.locator('.conversation').evaluate('el => el.previousElementSibling.classList.contains("conversation-controls")')
            run_details_button = controls.get_by_role('button', name='Run details', exact=True)
            await playwright.expect(run_details_button).to_be_visible()
            new_btn_box = await controls.get_by_role('button', name='New conversation', exact=True).bounding_box()
            run_btn_box = await run_details_button.bounding_box()
            assert run_btn_box and new_btn_box and run_btn_box['x'] > new_btn_box['x']
            await run_details_button.click()
            run_details_menu = page.locator('.run-details-menu')
            await run_details_menu.wait_for()
            menu_box = await run_details_menu.bounding_box()
            assert menu_box and 0 <= menu_box['x'] and menu_box['x'] + menu_box['width'] <= width + 2
            assert 0 <= menu_box['y'] and menu_box['y'] + menu_box['height'] <= height + 2
            await page.keyboard.press('Escape')
            await run_details_menu.wait_for(state='hidden')
            assert await page.locator('.conversation .run-details').count() == 0
            assert await page.locator('.conversation .run-status').count() == 0
            send_button = page.get_by_role('button', name='Send', exact=True)
            await playwright.expect(send_button).to_be_visible()
            assert await send_button.locator('.q-icon').count() == 1
            assert await send_button.locator('.q-btn__content > :not(.q-icon)').count() == 0
            assert 'Send' not in (await send_button.inner_text()).split()
            msg_box = await page.locator('.composer .q-field__control').bounding_box()
            snd_box = await send_button.bounding_box()
            assert msg_box and snd_box
            assert abs(msg_box['y'] - snd_box['y']) <= 2
            assert abs(msg_box['height'] - snd_box['height']) <= 2
            assert abs(snd_box['width'] - 44) <= 2 and abs(snd_box['height'] - 44) <= 2
            assert snd_box['x'] + snd_box['width'] <= width
            search = page.get_by_label('Search agents and domains', exact=True)
            if await search.is_visible():
                await page.get_by_role('button', name='Close agent hierarchy', exact=True).click()
            await search.wait_for(state='hidden')
            await toggle.focus()
            await toggle.press('Enter')
            await playwright.expect(search).to_be_visible()
            await select_agent(page, 'Research Admin')
            await details.wait_for(state='hidden')
            await opener.click()
            await configure.wait_for()
            await subgroup.wait_for()
            conf_box = await configure.bounding_box()
            sub_box = await subgroup.bounding_box()
            assert conf_box and sub_box and abs(conf_box['y'] - sub_box['y']) <= 1
            await details.get_by_text('Domain administrator', exact=True).wait_for()
            await details.get_by_text('Model: Local fixture / fixture-model', exact=True).wait_for()
            await details.get_by_text('Domain details', exact=True).click()
            await details.get_by_text('Administrator account: research-account', exact=True).wait_for()
            await details.get_by_text('Virtual machines', exact=True).click()
            await details.get_by_text('research-vm · Running', exact=True).scroll_into_view_if_needed()
            menu_box = await page.locator('.agent-details-menu').bounding_box()
            assert menu_box and 0 <= menu_box['x'] <= width - menu_box['width']
            assert 0 <= menu_box['y'] <= height - menu_box['height']
            await page.screenshot(path=str(state / f'header-agent-details-open-{width}.png'), full_page=True)
            await details.get_by_role('button', name='Close agent details', exact=True).click()
            await details.wait_for(state='hidden')
            await open_configuration(page)
            await open_tab(page, 'Prompt')
            await page.get_by_label('System prompt', exact=True).wait_for()
            await details.wait_for(state='hidden')
            await page.get_by_role('button', name='Cancel', exact=True).click()
            await page.get_by_role('dialog').wait_for(state='hidden')
            await opener.click()
            await subgroup.click()
            await page.get_by_text('Create subgroup under Research Admin', exact=True).wait_for()
            await details.wait_for(state='hidden')
            await page.get_by_role('button', name='Cancel', exact=True).click()
            await page.get_by_role('dialog').wait_for(state='hidden')
            await opener.click()
            await details.wait_for()
            await page.keyboard.press('Escape')
            await details.wait_for(state='hidden')
            await page.screenshot(path=str(state / f'header-agent-details-closed-{width}.png'), full_page=True)
            await select_agent(page, 'Main Agent')
            await opener.click()
            await configure.wait_for()
            await details.get_by_role('button', name='Close agent details', exact=True).click()
            await details.wait_for(state='hidden')
            assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert await page.locator('.messages .q-scrollarea__container').evaluate('el => el.scrollWidth <= el.clientWidth')
        await browser.close()


async def test_browser_global_admin_separate_entry_and_configuration(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        for width, height in [(1440, 900), (390, 844)]:
            await page.set_viewport_size({'width': width, 'height': height})
            if width <= 900:
                await page.locator('.q-drawer--mobile').wait_for(state='attached')
            search = page.get_by_label('Search agents and domains', exact=True)
            await open_sidebar(page)
            await search.fill('')
            global_node = page.locator('.q-tree').get_by_text('Global Admin', exact=True)
            # One atomic in-page check: selecting the opening agent re-renders the node headers a moment after
            # login, and a node's bounding_box() is None while its header content is being replaced.
            await page.wait_for_function(
                """() => { const y = name => [...document.querySelectorAll('.q-tree span')]
                        .find(e => e.textContent.trim() === name && e.getClientRects().length)?.getBoundingClientRect().y;
                    const global = y('Global Admin'), main = y('Main Agent');
                    return global !== undefined && main !== undefined && global < main; }""")
            await global_node.click()
            if width < 900:
                await search.wait_for(state='hidden')
            await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Global Admin', exact=True).wait_for()
            await page.get_by_role('button', name='Agent details', exact=True).click()
            await page.locator('.agent-details').get_by_text('Root administrator', exact=True).wait_for()
            await page.locator('.agent-details').get_by_role('button', name='Configure', exact=True).click()
            await open_tab(page, 'Prompt')
            await page.get_by_label('System prompt', exact=True).wait_for()
            await page.get_by_role('button', name='Cancel', exact=True).click()
            await page.get_by_role('dialog').wait_for(state='hidden')
            await select_agent(page, 'Main Agent')
            assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await browser.close()


async def test_browser_thinking_settings_follow_model_metadata_and_pending_animation(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await open_configuration(page)
        await page.get_by_text('Levels advertised by the provider model API.', exact=True).wait_for()
        thinking = page.get_by_label('Thinking level', exact=True)
        await thinking.click()
        await page.get_by_role('option', name='Max', exact=True).click()
        await page.get_by_role('button', name='Save', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        assert store.one("SELECT thinking FROM agents WHERE id='research'")['thinking'] == 'max'
        await page.reload()
        await wait_ready(page)
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await open_configuration(page)
        await page.get_by_text('Levels advertised by the provider model API.', exact=True).wait_for()
        await thinking.click()
        await playwright.expect(page.get_by_role('option', name='Max', exact=True)).to_have_attribute('aria-selected', 'true')
        await page.keyboard.press('Escape')
        model = page.get_by_label('Model ID', exact=True)
        await model.fill('second-model')
        await model.press('Enter')
        await page.get_by_text('The previous thinking level is unavailable for this model;', exact=False).wait_for()
        await thinking.click()
        assert await page.get_by_role('option', name='Max', exact=True).count() == 0
        assert await page.get_by_role('option', name='On', exact=True).count() == 0
        await page.get_by_role('option', name='High', exact=True).click()
        await page.get_by_role('button', name='Save', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        assert store.one("SELECT model,thinking FROM agents WHERE id='research'") == {
            'model': 'second-model', 'thinking': 'high'}
        indicator = page.locator('.thinking-indicator')
        assert not await indicator.is_visible()
        await page.get_by_label('Message', exact=True).fill('thinking indicator')
        await page.get_by_role('button', name='Send', exact=True).click()
        await indicator.wait_for()
        assert await indicator.get_attribute('role') == 'status'
        assert await indicator.get_by_text('Thinking…', exact=True).is_visible()
        assert await indicator.locator('.thinking-dot').count() == 3
        assert await indicator.locator('.thinking-dot').first.evaluate('e => getComputedStyle(e).animationName') == 'thinking-pulse'
        await page.emulate_media(reduced_motion='reduce')
        assert await indicator.locator('.thinking-dot').first.evaluate('e => getComputedStyle(e).animationName') == 'none'
        await page.get_by_text('Pending response complete.', exact=True).wait_for()
        await indicator.wait_for(state='hidden')
        await page.reload()
        await wait_ready(page)
        assert not await indicator.is_visible()
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await filter_conversations(page, 'thinking indicator')
        await page.get_by_role('option', name=conversation_name('thinking indicator')).click()
        await page.get_by_text('Pending response complete.', exact=True).wait_for()
        assert not await indicator.is_visible()
        await page.screenshot(path=str(state / 'thinking-selector-mobile.png'), full_page=True)
        await browser.close()


async def test_browser_stop_agent_current_and_restored_running_conversation(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        for restored in (False, True):
            title = 'stop fixture restored' if restored else 'stop fixture current'
            await page.get_by_label('Message', exact=True).fill(title)
            await page.get_by_role('button', name='Send', exact=True).click()
            await page.get_by_text('Partial reply retained', exact=True).wait_for()
            await page.get_by_role('button', name='Stop conversation', exact=True).wait_for()
            if restored:
                await page.reload()
                await wait_ready(page)
                await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
                await filter_conversations(page, title)
                await page.get_by_role('option', name=conversation_name(title)).click()
                await page.get_by_role('button', name='Stop conversation', exact=True).wait_for()
            await page.get_by_role('button', name='Stop conversation', exact=True).click()
            await page.get_by_role('button', name='Stop conversation', exact=True).wait_for(state='hidden')
            await page.locator('.thinking-indicator').wait_for(state='hidden')
            await page.get_by_text('Partial reply retained', exact=True).wait_for()
            assert await page.locator('.conversation .run-status').count() == 0
            await page.get_by_role('button', name='Run details', exact=True).click()
            await page.locator('.run-details').get_by_text('Stopped', exact=True).wait_for()
            await page.keyboard.press('Escape')
            assert await page.get_by_label('Message', exact=True).is_enabled()
            run = store.one('SELECT r.* FROM chat_runs r JOIN conversations c ON c.id=r.conversation_id WHERE c.title=?', (title,))
            assert run['status'] == 'interrupted'
            assert store.open(run['checkpoint'])['reason'] == 'stopped'
            assert await page.get_by_role('button', name='Continue saved task', exact=True).count() == 0
            await page.get_by_role('button', name='New conversation', exact=True).click()
            await page.get_by_text('Partial reply retained', exact=True).wait_for(state='hidden')
        await page.screenshot(path=str(state / 'stopped-agent-mobile.png'), full_page=True)
        await browser.close()


async def test_browser_compaction_configuration_and_context_meter_persist(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    title = 'context meter tool roundtrip'
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await open_configuration(page)
        await open_tab(page, 'Advanced')
        await page.get_by_text('Context compaction', exact=True).click()
        await page.get_by_text('Provider model API (context_window).', exact=False).wait_for()
        automatic = page.get_by_role('checkbox', name='Automatically compact context', exact=True)
        assert await automatic.get_attribute('aria-checked') == 'false'
        assert await page.get_by_label('Compact at % of usable context', exact=True).is_disabled()
        provider = page.get_by_label('Compaction provider', exact=True)
        await provider.click()
        await page.get_by_role('option', name='Local fixture', exact=True).click()
        model = page.get_by_label('Compaction model', exact=True)
        await model.fill('second-model')
        await model.press('Enter')
        await automatic.click()
        await playwright.expect(automatic).to_have_attribute('aria-checked', 'true')
        override = page.get_by_label('Context window override (tokens, optional)', exact=True)
        await override.fill('65536')
        await override.press('Tab')
        await page.get_by_text('Manual context-window override.', exact=False).wait_for()
        await page.get_by_role('button', name='Save', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        settings = store.one("SELECT compaction_provider_id,compaction_model,auto_compact_percent,context_window FROM agents WHERE id='research'")
        assert settings == {'compaction_provider_id': 'fixture', 'compaction_model': 'second-model',
                            'auto_compact_percent': 75, 'context_window': 65536}
        await page.reload()
        await wait_ready(page)
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await open_configuration(page)
        await open_tab(page, 'Advanced')
        await page.get_by_text('Manual context-window override.', exact=False).wait_for()
        assert await model.input_value() == 'second-model'
        assert await override.input_value() == '65536'
        assert await automatic.get_attribute('aria-checked') == 'true'
        await provider.click()
        await page.get_by_role('option', name='Same as conversation', exact=True).click()
        await model.wait_for(state='hidden')
        await page.get_by_role('button', name='Cancel', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await page.get_by_label('Message', exact=True).fill(title)
        await page.get_by_role('button', name='Send', exact=True).click()
        meter = page.locator('.run-details').get_by_text('Context: ~', exact=False)
        await playwright.expect(meter).not_to_be_visible()
        await page.get_by_role('button', name='Run details', exact=True).click()
        await meter.wait_for()
        assert '57,344 usable tokens' in await meter.inner_text()
        assert 'Auto-compact at 75%' in await meter.inner_text()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        run = store.one('SELECT id,status,events,checkpoint FROM chat_runs ORDER BY created DESC LIMIT 1')
        assert run['status'] == 'completed'
        assert store.open(run['checkpoint'])['context']['usable_tokens'] == 57344
        events = store.open(run['events'])
        tool_budget = next(event['budget']['context'] for event in events if event['type'] == 'tool_result')
        assert type(tool_budget['estimated_tokens']) is int and tool_budget['estimated_tokens'] > 0
        assert tool_budget['usable_tokens'] == 57344
        await page.reload()
        await wait_ready(page)
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await filter_conversations(page, title)
        await page.get_by_role('option', name=conversation_name(title)).click()
        await playwright.expect(meter).not_to_be_visible()
        await playwright.expect(page.get_by_role('button', name='Stop conversation', exact=True)).not_to_be_visible()
        await page.locator('.thinking-indicator').wait_for(state='hidden')
        assert await page.locator('.conversation .run-status').count() == 0
        await page.get_by_role('button', name='Run details', exact=True).click()
        await meter.wait_for()
        assert '57,344 usable tokens' in await meter.inner_text()
        details = page.locator('.run-details')
        await details.get_by_text(re.compile(r'Completed · [\d.]+s · [\d,]+ in / [\d,]+ out')).wait_for()
        await details.get_by_text(re.compile(r'^Model .* · [\d.]+s · [\d,]+ in / [\d,]+ out')).first.wait_for()
        await details.get_by_text(re.compile(r'^\w+ · [\d.]+s$')).first.wait_for()
        assert await page.locator('.conversation .q-expansion-item .q-icon', has_text='check_circle').count() >= 1
        assert await details.get_by_text('Previous runs', exact=True).count() == 0  # one run in this conversation
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.screenshot(path=str(state / 'compaction-context-mobile.png'), full_page=True)
        checkpoint = store.open(run['checkpoint'])
        checkpoint['context'].update(estimated_tokens='[redacted]', usable_tokens='[redacted]')
        store.execute('UPDATE chat_runs SET checkpoint=? WHERE id=?', (store.seal(checkpoint), run['id']))
        await page.reload()
        await wait_ready(page)
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await filter_conversations(page, title)
        await page.get_by_role('option', name=conversation_name(title)).click()
        await page.get_by_role('button', name='Run details', exact=True).click()
        await page.get_by_text('Context usage unavailable for this activity.', exact=True).wait_for()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        assert 'in show_context' not in (state / 'browser-server.log').read_text()
        await browser.close()


async def test_browser_failed_run_shows_its_reason_with_retry_and_settings(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill('failure fixture')
        await page.get_by_role('button', name='Send', exact=True).click()
        alert = page.locator('.messages [role=alert]')
        await alert.get_by_text('rejected authentication').wait_for()
        await page.reload()
        await wait_ready(page)
        await alert.get_by_text('rejected authentication').wait_for()
        assert 'raw-provider-body' not in await page.locator('.messages').inner_text()
        assert await page.locator('.messages').evaluate('el => el.scrollWidth <= el.clientWidth')
        # The retry replaces the card: wait for the old one to go, or "Open settings" is clicked on the dying card.
        card = await alert.element_handle()
        await alert.get_by_role('button', name='Retry').click()
        await card.wait_for_element_state('hidden')
        await alert.get_by_text('rejected authentication').wait_for()
        assert await page.locator('.messages .q-message').count() == 1  # the message was not sent again
        await alert.get_by_role('button', name='Open settings').click()
        await page.get_by_text('Model providers', exact=True).last.wait_for()
        await browser.close()


async def test_browser_message_search_shows_progress_and_clears_on_a_new_query(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill('thinking indicator searchable')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Pending response complete.', exact=True).wait_for()
        await page.get_by_role('button', name='Run details', exact=True).click()
        await page.get_by_role('button', name='Search messages').click()
        dialog = page.locator('.q-dialog')
        await dialog.get_by_label('Search messages').fill('searchable')
        await dialog.get_by_label('Search messages').press('Enter')
        await dialog.get_by_text(re.compile(r'^Searched \d+ conversations\.$')).wait_for()
        await dialog.locator('.q-item').first.wait_for()
        await dialog.get_by_label('Search messages').fill('absent phrase')
        await dialog.locator('.q-item').first.wait_for(state='hidden')
        await dialog.get_by_role('button', name='Search', exact=True).click()
        await dialog.get_by_text('No matches.', exact=True).wait_for()
        await browser.close()


async def test_browser_independent_conversations_interrupt_and_logout(browser_app):
    import asyncio
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        async def send(text):
            await page.get_by_label('Message', exact=True).fill(text)
            await page.get_by_role('button', name='Send', exact=True).click()
        async def choose(title):
            # A marker-driven option refresh can re-render the open popup between mousedown and mouseup under load,
            # which silently drops the click; retry the selection instead of waiting out the whole timeout.
            for attempt in range(3):
                await filter_conversations(page, title)
                await page.get_by_role('option', name=conversation_name(title)).click()
                try:
                    await page.locator(f'.conversation[data-operation-id="{run(title)["id"]}"]').wait_for(timeout=8000)
                    return
                except playwright.TimeoutError:
                    if attempt == 2:
                        raise
        async def conversation_options():
            await filter_conversations(page, '')
            await playwright.expect(page.get_by_role('option')).to_have_count(2)
            await page.get_by_role('option', name=conversation_name('stop fixture first independent conversation')).wait_for()
            await page.get_by_role('option', name=conversation_name('stop fixture second independent conversation')).wait_for()
            labels = await page.get_by_role('option').locator('.q-item__label').all_text_contents()
            await page.keyboard.press('Escape')
            return labels
        def run(title):
            return store.one('SELECT r.* FROM chat_runs r JOIN conversations c ON c.id=r.conversation_id '
                             'WHERE c.title=? ORDER BY r.created DESC LIMIT 1', (title,))

        await send('stop fixture first independent conversation')
        await page.get_by_text('Partial reply retained', exact=True).wait_for()
        await page.get_by_label('Message', exact=True).fill('Keep this first conversation draft')
        await page.get_by_role('button', name='New conversation', exact=True).click()
        await page.get_by_text('Partial reply retained', exact=True).wait_for(state='hidden')
        await send('stop fixture second independent conversation')
        await page.get_by_text('Partial reply retained', exact=True).wait_for()
        assert run('stop fixture first independent conversation')['status'] == 'running'
        assert run('stop fixture second independent conversation')['status'] == 'running'
        await choose('stop fixture first independent conversation')
        await playwright.expect(page.get_by_label('Message', exact=True)).to_have_value('Keep this first conversation draft')
        await playwright.expect(page.get_by_role('button', name='Send', exact=True)).to_be_visible()
        await playwright.expect(page.get_by_role('button', name='Stop conversation', exact=True)).not_to_be_visible()
        options_before_stop = await conversation_options()
        await page.get_by_label('Message', exact=True).fill('')
        await playwright.expect(page.get_by_role('button', name='Stop conversation', exact=True)).to_be_visible()
        await playwright.expect(page.get_by_role('button', name='Send', exact=True)).not_to_be_visible()
        await page.get_by_role('button', name='Stop conversation', exact=True).click()
        await playwright.expect(page.get_by_role('button', name='Stop conversation', exact=True)).not_to_be_visible()
        await page.locator('.thinking-indicator').wait_for(state='hidden')
        assert run('stop fixture second independent conversation')['status'] == 'running'
        assert sorted(await conversation_options()) == sorted(options_before_stop)
        await choose('stop fixture second independent conversation')
        await send('Inspect resources after interrupting this conversation')
        await page.locator('.queued-message').get_by_role('button', name='Send now', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        assert run('stop fixture first independent conversation')['status'] == 'interrupted'
        assert run('stop fixture second independent conversation')['status'] == 'completed'

        await page.get_by_role('button', name='New conversation', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for(state='hidden')
        await send('background fixture survives logout')
        await page.get_by_text('Background work accepted.', exact=True).wait_for()
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Sign out', exact=True).click()
        await page.get_by_role('button', name='Sign in', exact=True).wait_for()
        for _ in range(100):
            if run('background fixture survives logout')['status'] == 'completed':
                break
            await asyncio.sleep(.1)
        assert run('background fixture survives logout')['status'] == 'completed'
        await login(page, url)
        await choose('background fixture survives logout')
        await page.get_by_text('Background work accepted. Background work completed.', exact=True).wait_for()
        await page.screenshot(path=str(state / 'independent-conversations-desktop.png'), full_page=True)
        await page.set_viewport_size({'width': 390, 'height': 844})
        await page.locator('.q-drawer--mobile').wait_for(state='attached')
        await page.get_by_label('Search agents and domains', exact=True).wait_for(state='hidden')
        await page.locator('.agent-details').get_by_role('button', name='Configure', exact=True).wait_for(state='hidden')
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.screenshot(path=str(state / 'independent-conversations-mobile.png'), full_page=True)
        await browser.close()


async def test_browser_large_running_history_keeps_socket_and_transcript_nodes(browser_app):
    import asyncio
    from dirigentenstab.limits import APP_ROOT_AGENT
    from dirigentenstab.store import Store
    from scripts.browser_fixture import HUMAN_ID

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    history = []
    for index in range(150):
        history.extend([
            {'kind': 'request', 'parts': [{'part_kind': 'user-prompt', 'content': f'Previous request {index}'}]},
            {'kind': 'response', 'parts': [{'part_kind': 'text', 'content': f'Previous answer {index}'}],
             'provider_details': {'fixture_padding': 'x' * 120_000}},
        ])
    store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                  ('large-history', APP_ROOT_AGENT, HUMAN_ID, 'Large history fixture', time.time(), store.seal(history)))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True)
        await login(page, url)
        await filter_conversations(page, 'Large history fixture')
        await page.get_by_role('option', name=conversation_name('Large history fixture')).click()
        await page.get_by_text('Previous answer 149', exact=True).wait_for()
        await page.evaluate("window.socketFailures = []; window.socket.on('disconnect', reason => socketFailures.push(reason))")
        await asyncio.sleep(6)
        assert await page.evaluate('window.socket.connected && socketFailures.length === 0')
        await page.get_by_label('Message', exact=True).fill('heartbeat fixture')
        await page.get_by_role('button', name='Send', exact=True).click()
        # The 18 MB encrypted history is decrypted, validated and resealed several times before the first token (~10 s idle, far more with 4 workers).
        await page.get_by_text('Heartbeat 0.', exact=False).wait_for(timeout=90000)
        await page.evaluate("window.retainedMessage = document.querySelector('.q-message')")
        await asyncio.sleep(3)
        assert await page.evaluate('window.retainedMessage.isConnected')
        # Reopening an active conversation must use the same incremental refresh path.
        await page.reload()
        await wait_ready(page)
        await filter_conversations(page, 'Large history fixture')
        await page.get_by_role('option', name=conversation_name('Large history fixture')).click()
        await page.get_by_text('Heartbeat 0.', exact=False).wait_for()
        await page.evaluate("window.retainedMessage = document.querySelector('.q-message'); window.socketFailures = []; window.socket.on('disconnect', reason => socketFailures.push(reason))")
        await asyncio.sleep(3)
        assert await page.evaluate('window.socket.connected && socketFailures.length === 0 && retainedMessage.isConnected')
        await page.get_by_text('Streaming complete.', exact=False).wait_for(timeout=60000)
        assert await page.evaluate('window.socket.connected && socketFailures.length === 0 && retainedMessage.isConnected')
        assert await page.get_by_text('Previous answer 149', exact=True).count() == 1
        await browser.close()


@pytest.mark.parametrize('width', [390, 1440])
async def test_escalation_requests_review_approve_dismiss_and_inheritance(browser_app, width):
    from dirigentenstab.limits import APP_ROOT_AGENT
    from dirigentenstab.store import Store

    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': 844})
        page = await context.new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        requests = page.get_by_role('button', name='Escalation requests: 0 pending', exact=True)
        await requests.wait_for()
        assert await requests.evaluate("el => getComputedStyle(el).animationName") == 'none'
        assert await requests.evaluate("el => getComputedStyle(el).color") == 'rgb(120, 113, 108)'
        await page.get_by_label('Message', exact=True).fill('escalation fixture')
        await page.get_by_role('button', name='Send', exact=True).click()
        pending = page.get_by_role('button', name='Escalation requests: 1 pending', exact=True)
        await pending.wait_for()
        assert not (state / 'escalation-executed.json').exists()
        assert await pending.evaluate("el => getComputedStyle(el).animationName") == 'escalation-pulse'
        await page.emulate_media(reduced_motion='reduce')
        assert await pending.evaluate("el => getComputedStyle(el).animationName") == 'none'
        await pending.click()
        request_list = page.get_by_role('dialog')
        summary = request_list.locator('.escalation-summary').first
        await summary.wait_for()
        assert await request_list.get_by_role('button', name='Approve', exact=True).count() == 0
        assert await request_list.get_by_role('button', name='Dismiss', exact=True).count() == 0
        assert await request_list.get_by_text('updateVirtualMachine', exact=True).count() == 0
        summary = request_list.locator('.escalation-summary').first
        lines = summary.locator('.truncate')
        assert await lines.count() == 2
        assert await lines.evaluate_all("els => els.every(el => getComputedStyle(el).whiteSpace === 'nowrap' && getComputedStyle(el).textOverflow === 'ellipsis' && el.scrollWidth > el.clientWidth)")
        assert await lines.first.evaluate("el => Number(getComputedStyle(el).fontWeight) >= 700")
        assert await lines.evaluate_all("els => parseFloat(getComputedStyle(els[0]).fontSize) > parseFloat(getComputedStyle(els[1]).fontSize)")
        await summary.focus()
        await summary.press('Enter')
        dialog = page.get_by_role('dialog').last
        await dialog.get_by_text('Goal: Rename the research VM so the owner can identify the production analysis workspace', exact=True).wait_for()
        await dialog.get_by_text('Permission needed: My current CloudStack account cannot update this VM because its native role does not allow updateVirtualMachine', exact=True).wait_for()
        await dialog.get_by_text('updateVirtualMachine', exact=True).wait_for()
        assert await dialog.get_by_text('Goal: Rename the research VM so the owner can identify the production analysis workspace', exact=True).evaluate(
            "el => getComputedStyle(el).whiteSpace === 'pre-wrap'")
        assert json.loads(await dialog.locator('.font-mono.text-xs').text_content()) == {
            'id': '00000000-0000-0000-0000-000000000004', 'name': 'Research revised'}
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.screenshot(path=str(state / 'escalation-pending-mobile.png'), full_page=True, animations='disabled')
        await page.get_by_role('button', name='Approve', exact=True).click()
        await dialog.get_by_text('Approved', exact=True).wait_for()
        executed = json.loads((state / 'escalation-executed.json').read_text())
        assert executed == {'command': 'updateVirtualMachine', 'params': {
            'id': '00000000-0000-0000-0000-000000000004', 'name': 'Research revised'}}
        await dialog.get_by_role('button', name='Back to requests', exact=True).click()
        await playwright.expect(request_list.locator('.escalation-summary').first).to_contain_text('Approved')
        await page.get_by_role('button', name='Close', exact=True).click()
        await page.get_by_text('Escalation result available.', exact=True).wait_for()
        await page.reload()
        await wait_ready(page)
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await page.get_by_text('Escalation result available.', exact=True).wait_for()
        await page.get_by_role('button', name='New conversation', exact=True).click()
        await page.get_by_label('Message', exact=True).fill('escalation fixture')
        await page.get_by_role('button', name='Send', exact=True).click()
        await pending.wait_for()
        await pending.click()
        summary = page.get_by_role('dialog').locator('.escalation-summary').first
        await summary.focus()
        await summary.press('Space')
        dialog = page.get_by_role('dialog').last
        await dialog.get_by_role('button', name='Dismiss', exact=True).click()
        await dialog.get_by_text('Dismissed', exact=True).wait_for()
        await dialog.get_by_role('button', name='Back to requests', exact=True).click()
        await playwright.expect(page.get_by_role('dialog').locator('.escalation-summary').first).to_contain_text('Dismissed')
        await page.get_by_role('button', name='Close', exact=True).click()
        await page.get_by_text('Escalation declined', exact=True).wait_for()
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        declined = store.one("SELECT * FROM escalation_requests WHERE status='deferred'")
        assert not declined['delivery_run_id']
        store.execute('UPDATE agents SET escalation_requests_enabled=0 WHERE id=?', (APP_ROOT_AGENT,))
        await open_configuration(page)
        await open_tab(page, 'Access')
        toggle = page.get_by_role('checkbox', name='Request permission escalation', exact=True)
        await playwright.expect(toggle).to_be_disabled()
        await playwright.expect(toggle).not_to_be_checked()
        assert store.one("SELECT escalation_requests_enabled FROM agents WHERE id='research'")['escalation_requests_enabled'] == 1
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.screenshot(path=str(state / 'escalation-mobile.png'), full_page=True, animations='disabled')
        await browser.close()


@pytest.mark.parametrize('width,drawer_open', [(1440, True), (390, False)])
async def test_selecting_agent_closes_drawer_only_on_narrow_widths(browser_app, width, drawer_open):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': 844})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await page.wait_for_timeout(500)
        assert await page.get_by_label('Search agents and domains', exact=True).is_visible() == drawer_open
        await browser.close()


async def test_configure_prefills_empty_model_from_provider_default(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    Store(str(state / 'browser.db'), str(state / 'master')).execute("UPDATE agents SET model='' WHERE id='research'")
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await open_configuration(page)
        await playwright.expect(page.get_by_label('Model ID', exact=True)).to_have_value('fixture-model')
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_sidebar_hierarchy_selector_and_vm_terminal_pane(browser_app, width, height):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)

        # Open drawer if search/hierarchy is hidden
        await open_sidebar(page)
        search = page.get_by_label('Search agents and domains', exact=True)

        # The view tabs are there, with Agents alone by default
        await sidebar_restored(page)
        await expect_views(page, 'Agents')

        # Check alias switch is initially hidden
        alias_switch = page.locator('.q-drawer .sidebar-show-aliases')
        assert not await alias_switch.is_visible()

        # Add "VMs" (both Agents and VMs shown)
        await view_tab(page, 'VMs').click()
        await expect_views(page, 'Agents', 'VMs')

        # Alias toggle is now visible
        await alias_switch.wait_for()

        # Under Research Admin, research-vm should be visible
        vm_node = page.locator('.q-drawer').get_by_text('research-vm', exact=True)
        await vm_node.wait_for()

        # Toggle Show aliases on: VM label changes to displayname
        await alias_switch.click()
        alias_node = page.locator('.q-drawer').get_by_text('Research Worker', exact=True)
        await alias_node.wait_for()
        assert not await vm_node.is_visible()

        # Toggle Show aliases off: reverts to name
        await alias_switch.click()
        await vm_node.wait_for()
        assert not await alias_node.is_visible()

        # Switch to "VMs" only mode by deselecting Agents
        await view_tab(page, 'Agents').click()
        await expect_views(page, 'VMs')

        # In VMs mode, research-vm is still visible and alias switch remains visible
        await vm_node.wait_for()
        assert await alias_switch.is_visible()

        # Enforce at least one selected: try deselecting VMs (the last selected item)
        await view_tab(page, 'VMs').click()
        await page.wait_for_timeout(300)
        await expect_views(page, 'VMs')

        # VMs remains selected, research-vm still visible
        await vm_node.wait_for()

        # The selected view and aliases survive a full page reload.
        await alias_switch.click()
        await alias_node.wait_for()
        await page.reload()
        await sidebar_restored(page)
        await page.get_by_role('button', name='Agent details', exact=True).wait_for()
        await open_sidebar(page)
        await alias_node.wait_for()
        await playwright.expect(alias_switch).to_have_attribute('aria-checked', 'true')
        await expect_views(page, 'VMs')
        await alias_switch.click()
        await vm_node.wait_for()

        await page.reload()
        await sidebar_restored(page)
        await page.get_by_role('button', name='Agent details', exact=True).wait_for()
        await open_sidebar(page)
        await vm_node.wait_for()
        await playwright.expect(alias_switch).to_have_attribute('aria-checked', 'false')
        # Persist Agents alone, then both views, while retaining aliases off.
        for option, expected in [('Agents', ('Agents', 'VMs')), ('VMs', ('Agents',)),
                                 ('VMs', ('Agents', 'VMs'))]:
            await view_tab(page, option).click()
            await page.wait_for_function(
                'expected => JSON.stringify(JSON.parse(localStorage.getItem("dirigentenstab.sidebar.'
                '00000000-0000-0000-0000-000000000003")).view.sort()) === JSON.stringify(expected.sort())',
                arg=list(expected))
            await page.reload()
            await sidebar_restored(page)
            await page.get_by_role('button', name='Agent details', exact=True).wait_for()
            await open_sidebar(page)
            await expect_views(page, *expected)
            if expected == ('Agents',):
                await playwright.expect(alias_switch).not_to_be_visible()
            else:
                await playwright.expect(alias_switch).to_have_attribute('aria-checked', 'false')
        await vm_node.wait_for()

        # Click the VM node to open terminal pane
        await vm_node.click()

        # Terminal pane should be visible
        terminal_pane = page.locator('.terminal-pane')
        await terminal_pane.wait_for()

        # Terminal status should indicate connection attempt / status
        status = page.locator('.terminal-pane [role="status"]').filter(visible=True)
        await status.wait_for()

        # Terminal controls visible
        await page.locator('.terminal-pane').get_by_role('button', name='Reconnect', exact=True).wait_for()
        await page.locator('.terminal-pane').get_by_role('button', name='Disconnect', exact=True).wait_for()

        # With the keyboard open (smaller visualViewport) the xterm container fits above it and refits.
        rows = 'document.querySelectorAll(".terminal-container .xterm-rows > div").length'
        await page.wait_for_function(f'{rows} > 0')
        full_rows = await page.evaluate(rows)
        await page.evaluate('''() => {
            Object.defineProperty(visualViewport,'height',{configurable:true,get:()=>480});
            visualViewport.dispatchEvent(new Event('resize'));
        }''')
        await page.wait_for_function(f'{rows} < {full_rows}')
        small_rows = await page.evaluate(rows)
        box = await page.locator('.terminal-container').bounding_box()
        assert box and box['y'] >= 0 and box['y'] + box['height'] <= 480
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.evaluate("delete visualViewport.height;visualViewport.dispatchEvent(new Event('resize'))")
        await page.wait_for_function(f'{rows} > {small_rows}')

        frame = page.locator('iframe[title="VM console"]')
        (state / 'console-error').touch()
        await terminal_pane.get_by_role('button', name='Console', exact=True).click()
        await terminal_pane.get_by_text('Console unavailable', exact=True).wait_for()
        await terminal_pane.get_by_text('Console unavailable: Console fixture denied', exact=True).wait_for()
        (state / 'console-error').unlink()
        await terminal_pane.get_by_role('button', name='Reconnect', exact=True).click()
        await playwright.expect(frame).to_have_attribute('src', re.compile(r'^/vm-console/[^/]+/vnc.html\?'))
        embedded_url = await frame.get_attribute('src')
        response = await context.request.get(url + embedded_url)
        assert response.status == 200
        assert response.headers['x-frame-options'] == 'SAMEORIGIN'
        assert 'ticket-2' not in embedded_url
        await frame.content_frame.get_by_text('Connected through console proxy', exact=True).wait_for()
        box = await frame.bounding_box()
        assert box and box['height'] > 300 and box['width'] <= width
        await page.screenshot(path=str(state / f'console-{width}x{height}.png'), full_page=True)
        async with page.expect_popup() as popup_info:
            await terminal_pane.get_by_role('button', name='Open console in new tab', exact=True).click()
        popup = await popup_info.value
        await popup.wait_for_load_state()
        assert popup.url.startswith(url + '/vm-console/') and popup.url != url + embedded_url
        await popup.get_by_text('Connected through console proxy', exact=True).wait_for()
        await popup.close()
        await playwright.expect(frame).to_have_attribute('src', 'about:blank')

        # Disconnect invalidates a pending endpoint, including a request for the same VM.
        (state / 'console-delay').touch()
        await terminal_pane.get_by_role('button', name='Reconnect', exact=True).click()
        await terminal_pane.get_by_text('Opening console: Research Worker…', exact=True).wait_for()
        await terminal_pane.get_by_role('button', name='Disconnect', exact=True).click()
        await terminal_pane.get_by_text('Console closed', exact=True).wait_for()
        await playwright.expect(frame).to_have_attribute('src', 'about:blank')
        (state / 'console-delay').unlink()
        await terminal_pane.get_by_role('button', name='Reconnect', exact=True).click()
        await frame.content_frame.get_by_text('Connected through console proxy', exact=True).wait_for()
        reconnected_url = await frame.get_attribute('src')
        assert reconnected_url != embedded_url
        await page.wait_for_timeout(1100)
        await playwright.expect(frame).to_have_attribute('src', reconnected_url)
        # A dropped console shows Reconnect, and reconnecting uses a fresh single-use ticket.
        await (await (await frame.element_handle()).content_frame()).evaluate("ws.send('close-now')")
        await terminal_pane.get_by_text('Console disconnected', exact=True).wait_for()
        await playwright.expect(frame).to_have_attribute('src', 'about:blank')
        await terminal_pane.get_by_role('button', name='Reconnect', exact=True).click()
        await frame.content_frame.get_by_text('Connected through console proxy', exact=True).wait_for()
        assert await frame.get_attribute('src') not in (embedded_url, reconnected_url)
        assert 'reconnect=false' in await frame.get_attribute('src')
        await terminal_pane.get_by_role('button', name='SSH', exact=True).click()
        await playwright.expect(frame).to_have_attribute('src', 'about:blank')
        await playwright.expect(frame).not_to_be_visible()
        await terminal_pane.get_by_role('button', name='Console', exact=True).click()
        await frame.content_frame.get_by_text('Connected through console proxy', exact=True).wait_for()
        # Selecting an agent tears down the iframe, even without using Close.
        await ensure_navigation_open(page)
        await search.fill('Research Admin')
        await click_tree_node(page, 'Research Admin')
        if page.viewport_size['width'] < 900:
            await search.wait_for(state='hidden')
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await playwright.expect(page.locator('.q-tree')).not_to_have_attribute('aria-disabled', 'true')
        await page.get_by_label('Message', exact=True).wait_for()
        await playwright.expect(frame).to_have_attribute('src', 'about:blank')
        await playwright.expect(terminal_pane).not_to_be_visible()
        await open_sidebar(page)
        await search.fill('research-vm')
        await vm_node.click()
        await terminal_pane.wait_for()

        # Verify zero horizontal overflow on both desktop and mobile
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')

        # Reopening a VM retains SSH as the default; closing an active console tears it down.
        await page.locator('.terminal-container').wait_for()
        await playwright.expect(frame).not_to_be_visible()
        await terminal_pane.get_by_role('button', name='Console', exact=True).click()
        await frame.content_frame.get_by_text('Connected through console proxy', exact=True).wait_for()
        # Close terminal pane to return to chat
        await page.locator('.terminal-pane').get_by_role('button', name='Close terminal', exact=True).click()
        await page.get_by_label('Message', exact=True).wait_for()
        await playwright.expect(terminal_pane).not_to_be_visible()
        await playwright.expect(frame).to_have_attribute('src', 'about:blank')

        # Verify zero horizontal overflow again
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await browser.close()


@pytest.mark.parametrize('width', [390, 1440])
async def test_sidebar_skills_editor_sharing_and_revision_approval(browser_app, width):
    url, state = browser_app
    from dirigentenstab.store import Store

    store = Store(str(state / 'browser.db'), str(state / 'master'))
    existing_text = 'Existing agent-created skill instructions, loaded only when opened.'
    store.execute('INSERT INTO skills(id,creator_agent_id,name,description,text,created,updated) VALUES(?,?,?,?,?,?,?)',
                  ('existing-skill', 'research', 'Existing research skill', 'Existing skill summary',
                   store.seal(existing_text), 1, 1))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': 844})
        page = await context.new_page()
        await login(page, url)
        await open_sidebar(page)
        await sidebar_restored(page)
        async def select_views(expected):
            await open_sidebar(page)
            for option in sorted(('Agents', 'VMs', 'Skills'), key=lambda name: name not in expected):  # add first
                tab = view_tab(page, option)
                if (await tab.get_attribute('aria-pressed') == 'true') != (option in expected):
                    await tab.click()
                    await playwright.expect(tab).to_have_attribute('aria-pressed', str(option in expected).lower())
            await page.wait_for_function(
                'expected => JSON.stringify(JSON.parse(localStorage.getItem("dirigentenstab.sidebar.00000000-0000-0000-0000-000000000003"))?.view.sort()) === JSON.stringify(expected.sort())',
                arg=list(expected))

        assert existing_text not in await page.content()
        views_to_check = [['Agents', 'Skills'], ['Skills']] if width == 1440 else [
            ['Agents', 'Skills'], ['VMs', 'Skills'], ['Skills'], ['Agents', 'VMs', 'Skills']]
        for index, views in enumerate(views_to_check):
            await select_views(views)
            existing = page.locator('.q-tree').get_by_text('Existing research skill', exact=True)
            await existing.wait_for()
            await tree_settled(page)
            assert 'Research Admin' in await existing.evaluate(
                "el => el.closest('.q-tree__node').parentElement.closest('.q-tree__node').querySelector('.q-tree__node-header').innerText")
            await existing.click()
            await playwright.expect(page.get_by_label('Full text', exact=True)).to_have_value(existing_text)
            await page.get_by_role('dialog').get_by_role('button', name='Close', exact=True).click()
            await playwright.expect(page.get_by_role('dialog')).to_have_count(0)
            await ensure_navigation_open(page)
            await tree_settled(page)
            await existing.click()
            existing_text += f' Edit {index}.'
            await page.get_by_label('Full text', exact=True).fill(existing_text)
            await page.get_by_role('button', name='Save skill', exact=True).click()
            await playwright.expect(page.get_by_role('dialog')).to_have_count(0)
            assert store.open(store.one("SELECT text FROM skills WHERE id='existing-skill'")['text']) == existing_text
        await select_views(['Skills'])
        await page.screenshot(path=str(state / 'skills-hierarchy.png'), full_page=True, animations='disabled')
        await page.get_by_role('button', name='New skill', exact=True).click()
        await page.get_by_label('Skill name', exact=True).fill('GPU checklist')
        await page.get_by_label('Short description', exact=True).fill('Prepare a GPU VM')
        full_text = 'Detailed private checklist: inspect available profiles before deployment.'
        await page.get_by_label('Full text', exact=True).fill(full_text)
        await page.get_by_role('button', name='Save skill', exact=True).click()
        await playwright.expect(page.get_by_role('dialog')).to_have_count(0)
        await page.reload()
        await sidebar_restored(page)
        assert full_text not in await page.content()
        await open_sidebar(page)
        await expect_views(page, 'Skills')
        await click_tree_node(page, 'GPU checklist')
        await playwright.expect(page.get_by_label('Full text', exact=True)).to_have_value(full_text)
        sharing = page.get_by_label('Share with children', exact=True)
        await sharing.click()
        await page.get_by_role('option', name='Research Admin', exact=True).click()
        await page.keyboard.press('Escape')
        await page.get_by_role('button', name='Save skill', exact=True).click()
        await playwright.expect(page.get_by_role('dialog')).to_have_count(0)
        await ensure_navigation_open(page)
        await click_tree_node(page, 'GPU checklist')
        await playwright.expect(sharing).to_have_value('Research Admin')
        await page.get_by_role('button', name='Approve global sharing', exact=True).click()
        review = page.get_by_role('dialog').filter(has=page.get_by_role('button', name='Approve', exact=True))
        await playwright.expect(review.get_by_text(full_text, exact=True)).to_be_visible()
        await review.get_by_role('button', name='Approve', exact=True).click()
        await playwright.expect(page.get_by_role('dialog')).to_have_count(0)
        await ensure_navigation_open(page)
        await click_tree_node(page, 'GPU checklist')
        await page.get_by_text('This revision is shared globally. Editing requires approval again.', exact=True).wait_for()
        await page.get_by_label('Full text', exact=True).fill(full_text + ' Updated.')
        await page.get_by_role('button', name='Save skill', exact=True).click()
        await playwright.expect(page.get_by_role('dialog')).to_have_count(0)
        await ensure_navigation_open(page)
        await click_tree_node(page, 'GPU checklist')
        await page.get_by_role('button', name='Approve global sharing', exact=True).wait_for()
        assert await page.get_by_text('This revision is shared globally. Editing requires approval again.', exact=True).count() == 0
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.screenshot(path=str(state / 'skills-editor.png'), full_page=True, animations='disabled')
        editor = page.get_by_role('dialog')
        await editor.get_by_role('button', name='Delete', exact=True).click()
        await page.get_by_role('button', name='Cancel', exact=True).click()
        await playwright.expect(editor).to_have_count(1)
        assert store.one("SELECT 1 FROM skills WHERE name='GPU checklist'")
        await editor.get_by_role('button', name='Delete', exact=True).click()
        confirm = page.get_by_role('dialog').filter(has=page.get_by_role('button', name='Cancel', exact=True))
        await confirm.get_by_role('button', name='Delete', exact=True).click()
        await playwright.expect(page.get_by_role('dialog')).to_have_count(0)
        assert not store.one("SELECT 1 FROM skills WHERE name='GPU checklist'")
        await browser.close()


async def test_browser_chat_autoscroll_setting_persists_and_controls_tool_updates(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        message = page.get_by_label('Message', exact=True)
        await message.fill('markdown stress')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.locator('.messages table').wait_for()
        await playwright.expect(page.get_by_role('button', name='Send', exact=True)).to_be_visible()
        scroll = page.locator('.messages .q-scrollarea__container')
        await open_sidebar(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        toggle = page.get_by_role('switch', name='Chat autoscroll', exact=True)
        await playwright.expect(toggle).to_be_checked()
        await toggle.click()
        await playwright.expect(toggle).not_to_be_checked()
        await page.keyboard.press('Escape')
        await page.reload()
        await wait_ready(page)
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await page.locator('.messages table').wait_for()
        await ensure_navigation_open(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await playwright.expect(toggle).not_to_be_checked()
        await page.keyboard.press('Escape')
        await page.get_by_role('button', name='Close agent hierarchy', exact=True).click()
        await scroll.evaluate('el => el.scrollTop = 100')
        await message.fill('Inspect resources')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        assert await page.get_by_text('execute_api · Completed', exact=False).count() >= 1
        assert abs(await scroll.evaluate('el => el.scrollTop') - 100) < 5
        await open_sidebar(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await toggle.click()
        await playwright.expect(toggle).to_be_checked()
        await page.keyboard.press('Escape')
        await page.get_by_role('button', name='Close agent hierarchy', exact=True).click()
        await message.fill('Inspect resources again')
        await page.get_by_role('button', name='Send', exact=True).click()
        await playwright.expect(page.get_by_role('button', name='Send', exact=True)).to_be_visible()
        await page.wait_for_function("""() => { const el = document.querySelector('.messages .q-scrollarea__container');
            return el.scrollTop > 100 && el.scrollHeight - el.clientHeight - el.scrollTop < 5; }""")
        await browser.close()


async def test_browser_autoscroll_off_keeps_position_when_declined_notice_shifts_history(browser_app):
    url, state = browser_app
    from dirigentenstab.store import Store

    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        message = page.get_by_label('Message', exact=True)
        await message.fill('markdown stress')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.locator('.messages table').wait_for()
        await playwright.expect(page.get_by_role('button', name='Send', exact=True)).to_be_visible()
        await open_sidebar(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('switch', name='Chat autoscroll', exact=True).click()
        await page.keyboard.press('Escape')
        await page.get_by_role('button', name='Close agent hierarchy', exact=True).click()
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        conversation = store.one('SELECT * FROM conversations ORDER BY created DESC')
        run = store.one('SELECT * FROM chat_runs WHERE conversation_id=?', (conversation['id'],))
        now = int(time.time())
        store.execute('INSERT INTO escalation_requests (id,agent_id,conversation_id,run_id,call_id,human_id,command,description,'
                      "reason,params,status,created,updated) VALUES('declined-scroll','research',?,?,'none',?,'x','x','x',?,'deferred',?,?)",
                      (conversation['id'], run['id'], conversation['human_id'], store.seal({}), now, now))
        scroll = page.locator('.messages .q-scrollarea__container')
        await scroll.evaluate('el => el.scrollTop = 100')
        await page.get_by_text('Escalation declined', exact=True).wait_for()
        assert abs(await scroll.evaluate('el => el.scrollTop') - 100) < 5
        await message.fill('Inspect resources')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await page.wait_for_timeout(500)
        assert abs(await scroll.evaluate('el => el.scrollTop') - 100) < 5
        await browser.close()


async def test_browser_escalation_notice_sits_at_request_and_waiting_is_not_thinking(browser_app):
    url, state = browser_app
    from dirigentenstab.store import Store

    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        message = page.get_by_label('Message', exact=True)
        await message.fill('Inspect resources')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        conversation = store.one('SELECT * FROM conversations ORDER BY created DESC')
        run = store.one('SELECT * FROM chat_runs WHERE conversation_id=?', (conversation['id'],))
        call_id = next(e['call_id'] for e in store.open(run['events']) if e['type'] == 'tool_call')
        now = int(time.time())
        for request_id, status, call in (('approved-inline', 'approved', call_id), ('pending-inline', 'pending', 'other')):
            store.execute('INSERT INTO escalation_requests (id,agent_id,conversation_id,run_id,call_id,human_id,command,description,'
                          'reason,params,status,created,updated) VALUES(?,\'research\',?,?,?,?,\'x\',\'x\',\'x\',?,?,?,?)',
                          (request_id, conversation['id'], run['id'], call, conversation['human_id'], store.seal({}),
                           status, now, now))
        notice = page.get_by_text('Escalation approved', exact=True)
        await notice.wait_for()
        order = await page.evaluate("""() => [...document.querySelectorAll('.messages .q-expansion-item, .messages [role=status], .messages .q-message')]
            .map(el => { const copy = el.cloneNode(true); copy.querySelectorAll('.msg-actions').forEach(a => a.remove()); return copy.textContent.trim(); })""")
        assert order.index('Escalation approved') == len(order) - 2 and order[-1].endswith('The research VM is running.'), order
        store.execute("UPDATE chat_runs SET status='running' WHERE id=?", (run['id'],))
        await page.get_by_text('Waiting for your decision on an escalation request', exact=True).wait_for()
        assert await page.get_by_text('Thinking…', exact=True).count() == 0
        store.execute("UPDATE escalation_requests SET status='deferred',updated=? WHERE id='pending-inline'", (now + 1,))
        await page.get_by_text('Thinking…', exact=True).wait_for()
        await browser.close()


async def test_browser_escalation_badge_counts_pending_and_opens_conversation(browser_app):
    url, state = browser_app
    from dirigentenstab.store import Store

    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill('Inspect resources')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        conversation = store.one('SELECT * FROM conversations ORDER BY created DESC')
        run = store.one('SELECT * FROM chat_runs WHERE conversation_id=?', (conversation['id'],))
        badge = page.locator('.escalation-requests .q-badge')
        assert not await badge.is_visible()
        now = int(time.time())
        store.execute('INSERT INTO escalation_requests (id,agent_id,conversation_id,run_id,call_id,human_id,command,description,'
                      "reason,params,status,created,updated) VALUES('inbox-1','research',?,?,'other',?,'listVolumes','Inbox goal',"
                      "'Inbox reason',?,'pending',?,?)", (conversation['id'], run['id'], conversation['human_id'], store.seal({}), now - 120, now))
        await playwright.expect(badge).to_have_text('1')
        await page.goto(url)
        await wait_ready(page)
        await playwright.expect(badge).to_have_text('1')
        await page.get_by_role('button', name='Escalation requests: 1 pending', exact=True).click()
        summary = page.get_by_role('dialog').locator('.escalation-summary').first
        await playwright.expect(summary).to_contain_text('Research Admin')
        await playwright.expect(summary).to_contain_text('listVolumes')
        await playwright.expect(summary).to_contain_text('2m ago')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await summary.click()
        await page.get_by_role('button', name='Open conversation', exact=True).click()
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_reload_restores_open_agent_vm_mode_and_skill(browser_app, width, height):
    url, state = browser_app
    from dirigentenstab.store import Store

    store = Store(str(state / 'browser.db'), str(state / 'master'))
    store.execute('INSERT INTO skills(id,creator_agent_id,name,description,text,created,updated) VALUES(?,?,?,?,?,?,?)',
                  ('restore-skill', 'research', 'Restorable skill', 'Summary', store.seal('Restorable skill text'), 1, 1))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)
        heading = page.get_by_role('button', name='Agent details', exact=True)
        pane = page.locator('.terminal-pane')
        frame = page.locator('iframe[title="VM console"]')

        async def reloaded():
            await page.reload()
            await wait_ready(page)

        async def open_node(label):
            search = page.get_by_label('Search agents and domains', exact=True)
            await ensure_navigation_open(page)
            await sidebar_restored(page)
            await search.fill(label)
            await click_tree_node(page, label)

        # A non-default agent and its open conversation come back after a reload.
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill('Restored conversation')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await page.wait_for_function('location.search === "?agent=research"')
        await reloaded()
        await heading.get_by_text('Research Admin', exact=True).wait_for()
        await page.locator('.q-message').get_by_text('Restored conversation', exact=True).wait_for()

        # A bogus id falls back to the default agent without an error toast.
        await page.goto(url + '/?agent=nope')
        await heading.get_by_text('Main Agent', exact=True).wait_for()
        assert await page.locator('.q-notification').count() == 0

        # Show every sidebar view, then open the VM in SSH and Console mode.
        await page.evaluate(
            'localStorage.setItem("dirigentenstab.sidebar.00000000-0000-0000-0000-000000000003", '
            'JSON.stringify({view: ["Agents", "VMs", "Skills"], aliases: false}))')
        await reloaded()
        await open_node('research-vm')
        await pane.wait_for()
        await page.wait_for_function('/^\\?vm=[^&]+&mode=ssh$/.test(location.search)')
        vm_query = await page.evaluate('location.search')
        await reloaded()
        await pane.wait_for()
        await playwright.expect(frame).not_to_be_visible()
        await page.locator('.terminal-container').wait_for()
        await pane.get_by_role('button', name='Console', exact=True).click()
        await page.wait_for_function('location.search.endsWith("&mode=console")')
        await reloaded()
        await pane.wait_for()
        await playwright.expect(frame).to_have_attribute('src', re.compile(r'^/vm-console/'))
        assert await page.evaluate('location.search') == vm_query.replace('mode=ssh', 'mode=console')
        assert 'ticket' not in await page.evaluate('location.href')

        # An open skill editor comes back too; closing it returns the URL to the main pane target.
        await open_node('Restorable skill')
        await playwright.expect(page.get_by_label('Full text', exact=True)).to_have_value('Restorable skill text')
        await page.wait_for_function('location.search === "?skill=restore-skill"')
        await reloaded()
        await playwright.expect(page.get_by_label('Full text', exact=True)).to_have_value('Restorable skill text')
        await page.get_by_role('dialog').get_by_role('button', name='Close', exact=True).click()
        await playwright.expect(page.get_by_role('dialog')).to_have_count(0)
        await page.wait_for_function('/^\\?agent=[^&]+$/.test(location.search)')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await browser.close()


async def test_browser_platform_banner_shows_issues_when_fresh_and_unhealthy(browser_app):
    url, state = browser_app
    now = time.time()
    (state / 'platform-status.json').write_text(json.dumps({
        'version': 1, 'updated': now, 'healthy': False, 'hosts': [], 'issues': ['host kvm1 Disconnected']}))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await (await browser.new_context(ignore_https_errors=True)).new_page()
        await login(page, url)
        banner = page.locator('.whitespace-pre-line.shadow')
        await playwright.expect(banner).to_have_text('host kvm1 Disconnected')
        banner_box = await banner.bounding_box()
        new_box = await page.get_by_role('button', name='New conversation', exact=True).bounding_box()
        assert banner_box and new_box and banner_box['y'] + banner_box['height'] <= new_box['y'] + 1
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        # Many warnings on a tight mobile keyboard viewport must cap banner height and keep composer visible.
        (state / 'platform-status.json').write_text(json.dumps({
            'version': 1, 'updated': now, 'healthy': False, 'hosts': [],
            'issues': [f'host kvm{i} Disconnected with long diagnostic detail' for i in range(1, 6)]}))
        await page.set_viewport_size({'width': 390, 'height': 400})
        await playwright.expect(banner).to_contain_text('kvm5', timeout=15000)
        composer_box = await page.locator('.composer').bounding_box()
        capped_box = await banner.bounding_box()
        assert capped_box and capped_box['height'] <= 145
        assert composer_box and composer_box['y'] + composer_box['height'] <= 401
        assert await banner.evaluate('el => el.scrollHeight > el.clientHeight')
        (state / 'platform-status.json').write_text(json.dumps({'version': 1, 'updated': now - 900, 'healthy': False}))
        await playwright.expect(banner).to_have_text('Platform status unavailable', timeout=15000)
        assert await banner.evaluate('el => getComputedStyle(el).backgroundColor') != 'rgba(0, 0, 0, 0)'
        await browser.close()


async def test_browser_sidebar_tree_geometry_selection_and_overflow(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        for width, height in [(1440, 900), (390, 844)]:
            page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': height})
            await login(page, url)
            await ensure_navigation_open(page)
            tree = page.locator('.q-tree')
            for _ in range(100):
                # Find and click in one step: the server's echo of the previous expansion can rotate the arrow between a
                # count and a click. A node mid-animation can cover the arrow's hit point, so click it from the page.
                if not await tree.evaluate('''el => { const arrow = el.querySelector('.q-tree__arrow:not(.q-tree__arrow--rotate)');
                        arrow?.click(); return !!arrow; }'''):
                    break
                await tree_settled(page)
            # Icon x of every header, grouped by sibling list, with its parent's icon x.
            groups = await tree.evaluate('''el => {
                const x = node => node.querySelector(':scope > .q-tree__node-header .q-icon:not(.q-tree__arrow)').getBoundingClientRect().x;
                const siblings = list => [...list.children].filter(n => n.classList.contains('q-tree__node'));
                const out = [{parent: null, xs: siblings(el).map(x)}];
                el.querySelectorAll('.q-tree__children').forEach(c =>
                    out.push({parent: x(c.closest('.q-tree__node')), xs: siblings(c).map(x)}));
                return out;
            }''')
            assert len(groups) > 3
            for group in groups:
                assert max(group['xs']) - min(group['xs']) <= 2, group
                if group['parent'] is not None:
                    assert min(group['xs']) > group['parent'], group
            selected = tree.locator('.q-tree__node-header.q-tree__node--selected')
            await playwright.expect(selected).to_have_count(1)
            await playwright.expect(selected).to_contain_text('Main Agent')
            assert await tree.locator('.q-tree__node-header-content').first.evaluate('el => getComputedStyle(el).opacity') == '1'
            scroll = page.locator('.q-drawer .q-scrollarea__container')
            assert await scroll.evaluate('el => el.scrollWidth <= el.clientWidth')
            assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
            await page.close()
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_delete_conversation_from_run_details_menu(browser_app, width, height):
    url, state = browser_app
    from dirigentenstab.store import Store

    store = Store(str(state / 'browser.db'), str(state / 'master'))
    first, second = f'Keep conversation {width}', f'Delete conversation {width}'
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        for title in (first, second):
            await page.get_by_label('Message', exact=True).fill(title)
            await page.get_by_role('button', name='Send', exact=True).click()
            await page.locator('.q-message').get_by_text(title, exact=True).wait_for()
            await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).last.wait_for()
            if title == first:
                await page.get_by_role('button', name='New conversation', exact=True).click()
        menu_button = page.get_by_role('button', name='Run details', exact=True)
        delete = page.get_by_role('button', name='Delete conversation', exact=True)
        # An active conversation cannot be deleted.
        store.execute("UPDATE chat_runs SET status='running' WHERE conversation_id=(SELECT id FROM conversations WHERE title LIKE ?)",
                      (second + '%',))
        await page.wait_for_timeout(1500)
        await menu_button.click()
        await page.get_by_text('Stop the conversation first', exact=True).wait_for()
        await playwright.expect(delete).to_be_disabled()
        await page.keyboard.press('Escape')
        store.execute("UPDATE chat_runs SET status='completed' WHERE conversation_id=(SELECT id FROM conversations WHERE title LIKE ?)",
                      (second + '%',))
        await page.wait_for_timeout(1500)
        await menu_button.click()
        await playwright.expect(delete).to_be_enabled()
        await delete.click()
        dialog = page.get_by_role('dialog')
        await dialog.get_by_text(second, exact=False).wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await dialog.get_by_role('button', name='Delete', exact=True).click()
        await dialog.wait_for(state='hidden')
        # The other conversation is shown and the deleted one is gone from the selector and the database.
        await page.locator('.q-message').get_by_text(first, exact=True).wait_for()
        assert store.one('SELECT 1 FROM conversations WHERE title LIKE ?', (second + '%',)) is None
        await page.get_by_label('Conversation', exact=True).click()
        await page.get_by_role('option', name=conversation_name(first)).wait_for()
        assert await page.get_by_role('option', name=conversation_name(second)).count() == 0
        await page.keyboard.press('Escape')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert await page.evaluate('(() => { const m = document.querySelector(".messages"); return m.scrollWidth <= m.clientWidth; })()')
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_rename_pin_filter_search_and_recent_conversations(browser_app, width, height):
    url, state = browser_app
    first, second = f'Alpha topic {width}', f'Bravo topic {width}'
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        for title in (first, second):
            await page.get_by_label('Message', exact=True).fill(title)
            await page.get_by_role('button', name='Send', exact=True).click()
            await page.locator('.q-message').get_by_text(title, exact=True).wait_for()
            await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).last.wait_for()
            await page.get_by_role('button', name='New conversation', exact=True).click()
        # The empty conversation lists recent conversations as links, newest first; a link opens that conversation.
        links = page.get_by_role('button').filter(has_text=re.compile(r' · (now|\d+ min ago)$'))
        await links.first.wait_for()
        assert second in await links.first.inner_text()
        assert await page.evaluate('(() => { const m = document.querySelector(".messages"); return m.scrollWidth <= m.clientWidth; })()')
        await page.get_by_role('button', name=re.compile('^' + re.escape(first))).click()
        await page.locator('.q-message').get_by_text(first, exact=True).wait_for()
        # Pin the older conversation: it sorts first; the selector filters by typed text.
        menu_button = page.get_by_role('button', name='Run details', exact=True)
        await menu_button.click()
        await page.get_by_role('button', name='Pin', exact=True).click()
        selector = page.get_by_label('Conversation', exact=True)
        await selector.click()
        await page.get_by_role('option').filter(has_text='Pinned').wait_for()
        names = await page.get_by_role('option').all_inner_texts()
        assert first in names[0] and 'Pinned' in names[0] and second in names[1]
        await selector.fill('Bravo')
        await page.get_by_role('option', name=conversation_name(second)).wait_for()
        assert await page.get_by_role('option', name=conversation_name(first)).count() == 0
        await page.keyboard.press('Escape')
        # Rename.
        renamed = f'Renamed topic {width}'
        await menu_button.click()
        await page.get_by_role('button', name='Rename', exact=True).click()
        rename = page.get_by_role('dialog')
        await rename.wait_for()
        await rename.get_by_label('Title', exact=True).fill(renamed)
        await rename.get_by_role('button', name='Rename', exact=True).click()
        await selector.click()
        await page.get_by_role('option', name=conversation_name(renamed)).wait_for()
        await page.keyboard.press('Escape')
        # Search messages jumps to the matching conversation.
        await menu_button.click()
        await page.get_by_role('button', name='Search messages', exact=True).click()
        dialog = page.get_by_role('dialog')
        await dialog.wait_for()
        await dialog.get_by_label('Search messages', exact=True).fill('bravo topic')
        await dialog.get_by_role('button', name='Search', exact=True).click()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await dialog.locator('.q-item').first.click()
        await page.locator('.q-message').get_by_text(second, exact=True).wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_unread_and_blocked_markers_in_selector_and_sidebar(browser_app, width, height):
    url, state = browser_app
    from dirigentenstab.store import Store

    store = Store(str(state / 'browser.db'), str(state / 'master'))
    title = f'Marker conversation {width}'
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill(title)
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await page.get_by_role('button', name='New conversation', exact=True).click()
        selector = page.get_by_label('Conversation', exact=True)
        # The ancestor badge is visible even when its Research Admin child is collapsed.
        badge = page.locator('.q-tree__node-header').filter(
            has=page.get_by_text('Main Agent', exact=True)).locator('[role=img]:visible')
        markers = page.get_by_role('option', name=conversation_name(title)).locator('[role=img]')

        async def open_selector():
            await selector.click()
            await page.get_by_role('option', name=conversation_name(title)).wait_for()

        # An opened conversation is seen: no marker. Finished output the owner has not seen is unread.
        await open_selector()
        assert await markers.count() == 0
        await page.keyboard.press('Escape')
        store.execute('UPDATE conversation_seen SET seen=0 WHERE conversation_id=(SELECT id FROM conversations WHERE title LIKE ?)',
                      (title + '%',))
        await open_selector()
        await playwright.expect(markers).to_have_attribute('aria-label', 'Unread output')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.keyboard.press('Escape')
        await select_agent(page, 'Main Agent')
        await open_sidebar(page)
        await page.get_by_label('Search agents and domains', exact=True).fill('')
        await playwright.expect(badge).to_have_attribute('aria-label', 'Unread conversation output')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.screenshot(path=str(state / f'markers-{width}x{height}.png'), full_page=True)

        # A paused conversation shows the blocked marker until it is opened.
        store.execute("UPDATE chat_runs SET status='interrupted' WHERE conversation_id=(SELECT id FROM conversations WHERE title LIKE ?)",
                      (title + '%',))
        await playwright.expect(badge).to_have_attribute('aria-label', 'Blocked or paused conversation')
        await select_agent(page, 'Research Admin')
        await open_selector()
        await playwright.expect(markers).to_have_attribute('aria-label', 'Blocked or paused')
        await page.get_by_role('option', name=conversation_name(title)).click()
        await page.locator('.q-message').get_by_text(title, exact=True).wait_for()
        await page.get_by_role('button', name='Open agent hierarchy', exact=True).or_(
            page.get_by_role('button', name='Close agent hierarchy', exact=True)).first.wait_for()
        await playwright.expect(badge).to_have_count(0)
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_sidebar_domain_toggle_and_add_agent_entry_point(browser_app, width, height):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)
        await open_sidebar(page)
        toggle = page.locator('.q-drawer .sidebar-show-domains')
        await playwright.expect(toggle).not_to_have_class(re.compile(r'.*q-toggle--disabled.*|.*disabled.*'))
        await tree_settled(page)
        tree = page.locator('.q-drawer .q-tree')
        await page.get_by_label('Search agents and domains', exact=True).fill('Foreign')
        await playwright.expect(tree.get_by_text('Foreign Empty', exact=True)).to_have_count(0)
        await page.get_by_label('Search agents and domains', exact=True).fill('')
        await toggle.click()
        await page.get_by_label('Search agents and domains', exact=True).fill('Foreign')
        await tree.get_by_text('Foreign Empty', exact=True).wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.wait_for_function('''() => JSON.parse(localStorage.getItem(Object.keys(localStorage)
            .find(k => k.startsWith("dirigentenstab.sidebar.")))).all_domains === true''')
        await page.reload()
        await wait_ready(page)
        await open_sidebar(page)
        await page.get_by_label('Search agents and domains', exact=True).fill('Foreign')
        await tree.get_by_text('Foreign Empty', exact=True).wait_for()
        await tree.get_by_text('Foreign Empty', exact=True).click()
        dialog = page.get_by_role('dialog')
        await dialog.get_by_label('Agent name', exact=True).wait_for()
        await playwright.expect(dialog.get_by_role('button', name='Add agent here')).to_be_enabled()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert await dialog.evaluate('el => el.scrollWidth <= el.clientWidth')
        await browser.close()


async def open_advanced(page):
    await page.get_by_text('Advanced settings', exact=True).click()
    # Until it is fully open its content moves: a click meant for a button inside can miss it.
    await playwright.expect(page.locator('.q-expansion-item', has_text='Advanced settings').locator(
        '.q-expansion-item__content')).not_to_have_attribute('style', re.compile('display|height'))


async def test_browser_provider_headers_persist_stay_masked_and_can_be_removed(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)

        async def open_provider():
            await open_sidebar(page)
            await page.get_by_role('button', name='Settings', exact=True).click()
            await page.get_by_role('button', name='Model providers', exact=True).click()
            await page.get_by_label('Provider', exact=True).click()
            await page.get_by_role('option', name='Local fixture', exact=True).click()
            await playwright.expect(page.get_by_label('Name', exact=True)).to_have_value('Local fixture')
            await open_advanced(page)

        await open_provider()
        await page.get_by_role('button', name='Add header', exact=True).click()
        await page.get_by_label('Header name', exact=True).fill('x-session')
        await page.get_by_label('Header value', exact=True).fill('{{conversation_id}}')
        await page.get_by_role('button', name='Save', exact=True).first.click()
        await page.get_by_text('Provider saved.', exact=False).wait_for()
        assert store.open(store.one("SELECT extra_headers FROM providers WHERE id='fixture'")['extra_headers']) == {
            'x-session': '{{conversation_id}}'}
        await page.reload()
        await wait_ready(page)
        await open_provider()
        assert await page.get_by_label('Header name', exact=True).input_value() == 'x-session'
        value = page.get_by_label('Header value', exact=True)
        assert await value.input_value() == '' and await value.get_attribute('placeholder') == 'unchanged'
        await page.get_by_role('button', name='Save', exact=True).first.click()  # blank keeps the saved value
        await page.get_by_text('Provider saved.', exact=False).wait_for()
        assert store.open(store.one("SELECT extra_headers FROM providers WHERE id='fixture'")['extra_headers']) == {
            'x-session': '{{conversation_id}}'}
        await page.get_by_role('button', name='Remove header', exact=True).click()
        await page.get_by_role('button', name='Save', exact=True).first.click()
        for _ in range(50):
            if store.one("SELECT extra_headers FROM providers WHERE id='fixture'")['extra_headers'] is None:
                break
            await page.wait_for_timeout(100)
        assert store.one("SELECT extra_headers FROM providers WHERE id='fixture'")['extra_headers'] is None
        await browser.close()


async def test_browser_provider_form_takes_no_input_until_the_chosen_provider_is_loaded(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    for provider, address in (('alpha', 'http://alpha/v1'), ('beta', 'http://beta/v1')):
        store.execute("INSERT INTO providers(id,name,base_url,api_key,protocol,default_model,extra_headers) VALUES(?,?,?,?,'chat','m',?)",
                      (provider, provider.title(), address, store.seal(provider + '-key'), store.seal({'x-' + provider: 'v'})))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await open_sidebar(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Model providers', exact=True).click()
        dialog = page.get_by_role('dialog').first
        name, key = dialog.get_by_label('Name', exact=True), dialog.get_by_label('API key (blank keeps existing)', exact=True)
        add, save = (dialog.get_by_role('button', name=text, exact=True).first for text in ('Add header', 'Save'))

        async def choose(provider):
            await dialog.get_by_label('Provider', exact=True).click()
            await page.get_by_role('option', name=provider, exact=True).click()
            await page.get_by_role('listbox').wait_for(state='hidden')

        await open_advanced(page)
        await choose('Local fixture')
        await playwright.expect(name).to_have_value('Local fixture')
        await dialog.get_by_role('button', name='Discover models', exact=True).click()
        await dialog.get_by_text(re.compile(r'^\d+ model\(s\) discovered')).wait_for()
        await dialog.get_by_label('Discovered models', exact=True).click()
        await page.get_by_role('option').first.click()
        await page.get_by_role('listbox').wait_for(state='hidden')
        await choose('Alpha')
        await playwright.expect(name).to_have_value('Alpha')
        await playwright.expect(dialog.get_by_label('Default model / test model', exact=True)).to_have_value('m')
        (state / 'hold-identity').touch()
        await choose('Beta')
        await playwright.expect(name).not_to_be_editable()
        await choose('Alpha')
        await playwright.expect(name).to_be_editable()
        (state / 'held-identity').unlink()  # the late answer for Beta changes nothing any more
        await name.fill('Alpha renamed')
        await key.fill('typed-for-alpha')
        (state / 'hold-identity').touch()
        await choose('Beta')
        # While the check runs the form still holds the values of Alpha: nothing can be typed, added or saved.
        await save.dispatch_event('click')  # as a click that was already on its way
        await page.get_by_text('The chosen provider is not loaded', exact=False).wait_for()
        for field in (name, key, dialog.get_by_label('Header name', exact=True)):
            await playwright.expect(field).not_to_be_editable()
        for button in (add, save):
            await playwright.expect(button).to_have_js_property('inert', True)
        (state / 'held-identity').unlink()
        await playwright.expect(name).to_have_value('Beta')
        await playwright.expect(key).to_have_value('')
        await playwright.expect(dialog.get_by_label('Header name', exact=True)).to_have_count(1)
        await playwright.expect(dialog.get_by_label('Header name', exact=True)).to_have_value('x-beta')
        await add.click()
        await playwright.expect(dialog.get_by_label('Header name', exact=True)).to_have_count(2)
        await save.click()
        await dialog.get_by_text('Provider saved.', exact=False).wait_for()
        rows = {row['id']: row for row in store.all("SELECT * FROM providers WHERE id IN ('alpha','beta')")}
        assert {i: (r['name'], r['base_url'], store.open(r['api_key']), store.open(r['extra_headers'])) for i, r in rows.items()} == {
            'alpha': ('Alpha', 'http://alpha/v1', 'alpha-key', {'x-alpha': 'v'}),
            'beta': ('Beta', 'http://beta/v1', 'beta-key', {'x-beta': 'v'})}
        await browser.close()


async def test_browser_provider_form_keeps_what_is_typed_while_a_new_provider_is_saved(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await open_sidebar(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Model providers', exact=True).click()
        dialog = page.get_by_role('dialog').first
        key, save = dialog.get_by_label('API key (blank keeps existing)', exact=True), dialog.get_by_role('button', name='Save', exact=True).first
        await open_advanced(page)
        await dialog.get_by_label('Name', exact=True).fill('Gamma')
        await dialog.get_by_label('Base URL (including /v1)', exact=True).fill('http://gamma/v1')
        await key.fill('first-key')
        (state / 'hold-identity').touch()
        await save.click()
        await playwright.expect(save).to_be_disabled()
        await key.fill('second-key')
        await dialog.get_by_role('button', name='Add header', exact=True).click()
        header = dialog.get_by_label('Header value', exact=True)
        await header.wait_for()  # the server has taken the click, so it has the key typed before it, too
        (state / 'held-identity').unlink()
        await playwright.expect(dialog.get_by_label('Provider', exact=True)).to_have_value('Gamma')
        await dialog.get_by_text('Provider saved.', exact=False).wait_for()
        assert store.open(store.one("SELECT api_key FROM providers WHERE name='Gamma'")['api_key']) == 'first-key'
        await playwright.expect(key).to_have_value('second-key')
        await playwright.expect(header).to_have_attribute('placeholder', '')
        await playwright.expect(save).to_be_enabled()
        await save.click()
        await playwright.expect(key).to_have_value('')
        assert store.open(store.one("SELECT api_key FROM providers WHERE name='Gamma'")['api_key']) == 'second-key'
        await browser.close()


async def test_browser_mcp_form_takes_no_input_until_the_chosen_server_is_loaded(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    for server in ('alpha', 'beta'):
        store.execute('INSERT INTO mcp_servers(id,name,url,token) VALUES(?,?,?,?)',
                      (server, server.title(), f'https://{server}.example/mcp', store.seal(server + '-token')))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await open_configuration(page)
        await open_tab(page, 'Tools')
        await page.get_by_role('button', name='MCP tools', exact=True).click()
        name, token = (page.get_by_label(text, exact=True) for text in ('Server name', 'API key / bearer token (blank keeps existing)'))
        save = page.get_by_role('button', name='Save server settings', exact=True)

        async def choose(server):
            await page.get_by_label('MCP server', exact=True).click()
            await page.get_by_role('option', name=server, exact=True).click()
            await page.get_by_role('listbox').wait_for(state='hidden')

        await playwright.expect(name).to_have_value('Alpha')
        await page.get_by_text('2 tools available.', exact=False).wait_for()
        await name.fill('Alpha renamed')
        await token.fill('typed-for-alpha')
        (state / 'hold-identity').touch()
        await choose('Beta')
        await save.dispatch_event('click')  # as a click that was already on its way
        await page.get_by_text('The chosen server is not loaded', exact=False).wait_for()
        for field in (name, token):
            await playwright.expect(field).not_to_be_editable()
        (state / 'held-identity').unlink()
        await playwright.expect(name).to_have_value('Beta')
        await playwright.expect(token).to_have_value('')
        await page.get_by_text('2 tools available.', exact=False).wait_for()
        await save.click()
        await page.get_by_text('2 tools available.', exact=False).wait_for()
        assert {r['id']: (r['name'], r['url'], store.open(r['token'])) for r in store.all('SELECT * FROM mcp_servers')} == {
            'alpha': ('Alpha', 'https://alpha.example/mcp', 'alpha-token'), 'beta': ('Beta', 'https://beta.example/mcp', 'beta-token')}
        await browser.close()


async def hold_next_action(state, click):
    """Delay the permission check of the next user action until release_held(), and wait until it is held."""
    (state / 'hold-identity').touch()
    await click()
    for _ in range(200):
        if (state / 'held-identity').exists():
            return
        await asyncio.sleep(0.05)
    raise AssertionError('no action was held')


def release_held(state):
    (state / 'held-identity').unlink()


async def test_browser_agent_configuration_cannot_be_saved_until_the_chosen_provider_is_loaded(browser_app):
    from dirigentenstab.limits import APP_ROOT_AGENT
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    address = store.one("SELECT base_url FROM providers WHERE id='fixture'")['base_url']
    for provider, models in (('gamma', address), ('beta', address.replace('/v1', '/unauthorized'))):
        store.execute("INSERT INTO providers(id,name,base_url,api_key,protocol,default_model) VALUES(?,?,?,?,'chat',?)",
                      (provider, provider.title(), models, store.seal(''), provider + '-model'))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await open_configuration(page)
        dialog = page.get_by_role('dialog')
        provider, model = (dialog.get_by_label(text, exact=True) for text in ('Model provider', 'Model ID'))
        save = dialog.get_by_role('button', name='Save', exact=True)
        await playwright.expect(save).to_be_enabled()

        async def choose(name):
            await provider.click()
            await page.get_by_role('option', name=name, exact=True).click()

        await hold_next_action(state, lambda: choose('Gamma'))
        await save.dispatch_event('click')  # as a click that was already on its way
        await page.get_by_text('The models of the chosen provider are still loading', exact=False).wait_for()
        await playwright.expect(model).not_to_be_editable()
        await playwright.expect(save).to_have_js_property('inert', True)
        release_held(state)
        await playwright.expect(model).to_have_value('gamma-model')
        await playwright.expect(model).to_be_editable()
        await playwright.expect(save).to_be_enabled()
        await choose('Beta')  # its model list is refused: the model of the previous provider must not stay
        await playwright.expect(model).to_have_value('beta-model')
        await playwright.expect(save).to_be_enabled()
        await save.click()
        await dialog.wait_for(state='hidden')
        assert dict(store.one('SELECT provider_id,model FROM agents WHERE id=?', (APP_ROOT_AGENT,))) == {
            'provider_id': 'beta', 'model': 'beta-model'}
        await browser.close()


async def test_browser_agent_configuration_saves_what_it_held_when_save_was_clicked(browser_app):
    from dirigentenstab.limits import APP_ROOT_AGENT
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    address = store.one("SELECT base_url FROM providers WHERE id='fixture'")['base_url']
    store.execute("INSERT INTO providers(id,name,base_url,api_key,protocol,default_model) VALUES('gamma','Gamma',?,?,'chat','gamma-model')",
                  (address, store.seal('')))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await open_configuration(page)
        dialog = page.get_by_role('dialog')
        save = dialog.get_by_role('button', name='Save', exact=True)
        await playwright.expect(save).to_be_enabled()
        await hold_next_action(state, save.click)
        await dialog.get_by_label('Model provider', exact=True).click()
        await page.get_by_role('option', name='Gamma', exact=True).click()
        await playwright.expect(dialog.get_by_label('Model ID', exact=True)).to_have_value('gamma-model')
        release_held(state)
        await dialog.wait_for(state='hidden')
        assert dict(store.one('SELECT provider_id,model FROM agents WHERE id=?', (APP_ROOT_AGENT,))) == {
            'provider_id': 'fixture', 'model': 'fixture-model'}
        await browser.close()


async def test_browser_mcp_form_keeps_what_is_typed_while_server_settings_are_saved(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    store.execute('INSERT INTO mcp_servers(id,name,url,token) VALUES(?,?,?,?)',
                  ('alpha', 'Alpha', 'https://alpha.example/mcp', store.seal('alpha-token')))

    def saved():
        row = store.one("SELECT * FROM mcp_servers WHERE id='alpha'")
        return row['name'], row['url'], store.open(row['token'])

    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await open_configuration(page)
        await open_tab(page, 'Tools')
        await page.get_by_role('button', name='MCP tools', exact=True).click()
        name, address, token = (page.get_by_label(text, exact=True) for text in (
            'Server name', 'HTTPS Streamable HTTP endpoint', 'API key / bearer token (blank keeps existing)'))
        save = page.get_by_role('button', name='Save server settings', exact=True)
        await page.get_by_text('2 tools available.', exact=False).wait_for()
        await name.fill('Alpha saved')
        await hold_next_action(state, save.click)
        await name.fill('Alpha typed later')
        await address.fill('https://later.example/mcp')
        await token.fill('typed-later')
        # Once this question is open, the server has taken the click and so what was typed before it.
        await page.get_by_role('button', name='Delete server', exact=True).click()
        question = page.get_by_role('dialog').filter(has_text='Delete MCP server Alpha')
        await question.get_by_role('button', name='Cancel', exact=True).click()
        await question.wait_for(state='hidden')
        release_held(state)
        await page.get_by_text('Server saved.', exact=False).wait_for()
        assert saved() == ('Alpha saved', 'https://alpha.example/mcp', 'alpha-token')
        await playwright.expect(name).to_have_value('Alpha typed later')
        await playwright.expect(address).to_have_value('https://later.example/mcp')
        await playwright.expect(token).to_have_value('typed-later')
        await save.click()
        await playwright.expect(token).to_have_value('')
        assert saved() == ('Alpha typed later', 'https://later.example/mcp', 'typed-later')
        await browser.close()


async def test_browser_secret_actions_use_what_the_form_held_when_clicked(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))

    def saved():
        return {row['name']: store.open(row['value']) for row in store.all('SELECT * FROM secrets')}

    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await open_platform_settings(page)
        await open_tab(page, 'Secrets')
        name, value = (page.get_by_label(text, exact=True) for text in ('Secret name', 'Value (never shown again)'))

        async def type_secret(secret, text):
            await name.fill(secret)
            await name.press('Enter')
            await value.fill(text)
            await page.wait_for_timeout(500)  # nothing shows that the server has it; it is sent at once

        await type_secret('FIRST', 'first-secret-value')
        await hold_next_action(state, page.get_by_role('button', name='Set secret', exact=True).click)
        await type_secret('SECOND', 'second-secret-value')
        release_held(state)
        await page.get_by_text('Secret saved.').wait_for()
        assert saved() == {'FIRST': 'first-secret-value'}
        await playwright.expect(name).to_have_value('SECOND')
        await playwright.expect(value).to_have_value('second-secret-value')
        await page.get_by_role('button', name='Set secret', exact=True).click()
        await playwright.expect(value).to_have_value('')
        assert saved() == {'FIRST': 'first-secret-value', 'SECOND': 'second-secret-value'}

        await name.click()
        await page.get_by_role('option', name='FIRST', exact=True).click()
        await hold_next_action(state, page.get_by_role('button', name='Delete secret', exact=True).click)
        await name.click()
        await page.get_by_role('option', name='SECOND', exact=True).click()
        await value.fill('typed-during-delete')
        await page.wait_for_timeout(500)
        release_held(state)
        await page.get_by_text('Secret deleted.').wait_for()
        assert saved() == {'SECOND': 'second-secret-value'}
        await playwright.expect(name).to_have_value('SECOND')
        await playwright.expect(value).to_have_value('typed-during-delete')
        await browser.close()


async def test_browser_subgroup_form_takes_no_input_until_the_setup_file_is_loaded(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await page.get_by_role('button', name='Agent details', exact=True).click()
        await click_settled(page.locator('.agent-details').get_by_role('button', name='Create subgroup', exact=True))
        dialog = page.get_by_role('dialog')
        name, model, prompt = (dialog.get_by_label(text, exact=True) for text in (
            'Name', 'Model ID (blank inherits parent)', 'System prompt (blank inherits parent)'))
        choose, create = (dialog.get_by_role('button', name=text, exact=True) for text in ('Import from file', 'Create subgroup'))
        await choose.wait_for()
        await name.fill('Typed name')

        async def upload():
            async with page.expect_file_chooser() as chooser:
                await choose.click()
            await (await chooser.value).set_files(files=[{'name': 'setup.json', 'mimeType': 'application/json',
                'buffer': json.dumps({'format': 'dirigentenstab-agent-setup', 'version': 1, 'name': 'Imported Agent',
                                      'prompt': 'Imported prompt'}).encode()}])

        await hold_next_action(state, upload)
        for field in (name, model, prompt):
            await playwright.expect(field).not_to_be_editable()
        for button in (choose, create):
            await playwright.expect(button).to_have_js_property('inert', True)
        await create.dispatch_event('click')  # as a click that was already on its way
        await page.get_by_text('The setup file is still loading', exact=False).wait_for()
        release_held(state)
        await playwright.expect(name).to_have_value('Imported Agent')
        await playwright.expect(prompt).to_have_value('Imported prompt')
        await playwright.expect(name).to_be_editable()
        await playwright.expect(create).to_have_js_property('inert', False)
        assert not store.one("SELECT 1 FROM provisioning WHERE name IN ('Typed name','Imported Agent')")
        await browser.close()


async def test_browser_agent_mcp_export_key_is_shown_once_with_snippets_and_revocable(browser_app):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await open_configuration(page)
        await open_tab(page, 'Tools')
        await page.get_by_text('MCP export', exact=True).click()
        await page.get_by_label('Key label', exact=True).fill('laptop')
        await page.get_by_role('button', name='Create key', exact=True).click()
        snippet = page.locator('.nicegui-code').nth(1)
        await snippet.wait_for()
        assert 'claude mcp add --transport http dirigentenstab ' in await snippet.inner_text()
        token = (await page.locator('.nicegui-code').first.inner_text()).split()[0]
        assert token.startswith('dsk_') and token in await snippet.inner_text()
        await page.locator('.q-dialog__inner--animating').wait_for(state='detached')  # not while the dialog still opens
        await page.get_by_label('Harness', exact=True).click()
        await page.get_by_role('option', name='Codex (~/.codex/config.toml)').click()
        await playwright.expect(snippet).to_contain_text('[mcp_servers.dirigentenstab]')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json, text/event-stream'}
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list', 'params': {}}
        listed = await page.request.post(url + '/mcp', headers=headers, data=body, ignore_https_errors=True)
        assert listed.status == 200 and 'execute_api' in await listed.text()
        recorded = await page.request.post(url + '/mcp', headers=headers, ignore_https_errors=True, data={
            'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'platform_status', 'arguments': {}}})
        assert recorded.status == 200
        await page.get_by_role('button', name='Close', exact=True).click()
        await page.get_by_text('laptop · created').wait_for()
        await page.get_by_role('button', name='Revoke', exact=True).click()
        await page.get_by_text('laptop · created').wait_for(state='detached')
        assert (await page.request.post(url + '/mcp', headers=headers, data=body, ignore_https_errors=True)).status == 401
        await page.get_by_role('button', name='Cancel', exact=True).click()
        option = page.get_by_role('option', name=conversation_name('MCP · laptop'))

        async def open_log_option():
            # The filtered popup is not re-filtered when a poll adds the new conversation, so retype until it is listed.
            for _ in range(10):
                await filter_conversations(page, '')
                await filter_conversations(page, 'MCP')
                try:
                    await option.wait_for(timeout=3000)
                    return
                except playwright.TimeoutError:
                    continue
            await option.wait_for(timeout=3000)
        await open_log_option()
        await page.reload()
        await playwright.expect(page.get_by_label('Message', exact=True)).to_be_enabled()  # MCP logs are not the default
        await open_log_option()
        await option.click()
        message = page.get_by_label('Message', exact=True)
        await playwright.expect(message).to_be_disabled()
        await playwright.expect(message).to_have_attribute('placeholder', 'Read-only log of MCP calls')
        await playwright.expect(page.get_by_role('button', name='Send', exact=True)).to_be_disabled()
        await browser.close()



async def open_platform_settings(page):
    await open_sidebar(page)
    await click_settled(page.get_by_role('button', name='Settings', exact=True))
    await click_settled(page.get_by_role('button', name='Platform settings', exact=True))


async def choose_shell_host(page):
    await open_platform_settings(page)
    await open_tab(page, 'Shells')
    await click_settled(page.get_by_label('Agent shell host', exact=True))
    await click_settled(page.get_by_role('option', name='agent-shell-host', exact=True))
    await page.get_by_role('button', name='Save', exact=True).click()
    await page.get_by_role('dialog').wait_for(state='hidden')
    close = page.get_by_role('button', name='Close agent hierarchy', exact=True)
    if await close.is_visible():
        await close.click()


async def test_agent_shell_setup_button_becomes_rerun_with_host_and_starts_conversation(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await playwright.expect(page.get_by_label('Agent view', exact=True)).to_be_hidden()
        await open_platform_settings(page)
        await open_tab(page, 'Shells')
        button = page.get_by_role('button', name='Set up with Main Agent', exact=True)
        await button.click()
        await page.get_by_text(re.compile(r'set up the agent shell host .* agent-shell-host skill')).first.wait_for()
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Main Agent', exact=True).wait_for()
        await choose_shell_host(page)
        await open_platform_settings(page)
        await playwright.expect(button).to_be_hidden()
        await open_tab(page, 'Shells')
        rerun = page.get_by_role('button', name='Re-run setup with Main Agent', exact=True)
        await rerun.click()
        await page.get_by_text(re.compile(r're-run the agent-shell-host skill')).first.wait_for()
        await browser.close()


async def test_platform_settings_save_shell_logins_and_home_size(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await open_platform_settings(page)
        await open_tab(page, 'Shells')
        share, size = page.get_by_role('switch', name='Share harness logins across agents'), page.get_by_label('Agent shell home size (GiB)')
        await playwright.expect(share).to_be_checked()
        await playwright.expect(size).to_have_value('5')
        await share.click()
        await size.fill('8')
        await page.get_by_role('button', name='Save', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await open_platform_settings(page)
        await open_tab(page, 'Shells')
        await playwright.expect(share).not_to_be_checked()
        await playwright.expect(size).to_have_value('8')
        await size.fill('99')
        await page.get_by_role('button', name='Save', exact=True).click()
        await page.get_by_text('from 1 to 50').wait_for()
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_platform_settings_run_limit_is_saved_and_a_refused_one_opens_the_general_tab(browser_app, width, height):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': height})
        await login(page, url)
        await open_platform_settings(page)
        dialog = page.get_by_role('dialog')
        slots = dialog.get_by_label('Runs at the same time', exact=True)
        await playwright.expect(slots).to_have_value('4')
        await slots.scroll_into_view_if_needed()
        await page.screenshot(path=str(state / f'platform-general-{width}.png'), animations='disabled')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await slots.fill('')  # a number past the limits is corrected in the field itself
        await open_tab(page, 'Secrets')
        await dialog.get_by_role('button', name='Save', exact=True).click()
        await page.get_by_text('must be a whole number from 1 to 32').first.wait_for()
        await playwright.expect(dialog.get_by_role('tab', name='General', exact=True)).to_have_attribute('aria-selected', 'true')
        await slots.wait_for()
        assert not store.one("SELECT 1 FROM platform_settings WHERE name='run_slots'")
        await slots.fill('7')
        await dialog.get_by_role('button', name='Save', exact=True).click()
        await dialog.wait_for(state='hidden')
        assert store.one("SELECT value FROM platform_settings WHERE name='run_slots'")['value'] == '7'
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_agent_shell_toggle_switches_chat_and_terminal_with_key_bar(browser_app, width, height):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': height})
        await login(page, url)
        view = page.get_by_label('Agent view', exact=True)
        await playwright.expect(view).to_be_hidden()
        await choose_shell_host(page)
        await view.wait_for()
        heading = page.get_by_role('button', name='Agent details', exact=True)
        await view.get_by_text('Terminal', exact=True).click()
        pane = page.locator('.terminal-pane')
        await pane.wait_for()
        await playwright.expect(page.locator('.conversation')).to_be_hidden()
        await playwright.expect(heading).to_be_visible()
        await playwright.expect(pane.get_by_role('button', name='Connection type')).to_have_count(0)
        await pane.get_by_text('Connected: Main Agent', exact=True).wait_for()
        await page.locator('.terminal-container .xterm-rows').get_by_text('agent-shell-ready').wait_for()
        assert 'view=terminal' in page.url
        key_bar = pane.locator('.key-bar')
        ctrl = pane.get_by_role('button', name='Control', exact=True)
        if width < 900:
            await playwright.expect(key_bar).to_be_visible()
            await playwright.expect(ctrl).to_have_attribute('aria-pressed', 'false')
            await ctrl.click()
            await playwright.expect(ctrl).to_have_attribute('aria-pressed', 'true')
            await page.wait_for_timeout(500)  # slower than the double-tap window: tapping again disarms
            await ctrl.click()
            await playwright.expect(ctrl).to_have_attribute('aria-pressed', 'false')
            await ctrl.click()
            await pane.get_by_role('button', name='Slash', exact=True).click()
            await playwright.expect(ctrl).to_have_attribute('aria-pressed', 'false')
            await ctrl.dblclick()
            await playwright.expect(ctrl).to_have_attribute('data-locked', 'true')
            await pane.get_by_role('button', name='Slash', exact=True).click()
            await pane.get_by_role('button', name='Dash', exact=True).click()
            await playwright.expect(ctrl).to_have_attribute('aria-pressed', 'true')
            await ctrl.click()
            await playwright.expect(ctrl).to_have_attribute('aria-pressed', 'false')
            await playwright.expect(ctrl).to_have_attribute('data-locked', 'false')
            for name in ('Escape', 'Tab', 'Alt', 'Left arrow', 'Up arrow', 'Down arrow', 'Right arrow', 'Pipe', 'Tilde', 'Slash', 'Dash'):
                await playwright.expect(pane.get_by_role('button', name=name, exact=True)).to_be_visible()
            assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        else:
            await playwright.expect(key_bar).to_be_hidden()
        await page.reload()
        await wait_ready(page)
        await pane.get_by_text('Connected: Main Agent', exact=True).wait_for()
        await view.get_by_text('Chat', exact=True).click()
        await playwright.expect(pane).to_be_hidden()
        await playwright.expect(page.locator('.conversation')).to_be_visible()
        assert 'view=terminal' not in page.url
        await browser.close()


async def open_agent_terminal(page):
    await page.get_by_label('Agent view', exact=True).get_by_text('Terminal', exact=True).click()
    pane = page.locator('.terminal-pane')
    await pane.get_by_text('Connected: Main Agent', exact=True).wait_for()
    await page.locator('.terminal-container .xterm-rows').get_by_text('agent-shell-ready').wait_for()
    return pane


async def type_in_terminal(page, text):
    await page.locator('.terminal-container .xterm-helper-textarea').focus()
    await page.keyboard.type(text)


TERMINAL_FONT = """() => getElement(Number(document.querySelector('.terminal-container .xterm').parentElement.id.slice(1)))
    .terminal.options.fontSize"""


async def test_agent_terminal_is_taken_over_by_the_newest_view_and_reconnects_after_a_lost_connection(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        first = await context.new_page()
        await login(first, url)
        await choose_shell_host(first)
        old = await open_agent_terminal(first)
        rows = '.terminal-container .xterm-rows'

        second = await context.new_page()
        await second.goto(first.url)  # following a link to the terminal takes it over, like the toggle does
        await wait_ready(second)
        new = second.locator('.terminal-pane')
        await new.get_by_text('Connected: Main Agent', exact=True).wait_for()
        await old.get_by_text('This terminal was opened elsewhere.', exact=True).wait_for()
        await old.get_by_text('Opened elsewhere', exact=True).wait_for()
        assert 'view=terminal' not in first.url  # a later reload of the old tab does not steal the terminal back
        # The old tab never takes it back by itself, not even when its own connection to the hub comes back.
        await first.evaluate('window.socket.io.engine.close()')
        await first.wait_for_timeout(2500)
        await playwright.expect(new.get_by_text('Connected: Main Agent', exact=True)).to_be_visible()
        await playwright.expect(new.get_by_text('This terminal was opened elsewhere.', exact=True)).to_be_hidden()

        # A reload is not the user asking for it (a sleeping phone reloads when it wakes): the session stays where it is.
        await first.evaluate("history.replaceState(history.state, '', location.href + '&view=terminal')")
        await first.reload()
        await wait_ready(first)
        await old.get_by_text('This terminal was opened elsewhere.', exact=True).wait_for()
        await playwright.expect(new.get_by_text('Connected: Main Agent', exact=True)).to_be_visible()

        await old.get_by_text('Reconnect', exact=True).click()
        await old.get_by_text('Connected: Main Agent', exact=True).wait_for()
        await new.get_by_text('This terminal was opened elsewhere.', exact=True).wait_for()
        await playwright.expect(old.get_by_text('This terminal was opened elsewhere.', exact=True)).to_be_hidden()
        assert 'view=terminal' in first.url
        await second.close()

        # A lost connection to the shell host reconnects by itself.
        await type_in_terminal(first, 'fixture:drop')
        await old.get_by_text('Connection lost · reconnecting in 1 s', exact=True).wait_for()
        await old.get_by_text('Connected: Main Agent', exact=True).wait_for()
        await first.locator(rows).get_by_text('agent-shell-ready').wait_for()
        # So does a lost browser connection.
        await first.evaluate('window.socket.io.engine.close()')
        await old.get_by_text('Connection lost · reconnecting in 1 s', exact=True).wait_for()
        await old.get_by_text('Connected: Main Agent', exact=True).wait_for()
        await type_in_terminal(first, 'typed-after-reconnect')
        await first.locator(rows).get_by_text(re.compile('typed-after-reconnect')).wait_for()

        # The program ending is not a lost connection: no automatic new session.
        await type_in_terminal(first, 'fixture:exit')
        await old.get_by_text('Disconnected', exact=True).wait_for()
        await first.wait_for_timeout(2500)
        await playwright.expect(old.get_by_text('Disconnected', exact=True)).to_be_visible()
        await old.get_by_role('button', name='Reconnect', exact=True).click()
        await old.get_by_text('Connected: Main Agent', exact=True).wait_for()
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_terminal_text_size_copy_and_touch_scroll(browser_app, width, height):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height}, has_touch=True)
        await context.grant_permissions(['clipboard-read', 'clipboard-write'])
        page = await context.new_page()
        await login(page, url)
        await choose_shell_host(page)
        pane = await open_agent_terminal(page)
        rows = page.locator('.terminal-container .xterm-rows')
        assert await page.evaluate(TERMINAL_FONT) == 15
        await pane.get_by_role('button', name='Terminal text size', exact=True).click()
        await page.get_by_role('button', name='Larger terminal text', exact=True).click()
        await page.get_by_role('button', name='Larger terminal text', exact=True).click()
        assert await page.evaluate(TERMINAL_FONT) == 17
        await page.keyboard.press('Escape')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.reload()  # the size is this browser's preference
        await wait_ready(page)
        await pane.get_by_text('Connected: Main Agent', exact=True).wait_for()
        await rows.get_by_text('agent-shell-ready').wait_for()
        await page.wait_for_function(f'({TERMINAL_FONT})() === 17')

        await type_in_terminal(page, 'fixture:copy')
        for _ in range(50):
            if await page.evaluate('navigator.clipboard.readText()') == 'copied-by-zellij ü':
                break
            await page.wait_for_timeout(100)
        assert await page.evaluate('navigator.clipboard.readText()') == 'copied-by-zellij ü'

        await type_in_terminal(page, 'fixture:mouse')
        await rows.get_by_text('mouse-on').wait_for()
        await page.wait_for_function("""() => document.querySelector('.terminal-container .xterm')
            .classList.contains('enable-mouse-events')""")
        box = await page.locator('.terminal-container').bounding_box()
        x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
        cdp = await context.new_cdp_session(page)
        await cdp.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': x, 'y': y}]})
        for step in range(1, 9):
            await cdp.send('Input.dispatchTouchEvent', {'type': 'touchMove', 'touchPoints': [{'x': x, 'y': y + step * 15}]})
        await cdp.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
        await rows.get_by_text(re.compile(r'\[<64;')).first.wait_for()  # a swipe down reaches zellij as wheel up
        await browser.close()


async def test_vm_terminal_stays_a_plain_shell_in_every_tab(browser_app):
    """The lasting agent session must not change VM terminals: no command, no takeover, no agent-only browser handling."""
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        pages = []
        for _ in range(2):
            page = await context.new_page()
            if not pages:
                await login(page, url)
            await page.goto(url + '/?vm=00000000-0000-0000-0000-000000000004&mode=ssh')
            await wait_ready(page)
            await page.locator('.terminal-container .xterm-rows').get_by_text('vm-shell-ready command=None').wait_for()
            pages.append(page)
        for page in pages:
            pane = page.locator('.terminal-pane')
            await playwright.expect(pane.get_by_text('Connected: research-vm', exact=True)).to_be_visible()
            await playwright.expect(pane.get_by_text('This terminal was opened elsewhere.')).to_be_hidden()
            await playwright.expect(page.locator('.terminal-container[data-ds-agent]')).to_have_count(0)
            await type_in_terminal(page, 'still-typing')
            await page.locator('.terminal-container .xterm-rows').get_by_text(re.compile('still-typing')).wait_for()
        await browser.close()


async def test_configure_shows_shell_image_source_and_owner_edit_saves(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await open_configuration(page)
        await open_tab(page, 'Advanced')
        await page.get_by_text('Shell image', exact=True).click()
        await page.get_by_text('Default image (nothing added).', exact=True).wait_for()
        await page.get_by_label('Extra harnesses').click()
        await page.get_by_role('option', name='gemini', exact=True).click()
        await page.keyboard.press('Escape')
        await page.get_by_label('apt packages (Ubuntu, one per line)').fill('ripgrep\njq')
        await page.get_by_label('npm global packages').fill('typescript')
        await page.get_by_role('button', name='Save', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await open_configuration(page)
        await open_tab(page, 'Advanced')
        await page.get_by_text('Shell image', exact=True).click()
        await page.get_by_text('Set on this agent.', exact=True).wait_for()
        await playwright.expect(page.get_by_label('apt packages (Ubuntu, one per line)')).to_have_value('jq\nripgrep')
        await playwright.expect(page.get_by_label('npm global packages')).to_have_value('typescript')
        await browser.close()


def png(width, height):
    import struct
    import zlib

    def chunk(kind, body):
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))
    rows = b''.join(b'\x00' + b'\x20\x80\xc0' * width for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


PASTE_IMAGE_JS = """([selector, bytes, name]) => {
    const data = new DataTransfer(); data.items.add(new File([new Uint8Array(bytes)], name, {type: 'image/png'}));
    document.querySelector(selector).dispatchEvent(new ClipboardEvent('paste', {clipboardData: data, bubbles: true, cancelable: true}));
}"""


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_chat_attach_paste_remove_send_and_view_images(browser_app, width, height):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': height})
        await login(page, url)
        send = page.get_by_role('button', name='Send', exact=True)
        attach = page.get_by_role('button', name='Attach image', exact=True)
        box = await attach.bounding_box()
        assert (round(box['width']), round(box['height'])) == (44, 44)
        small = png(4, 4)
        await page.locator('.conversation input[type=file]').set_input_files(
            files=[{'name': 'one.png', 'mimeType': 'image/png', 'buffer': small}])
        chips = page.locator('.attachment')
        await chips.first.wait_for()
        await playwright.expect(send).to_be_enabled()  # an image alone is enough
        await page.get_by_role('button', name='Remove image 1', exact=True).click()
        await playwright.expect(chips).to_have_count(0)
        await playwright.expect(send).to_be_disabled()
        # Text paste is untouched; an image paste is queued, downscaled from 2000 px to 1568 px.
        await page.get_by_label('Message', exact=True).click()
        await page.evaluate(PASTE_IMAGE_JS, ['.composer textarea', list(png(2000, 1000)), 'screenshot.png'])
        await chips.first.wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert await page.evaluate('[...document.querySelectorAll(".conversation, .messages")].every(e => e.scrollWidth <= e.clientWidth)')
        await page.get_by_label('Message', exact=True).fill('What is this?')
        await send.click()
        await page.get_by_text('Image received: image/png', exact=True).wait_for()
        await playwright.expect(chips).to_have_count(0)
        thumbnail = page.locator('.chat-image').first
        await thumbnail.wait_for()
        await page.get_by_text('What is this?', exact=True).wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await thumbnail.click()
        large = page.locator('.chat-image-large').last
        await large.wait_for()
        await large.evaluate('el => el.decode()')
        assert await large.evaluate('el => el.naturalWidth') == 1568
        await page.keyboard.press('Escape')
        # The conversation survives a reload with its image.
        await page.reload()
        await wait_ready(page)
        await page.locator('.chat-image').first.wait_for()
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_agent_terminal_image_upload_and_paste_writes_file_and_pastes_path(browser_app, width, height):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': height})
        await login(page, url)
        await choose_shell_host(page)
        await page.get_by_label('Agent view', exact=True).get_by_text('Terminal', exact=True).click()
        pane = page.locator('.terminal-pane')
        await pane.get_by_text('Connected: Main Agent', exact=True).wait_for()
        await page.locator('.terminal-container .xterm-rows').get_by_text('agent-shell-ready').wait_for()
        await playwright.expect(pane.get_by_role('button', name='Upload image', exact=True)).to_be_visible()
        await pane.locator('input[type=file][accept*="image/png"]').set_input_files(
            files=[{'name': 'x.png', 'mimeType': 'image/png', 'buffer': png(4, 4)}])
        rows = page.locator('.terminal-container .xterm-rows')
        await rows.get_by_text(re.compile(r'/tmp/dirigentenstab-pastes/paste-\d{8}T\d{6}Z-[0-9a-f]{8}\.png')).wait_for()
        await pane.get_by_text(re.compile('Image uploaded')).wait_for()
        files = list((state / 'agent-pastes').iterdir())
        assert len(files) == 1 and files[0].read_bytes() == png(4, 4)
        # A pasted image file is intercepted too.
        await page.evaluate(PASTE_IMAGE_JS, ['.terminal-container .xterm-helper-textarea', list(png(8, 8)), 'image.png'])
        for _ in range(50):
            if len(list((state / 'agent-pastes').iterdir())) == 2:
                break
            await page.wait_for_timeout(100)
        assert len(list((state / 'agent-pastes').iterdir())) == 2
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await browser.close()


async def test_browser_desktop_notification_fires_on_run_completion_while_hidden(browser_app):
    url, state = browser_app
    from dirigentenstab.store import Store

    store = Store(str(state / 'browser.db'), str(state / 'master'))
    title = 'Notify conversation'
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, permissions=['notifications'])
        await context.add_init_script('''window.__notes = [];
            window.Notification = class { constructor(t, o) { this.title = t; this.o = o; window.__notes.push([t, o.body]); }
              close() {} static get permission() { return 'granted'; } static async requestPermission() { return 'granted'; } };
            Object.defineProperty(document, 'hidden', {get: () => !!window.__hidden});''')
        page = await context.new_page()
        # The page sends each run that a poll first sees finished, also while it is visible. The answer text can show
        # before that poll, and a page hidden by then rightly notifies.
        polled = asyncio.Event()
        page.on('websocket', lambda ws: ws.on('framereceived',
                                              lambda frame: re.search(r'run:[^:]+:completed', str(frame)) and polled.set()))
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill(title)
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await asyncio.wait_for(polled.wait(), 30)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('switch', name='Desktop notifications', exact=True).click()
        await page.wait_for_function('localStorage.getItem("dirigentenstab.notifications") === "1"')
        await page.keyboard.press('Escape')
        await page.evaluate('window.__hidden = true')
        await page.wait_for_timeout(1500)
        assert await page.evaluate('window.__notes.length') == 0  # existing state is not an event
        store.execute("UPDATE chat_runs SET status='failed', updated=updated+3600 WHERE conversation_id=(SELECT id FROM conversations WHERE title LIKE ?)",
                      (title + '%',))
        await page.wait_for_function('window.__notes.length === 1')
        assert (await page.evaluate('window.__notes[0]'))[0] == 'Run failed'
        await page.wait_for_function('/^\\(1\\) /.test(document.title)')
        await page.wait_for_timeout(2500)
        assert await page.evaluate('window.__notes.length') == 1


async def test_browser_hidden_tab_skips_run_progress_and_catches_up_when_visible(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True)
        await context.add_init_script('''Object.defineProperty(document, 'hidden', {get: () => !!window.__hidden});
            window.__hide = value => { window.__hidden = value; document.dispatchEvent(new Event('visibilitychange')); };
            window.__beats = () => (document.querySelector('.messages')?.innerText.match(/Heartbeat \\d+/g) || []).length;''')
        page = await context.new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill('heartbeat fixture')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.wait_for_function('window.__beats() >= 2')
        await page.evaluate('window.__hide(true)')
        await page.wait_for_timeout(2500)  # the poll under way and the first one of the hidden tab
        seen = []
        for _ in range(5):
            seen.append(await page.evaluate('window.__beats()'))
            await page.wait_for_timeout(1000)
        assert len(set(seen)) <= 2  # one more redraw at most, where 30 seconds are over
        await page.evaluate('window.__hide(false)')
        await page.wait_for_function(f'window.__beats() >= {seen[-1] + 3}', timeout=5000)


@pytest.mark.parametrize('size', [{'width': 1440, 'height': 900}, {'width': 390, 'height': 844}])
async def test_browser_push_switch_and_tapped_notification(browser_app, size):
    """The push service is a stub in the page and the fixture never sends; the service worker is the real one."""
    url, state = browser_app
    from dirigentenstab.store import Store

    store = Store(str(state / 'browser.db'), str(state / 'master'))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch(args=['--ignore-certificate-errors'])  # or no service worker registers
        context = await browser.new_context(ignore_https_errors=True, viewport=size, permissions=['notifications'])
        await context.add_init_script('''window.__asked = 0; window.__answer = 'denied'; window.__notes = [];
            window.Notification = class { constructor(title) { window.__notes.push(title); } close() {}
              static get permission() { return window.__answer; }
              static async requestPermission() { window.__asked++; return window.__answer; } };
            Object.defineProperty(document, 'hidden', {get: () => !!window.__hidden});
            const subscription = () => localStorage.getItem('stub-push') && ({endpoint: 'https://9.9.9.9/push/browser',
              toJSON() { return {endpoint: this.endpoint, keys: {
                p256dh: 'BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4',
                auth: 'BTBZMqHH6r4Tts7J_aSIgg'}} },
              async unsubscribe() { localStorage.removeItem('stub-push'); return true }});
            PushManager.prototype.getSubscription = async () => subscription() || null;
            PushManager.prototype.subscribe = async options => {
              if (!options.userVisibleOnly) throw new Error('silent push');
              localStorage.setItem('stub-push', options.applicationServerKey); return subscription() };''')
        page = await context.new_page()
        await login(page, url)
        switch = page.get_by_role('switch', name='Push notifications on this device', exact=True)

        async def open_settings():
            await open_sidebar(page)
            await click_settled(page.get_by_role('button', name='Settings', exact=True))
            await switch.wait_for()

        store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                      ('push', 'research', '00000000-0000-0000-0000-000000000003', 'Push', 1, store.seal([])))
        store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                      ('push', 'push', 'completed', 'research', 1, 1, store.seal([])))

        async def file_request(count):
            store.execute('INSERT INTO escalation_requests(id,agent_id,conversation_id,run_id,call_id,human_id,command,description,'
                          "reason,params,status,created,updated) SELECT ?,agent_id,id,id,?,human_id,'x','x','x',?,'pending',?,? "
                          "FROM conversations WHERE id='push'", (f'push-{count}', str(count), store.seal({}), count, count))
            await page.get_by_label(f'Escalation requests: {count} pending', exact=True).wait_for(state='attached')

        await open_settings()
        await playwright.expect(switch).to_have_attribute('aria-checked', 'false')
        await page.get_by_text(re.compile('iPhone and iPad: first add this page to the Home Screen')).wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.screenshot(path=str(state / f'push-switch-{size["width"]}.png'), animations='disabled')
        assert await page.evaluate('window.__asked') == 0  # only a click asks
        await click_settled(switch)
        await page.get_by_text(re.compile('Notifications for this page are blocked')).wait_for()
        await playwright.expect(switch).to_have_attribute('aria-checked', 'false')
        assert await page.evaluate('window.__asked') == 1
        assert not store.all('SELECT * FROM push_subscriptions')

        await page.evaluate("window.__answer = 'granted'")
        await switch.press('Space')  # the keyboard asks as well
        await page.wait_for_function("!!localStorage.getItem('stub-push')")
        await playwright.expect(switch).to_have_attribute('aria-checked', 'true')
        for _ in range(50):
            if row := store.one('SELECT * FROM push_subscriptions'):
                break
            await page.wait_for_timeout(100)
        assert store.open(row['sealed'])['endpoint'] == 'https://9.9.9.9/push/browser'
        assert len(await page.evaluate("localStorage.getItem('stub-push')")) == 87  # the hub's public key
        await click_settled(page.get_by_role('switch', name='Desktop notifications', exact=True))
        await page.wait_for_function("localStorage.getItem('dirigentenstab.notifications') === '1'")
        await page.evaluate('window.__hidden = true')
        await file_request(1)
        await page.wait_for_timeout(1500)
        assert await page.evaluate('window.__notes') == []  # push already told this device

        await page.reload()
        await wait_ready(page)
        await open_settings()
        await playwright.expect(switch).to_have_attribute('aria-checked', 'true')
        assert await page.evaluate('window.__asked') == 0
        await click_settled(switch)
        await page.wait_for_function("!localStorage.getItem('stub-push')")
        await playwright.expect(switch).to_have_attribute('aria-checked', 'false')
        assert not store.all('SELECT * FROM push_subscriptions')
        await page.evaluate("window.__answer = 'granted'; window.__hidden = true")
        await file_request(2)
        await page.wait_for_function("window.__notes.includes('Escalation request waiting')")  # the page tells again
        for table, column in (('escalation_requests', 'run_id'), ('chat_runs', 'id'), ('conversations', 'id')):
            store.execute(f"DELETE FROM {table} WHERE {column}='push'")

        # A delivered message shows the agent only; tapping it opens the hub for that agent's request.
        worker = context.service_workers[0]
        shown = await worker.evaluate("""async () => {
            const opened = [], notes = [];
            self.clients.openWindow = async target => { opened.push(target) };
            self.registration.showNotification = async (title, options) => { notes.push([title, options.data, options.tag]) };
            self.dispatchEvent(new PushEvent('push', {data: JSON.stringify({agent: 'Research Admin'})}));
            const event = new ExtendableEvent('notificationclick');
            event.notification = {data: 'Research Admin', close() {}};
            self.dispatchEvent(event);
            return {opened, notes}; }""")
        assert shown == {'opened': ['/?approval=Research%20Admin'],
                         'notes': [['Research Admin needs your decision', 'Research Admin', 'approval:Research Admin']]}
        await page.goto(url)
        await wait_ready(page)
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill('escalation fixture')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_role('button', name='Escalation requests: 1 pending', exact=True).wait_for()

        async def expect_request():
            dialog = page.get_by_role('dialog').last
            await dialog.get_by_text(re.compile('^Goal: Rename the research VM')).wait_for()
            await dialog.get_by_role('button', name='Approve', exact=True).wait_for()
            assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.goto(url + shown['opened'][0])
        await expect_request()
        await context.clear_cookies()  # the session ended while the phone was locked
        await page.goto(url + shown['opened'][0])
        await page.get_by_label('Username', exact=True).fill('alice')
        await page.get_by_label('Password', exact=True).fill('wrong')
        await page.get_by_role('button', name='Sign in', exact=True).click()
        await page.get_by_role('alert').wait_for()
        await page.get_by_label('Username', exact=True).fill('alice')
        await page.get_by_label('Password', exact=True).fill('browser-fixture-password')
        await page.get_by_role('button', name='Sign in', exact=True).click()
        await expect_request()
        manifest = await context.request.get(url + '/manifest.webmanifest', headers={'Cookie': ''})
        assert manifest.headers['content-type'].startswith('application/manifest+json')
        assert (await manifest.json())['display'] == 'standalone'
        await browser.close()


@pytest.mark.parametrize('size', [{'width': 1440, 'height': 900}, {'width': 390, 'height': 844}])
async def test_browser_message_actions_copy_retry_edit_and_code_copy(browser_app, size):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport=size,
                                            permissions=['clipboard-read', 'clipboard-write'])
        page = await context.new_page()
        await login(page, url)
        message = page.get_by_label('Message', exact=True)
        await message.fill('markdown stress')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.locator('.markdown table').wait_for()
        humans = page.locator('.messages .q-message-sent')
        agents = page.locator('.messages .q-message:not(.q-message-sent)')
        await playwright.expect(humans).to_have_count(1)
        await playwright.expect(page.locator('.msg-time').first).to_have_text(re.compile('just now|min ago'))
        assert await page.locator('.msg-time').first.get_attribute('title')
        # The action row lives in the same bubble (one text block) and stays compact.
        assert await page.locator('.messages .q-message').evaluate_all(
            'els => els.every(el => el.querySelectorAll(".q-message-text").length === 1)')
        assert await page.locator('.messages .msg-actions').evaluate_all('els => els.every(el => el.offsetHeight <= 22)')
        await page.wait_for_function("[...document.querySelectorAll('.msg-time')].every(el => el.textContent)")
        # Edit exists on the last human message only; Retry on the last agent reply only.
        await playwright.expect(page.get_by_role('button', name='Edit message', exact=True)).to_have_count(1)
        await playwright.expect(page.get_by_role('button', name='Retry reply', exact=True)).to_have_count(1)
        assert await page.locator('.markdown pre .code-copy').evaluate('el => getComputedStyle(el).position') == 'absolute'
        if size['width'] > 900:  # hover-capable desktop: action buttons stay hidden until hover
            await page.mouse.move(0, 0)
            assert await humans.first.get_by_role('button', name='Copy message').evaluate('el => getComputedStyle(el).opacity') == '0'
        await humans.first.hover()
        await humans.first.get_by_role('button', name='Copy message').click()
        assert await page.evaluate('navigator.clipboard.readText()') == 'markdown stress'
        await playwright.expect(humans.first.get_by_role('button', name='Copy message').locator('.q-icon')).to_have_text('check')
        await page.locator('.markdown pre').hover()
        await page.locator('.markdown pre .code-copy').click()
        assert await page.evaluate('navigator.clipboard.readText()') == await page.locator('.markdown pre code').text_content()
        await playwright.expect(page.locator('.markdown pre .code-copy .q-icon')).to_have_text('check')
        # A <pre> without <code> excludes the appended .code-copy button text ("content_copy").
        await page.evaluate("""() => {
            const p = document.createElement('pre'); p.id = 'raw-pre'; p.textContent = 'plain code';
            document.querySelector('.markdown').appendChild(p); window.dsSweep();
        }""")
        await page.locator('#raw-pre .code-copy').click()
        assert await page.evaluate('navigator.clipboard.readText()') == 'plain code'
        await agents.last.hover()
        await agents.last.get_by_role('button', name='Copy message').click()
        assert '## Infrastructure report' in await page.evaluate('navigator.clipboard.readText()')
        await page.get_by_role('button', name='Edit message', exact=True).click()
        await playwright.expect(message).to_have_value('markdown stress')
        await page.wait_for_function("Object.keys(localStorage).some(k => k.startsWith('dirigentenstab.draft.'))")
        await message.fill('')
        await page.get_by_role('button', name='Retry reply', exact=True).click()
        await playwright.expect(humans).to_have_count(2)
        await playwright.expect(agents).to_have_count(2)
        await playwright.expect(page.get_by_role('button', name='Retry reply', exact=True)).to_have_count(1)
        await playwright.expect(page.get_by_role('button', name='Edit message', exact=True)).to_have_count(1)
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert await page.locator('.messages .q-scrollarea__container').evaluate('el => el.scrollWidth <= el.clientWidth')


async def test_browser_resources_panel_persists_state_and_shows_domain_usage(browser_app):
    url, state = browser_app
    now = time.time()
    (state / 'platform-status.json').write_text(json.dumps({
        'version': 1, 'updated': now, 'healthy': True, 'hosts': [{'name': 'kvm1', 'status': 'Up', 'since': now - 7200}],
        'system_vms': [{'type': 'ConsoleProxy', 'state': 'Running'}], 'issues': [],
        'capacity': {'cpu_allocated_pct': 90, 'memory_allocated_pct': 43.1, 'local_storage_used_pct': 14.8,
                     'cpu_threshold_pct': 85, 'memory_threshold_pct': 85},
        'actions': [{'at': now - 2 * 86400, 'action': 'restart-cloudstack-agent', 'result': 'restarted'}]}))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        for width, height in [(1440, 900), (390, 844)]:
            page = await (await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})).new_page()
            await login(page, url)
            await ensure_navigation_open(page)
            panel = page.locator('[data-marker="resources_panel"], .q-expansion-item').first
            await playwright.expect(panel).to_contain_text('CPU 90% · RAM 43% · Disk 15%')
            await panel.get_by_text('Resources', exact=True).click()
            await playwright.expect(panel).to_contain_text('kvm1 Up since 2 h')
            await playwright.expect(panel).to_contain_text('kvm1 CPU 12% · memory 8.0 of 32.0 GB')
            await playwright.expect(panel).to_contain_text('restart-cloudstack-agent · 2 d ago')
            bar = panel.locator('[role="progressbar"]').first
            await playwright.expect(bar).to_have_attribute('aria-valuemin', '0')
            await playwright.expect(bar).to_have_attribute('aria-valuemax', '100')
            await playwright.expect(bar).to_have_attribute('aria-valuenow', '90')
            await select_agent(page, 'Research Admin')
            await ensure_navigation_open(page)
            await playwright.expect(panel).to_contain_text('VMs 2 of 10')
            await playwright.expect(panel).to_contain_text('vCPU 4')
            assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
            await page.reload()
            await wait_ready(page)
            await ensure_navigation_open(page)
            await playwright.expect(panel.get_by_text('kvm1 Up since', exact=False)).to_be_visible()
            await panel.get_by_text('Resources', exact=True).click()
            await page.reload()
            await wait_ready(page)
            await ensure_navigation_open(page)
            await playwright.expect(panel).to_contain_text('CPU 90% · RAM 43% · Disk 15%')
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_gpu_card_shows_slices_and_closes_a_stuck_operation(browser_app, width, height):
    url, state = browser_app
    vm, hidden = '00000000-0000-0000-0000-000000000004', '00000000-0000-0000-0000-0000000000ff'

    def gpu(address, name, managed, slices):
        return {'address': address, 'name': name, 'managed': managed, 'memory': 24576,
                'slices': [{'uuid': i, 'profile': p, 'memory': m} for i, p, m in slices]}

    def device(identifier, holder=None):
        return {'busaddress': identifier, 'gpudevicetype': 'MDEV', 'managedstate': 'Managed',
                'state': 'Allocated' if holder else 'Free', **({'virtualmachineid': holder} if holder else {})}
    status = json.dumps({
        'gpus': [gpu('0000:07:00.0', 'NVIDIA Corporation GP102GL [Tesla P40]', True,
                     [(i, 'GRID P40-8Q', 8192) for i in ('a1', 'a2', 'a3')]),
                 gpu('0000:41:00.0', 'NVIDIA Corporation GP102GL [Tesla P40]', False,
                     [('b1', 'GRID P40-12Q', 12288), ('b2', 'GRID P40-2Q', 2048)]),
                 gpu('0000:81:00.0', 'NVIDIA Corporation GP102GL [Tesla P40]', False, [])],
        'devices': [device('a1', vm), device('a2'), device('b1', hidden)], 'profiles': [],
        'pools': [{'uuid': 'a2', 'domain_id': 'main-domain', 'profile': 'nvidia-51'}],
        'operations': [{'id': 'stuck-operation', 'phase': 'preparing', 'updated': time.time() - 35 * 86400,
                        'command': 'startVirtualMachine', 'agent_id': 'research', 'vm_id': vm, 'vm_name': None}]})
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': height})
        await login(page, url)
        await ensure_navigation_open(page)
        panel = page.locator('.q-expansion-item').first
        await panel.get_by_text('Resources', exact=True).click()
        await playwright.expect(panel).to_contain_text('The GPU helper or CloudStack is not reachable.', timeout=15000)
        await playwright.expect(panel).to_contain_text('Domain Agents')  # the rest of the panel works without the helper
        (state / 'gpu-status.json').write_text(status)
        await page.reload()
        await wait_ready(page)
        await ensure_navigation_open(page)
        blocks = panel.get_by_role('group')
        await playwright.expect(blocks).to_have_count(3, timeout=15000)
        first = panel.get_by_role('group', name='Tesla P40 · 07:00.0', exact=True)
        await playwright.expect(first).to_contain_text('8.0 GB of 24.0 GB in use')
        await playwright.expect(first).to_contain_text('GRID P40-8Q · 8.0 GB · research-vm (Research Admin)')
        await playwright.expect(first).to_contain_text('GRID P40-8Q · 8.0 GB · free for Agents')
        await playwright.expect(blocks.nth(1)).to_contain_text('GRID P40-12Q · 12.0 GB · in use')
        await playwright.expect(blocks.nth(2)).to_contain_text('No slices yet')
        await playwright.expect(panel).to_contain_text('Start VM research-vm (Research Admin)')
        await playwright.expect(panel).to_contain_text('preparing for 35 d')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        overflow = "els => els.filter(el => el.scrollWidth > el.clientWidth + 1).map(el => el.innerText)"
        assert await panel.locator('div').evaluate_all(overflow) == []
        await panel.get_by_text('GPUs', exact=True).scroll_into_view_if_needed()
        await page.screenshot(path=str(state / f'gpu-card-{width}.png'))
        await blocks.last.scroll_into_view_if_needed()
        await page.screenshot(path=str(state / f'gpu-card-{width}-end.png'))
        resume = panel.get_by_role('button', name='Resume: Start VM research-vm', exact=True)
        await resume.focus()
        await page.keyboard.press('Enter')
        await page.get_by_text('Resume the saved GPU plan?', exact=True).wait_for()
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(state / f'gpu-resume-{width}.png'))
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.get_by_role('button', name='Cancel', exact=True).click()
        await playwright.expect(resume).to_be_visible()
        await panel.get_by_role('button', name='Reconcile: Start VM research-vm', exact=True).click()
        await page.get_by_text('GPU operation closed', exact=True).wait_for()
        await playwright.expect(panel).not_to_contain_text('Start VM research-vm')
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_open_resources_keep_the_hierarchy_usable(browser_app, width, height):
    url, state = browser_app
    now = time.time()
    (state / 'platform-status.json').write_text(json.dumps({
        'version': 1, 'updated': now, 'healthy': True, 'hosts': [{'name': 'kvm1', 'status': 'Up', 'since': now - 7200}],
        'system_vms': [{'type': 'ConsoleProxy', 'state': 'Running'}], 'issues': [f'Issue {i} ' + 'long text ' * 12 for i in range(5)],
        'capacity': {'cpu_allocated_pct': 90, 'memory_allocated_pct': 43.1, 'local_storage_used_pct': 14.8,
                     'cpu_threshold_pct': 85, 'memory_threshold_pct': 85}, 'actions': []}))
    (state / 'gpu-status.json').write_text(json.dumps({
        'gpus': [{'address': f'0000:{i}1:00.0', 'name': 'Tesla P40', 'managed': i == 0, 'memory': 24576, 'slices': [
            {'uuid': f'{i}-{j}', 'profile': 'GRID P40-8Q', 'memory': 8192} for j in range(3)]} for i in range(3)],
        'devices': [], 'profiles': [], 'pools': [], 'operations': [
            {'id': 'stuck', 'phase': 'preparing', 'updated': now - 35 * 86400, 'command': 'startVirtualMachine',
             'agent_id': 'research', 'vm_id': None, 'vm_name': None}]}))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height}, has_touch=width < 900,
                                            is_mobile=width < 900)
        page = await context.new_page()
        await login(page, url)
        await ensure_navigation_open(page)
        await view_tab(page, 'VMs').click()  # the taller legend of two marker sets takes height from both
        await playwright.expect(page.locator('.sidebar-legend')).to_contain_text('Stopped VM')
        panel = page.locator('.q-expansion-item').first
        await panel.get_by_text('Resources', exact=True).click()
        details = panel.get_by_role('region', name='Resource details', exact=True)
        await playwright.expect(details.get_by_role('group')).to_have_count(3, timeout=15000)
        await page.wait_for_timeout(400)  # the panel's opening animation
        await page.screenshot(path=str(state / f'resources-tree-{width}.png'))
        drawer, box = (await page.locator('.q-drawer').bounding_box()), (await panel.bounding_box())
        assert box['height'] <= drawer['height'] / 2
        tree = await page.locator('.q-drawer .q-scrollarea').first.bounding_box()
        assert tree['height'] >= 132  # three rows of the hierarchy
        region = await details.bounding_box()
        assert region['y'] + region['height'] <= box['y'] + box['height'] + 1  # scrolls inside, covers nothing below
        assert await details.evaluate('el => el.scrollHeight > el.clientHeight && el.scrollWidth <= el.clientWidth')
        for name in ('Reconcile', 'Resume'):
            button = details.get_by_role('button', name=name + ': Start VM (name hidden)', exact=True)
            await button.scroll_into_view_if_needed()
            size = await button.bounding_box()
            assert min(size['width'], size['height']) >= 44 if width < 900 else size['height'] < 32
        await page.screenshot(path=str(state / f'resources-actions-{width}.png'))
        await details.get_by_text('Tesla P40 · 21:00.0', exact=True).scroll_into_view_if_needed()
        await playwright.expect(details.get_by_text('Tesla P40 · 21:00.0', exact=True)).to_be_in_viewport()
        node = page.locator('.q-tree').get_by_text('Global Admin', exact=True)
        await playwright.expect(node).to_be_in_viewport()
        await click_tree_node(page, 'Global Admin')
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Global Admin', exact=True).wait_for()
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_quick_switcher_filters_and_navigates_to_agent_and_vm(browser_app, width, height):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': height})
        await login(page, url)
        dialog = page.locator('.q-dialog .q-card')
        search = page.get_by_label('Quick switcher', exact=True)
        opener = page.locator('.q-header').get_by_role('button', name='Quick switcher (Ctrl+K)', exact=True)
        await playwright.expect(opener).to_be_visible()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        if width > 900:
            await page.keyboard.press('Control+k')
        else:
            await opener.click()
        await search.wait_for()
        box = await dialog.bounding_box()
        assert box and box['x'] >= 0 and box['x'] + box['width'] <= width
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert await dialog.evaluate('el => el.scrollWidth <= el.clientWidth')
        await search.fill('research')
        await playwright.expect(dialog.get_by_text('Research Admin', exact=True)).to_be_visible()
        await page.keyboard.press('Escape')
        await search.wait_for(state='hidden')
        await opener.click()
        await search.fill('research admin')
        await playwright.expect(dialog.locator('.q-item--active')).to_contain_text('Research Admin')
        await page.keyboard.press('Enter')
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Research Admin', exact=True).wait_for()
        await search.wait_for(state='hidden')
        await opener.click()
        await search.wait_for()
        await playwright.expect(search).to_have_value('')
        await search.fill('research-vm')
        await playwright.expect(dialog.locator('.q-item--active')).to_contain_text('research-vm')
        await page.keyboard.press('ArrowDown')
        await page.keyboard.press('ArrowUp')
        await page.keyboard.press('Enter')
        await page.locator('.terminal-pane').wait_for()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_sidebar_remembers_expansion_sort_and_shows_status(browser_app, width, height):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)
        await open_sidebar(page)
        tree, search = page.locator('.q-drawer .q-tree'), page.get_by_label('Search agents and domains', exact=True)
        saved = '''() => JSON.parse(localStorage.getItem(Object.keys(localStorage).find(k => k.startsWith("dirigentenstab.sidebar."))) || "{}")'''
        sort = page.locator('.q-drawer').get_by_role('button', name='Sort hierarchy', exact=True)
        await playwright.expect(sort).to_be_enabled()
        await playwright.expect(page.locator('.q-drawer').get_by_text(re.compile(r'CloudStack connected · updated \d+ s ago'))).to_be_visible()
        # Expand the Main Agent node, then collapse it again: only that choice is saved.
        await tree_settled(page)
        arrow = tree.locator('.q-tree__node-header', has_text='Main Agent').locator('.q-tree__arrow').first
        await arrow.click()
        await tree.get_by_text('Research Admin', exact=True).wait_for()
        await tree_settled(page)
        await tree.locator('.q-tree__node-header', has_text='Main Agent').locator('.q-tree__arrow').first.click()
        await playwright.expect(tree.get_by_text('Research Admin', exact=True)).to_be_hidden()
        await page.wait_for_function(f'({saved})().expanded && !({saved})().expanded.includes("agent:00000000-0000-0000-0000-000000000001")')
        # Reload and search then clear: the collapsed node stays collapsed.
        await page.reload()
        await wait_ready(page)
        await open_sidebar(page)
        await tree_settled(page)
        await tree.get_by_text('Main Agent', exact=True).wait_for()
        await playwright.expect(tree.get_by_text('Research Admin', exact=True)).to_be_hidden()
        await search.fill('Research')
        await tree.get_by_text('Research Admin', exact=True).wait_for()
        await search.fill('')
        await playwright.expect(tree.get_by_text('Research Admin', exact=True)).to_be_hidden()
        # The sort choice survives a reload.
        await sort.click()
        await page.locator('.q-menu .q-item').filter(has_text='Recent activity').click()
        await page.wait_for_function(f'({saved})().sort === "Recent activity"')
        await page.reload()
        await wait_ready(page)
        await open_sidebar(page)
        await sort.click()
        await playwright.expect(page.locator('.q-menu .q-item').filter(has_text='Recent activity').locator('.q-icon')).not_to_have_class(re.compile('invisible'))
        await page.keyboard.press('Escape')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert await page.locator('.q-drawer .q-scrollarea__container').evaluate('el => el.scrollWidth <= el.clientWidth')
        await browser.close()


async def test_activity_dialog_lists_events_filters_loads_more_without_overflow(browser_app):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await login(page, url)
        await page.get_by_role('button', name='Agent details', exact=True).click()
        await page.locator('.agent-details').get_by_role('button', name='Activity', exact=True).click()
        dialog = page.locator('.q-dialog .q-card')
        await dialog.get_by_text('VM.START').first.wait_for()
        assert 40 <= await dialog.get_by_text('VM.START').count() <= 50
        await dialog.get_by_role('button', name='Load more', exact=True).click()
        await playwright.expect(dialog.get_by_text('VM.START')).not_to_have_count(50)
        assert await dialog.get_by_text('VM.START').count() > 80
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert await dialog.evaluate('el => el.scrollWidth <= el.clientWidth')
        await dialog.get_by_label('CloudStack level').click()
        await page.get_by_role('option', name='ERROR', exact=True).click()
        await playwright.expect(dialog.get_by_text('VM.START')).to_have_count(1)


CONTRAST_JS = """sel => { const lum = c => { const [r, g, b] = c.match(/[\\d.]+/g).slice(0, 3).map(Number).map(v => { v /= 255;
        return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4 }); return .2126 * r + .7152 * g + .0722 * b };
    const el = document.querySelector(sel); let bg = el;
    while (bg && (getComputedStyle(bg).backgroundColor.match(/[\\d.]+/g) || [0, 0, 0, 0])[3] === '0') bg = bg.parentElement;
    const [a, b] = [lum(getComputedStyle(el).color), lum(getComputedStyle(bg).backgroundColor)].sort((x, y) => y - x);
    return (a + .05) / (b + .05) }"""


async def test_browser_theme_choice_persists_and_dark_mode_is_readable(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844}, color_scheme='dark')
        await login(page, url)
        await page.get_by_label('Message', exact=True).fill('markdown stress')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.locator('.messages table').wait_for()
        body = page.locator('body')
        await playwright.expect(body).to_have_class(re.compile('body--dark'))  # System follows the browser
        await open_sidebar(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Light', exact=True).click()
        await playwright.expect(body).not_to_have_class(re.compile('body--dark'))
        await page.get_by_role('button', name='Dark', exact=True).click()
        await playwright.expect(body).to_have_class(re.compile('body--dark'))
        await page.keyboard.press('Escape')
        await page.emulate_media(color_scheme='light')
        await page.reload()
        await wait_ready(page)
        await playwright.expect(body).to_have_class(re.compile('body--dark'))  # Dark overrides the browser preference
        await page.locator('.messages table').wait_for()
        assert await page.evaluate('localStorage.getItem("dirigentenstab.theme")') == 'Dark'
        for selector in ('.q-message-text', '.q-drawer .text-stone-600', '.agent-details-toggle'):
            assert await page.evaluate(CONTRAST_JS, selector) >= 4.5, selector
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_vm_state_dot_and_usage_sparklines(browser_app, width, height):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await (await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})).new_page()
        await login(page, url)
        await page.evaluate(
            'localStorage.setItem("dirigentenstab.sidebar.00000000-0000-0000-0000-000000000003", '
            'JSON.stringify({view: ["Agents", "VMs"], aliases: false}))')
        await page.goto(url + '/?vm=00000000-0000-0000-0000-000000000004&mode=ssh')
        await wait_ready(page)
        await ensure_navigation_open(page)
        await playwright.expect(page.locator('.q-drawer [aria-label="VM Running"]').first).to_be_visible()
        if width < 900:  # Escape does not close the mobile drawer; it covers the header while open
            await page.get_by_role('button', name='Close agent hierarchy', exact=True).click()
            await page.get_by_label('Search agents and domains', exact=True).wait_for(state='hidden')
        await page.get_by_role('button', name='Agent details', exact=True).click()
        for label in ('CPU', 'Memory', 'Network'):
            await playwright.expect(page.locator(f'svg[aria-label="{label} last 6 hours"] polyline')).to_have_attribute('points', re.compile(r'^[\d.]+,[\d.]+ '))
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await browser.close()


async def test_browser_messages_queue_while_agent_works_and_send_now_interrupts(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await (await browser.new_context(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})).new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        message = page.get_by_label('Message', exact=True)
        queued = page.locator('.queued-message')
        def statuses():
            return [row['status'] for row in store.all('SELECT status FROM chat_runs ORDER BY created')]
        async def running_send(text):  # a follow-up while the agent works, once the first send has fully settled
            await page.get_by_role('button', name='Stop conversation', exact=True).wait_for()
            await send(text)
        async def send(text):  # Send is disabled while a send is still being processed
            await message.fill(text)
            await playwright.expect(page.get_by_role('button', name='Send', exact=True)).to_be_enabled()
            await message.press('Control+Enter')
        async def no_overflow():  # waits out the reflow after a viewport change
            await page.wait_for_function('''() => document.documentElement.scrollWidth <= document.documentElement.clientWidth
                && document.querySelector(".messages").scrollWidth <= document.querySelector(".messages").clientWidth
                && [...document.querySelectorAll(".queued-message")].every(el => el.scrollWidth <= el.clientWidth
                    && el.getBoundingClientRect().right <= innerWidth)''', timeout=5000)

        await send('stop fixture queue')
        await page.get_by_text('Partial reply retained', exact=True).wait_for()
        await running_send('Queued follow-up ' + 'with a very long preview ' * 20)
        await playwright.expect(queued).to_have_count(1)
        await playwright.expect(message).to_have_value('')
        await playwright.expect(page.get_by_role('button', name='Stop conversation', exact=True)).to_be_visible()
        assert statuses() == ['running']  # queued, not interrupted
        await no_overflow()
        await page.set_viewport_size({'width': 390, 'height': 844})
        await no_overflow()
        await page.emulate_media(color_scheme='dark')
        await page.screenshot(path=str(state / 'queued-message-mobile-dark.png'))
        await page.emulate_media(color_scheme='light')
        await page.set_viewport_size({'width': 1440, 'height': 900})
        await page.reload()  # the queue survives reloads
        await playwright.expect(queued).to_have_count(1)
        await queued.get_by_role('button', name='Send now', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await playwright.expect(queued).to_have_count(0)
        assert statuses() == ['interrupted', 'completed']

        await page.get_by_role('button', name='New conversation', exact=True).click()
        await send('stop fixture remove')
        await page.get_by_text('Partial reply retained', exact=True).wait_for()
        await running_send('Discard me')
        await playwright.expect(queued).to_have_count(1)
        await queued.get_by_role('button', name='Remove queued message', exact=True).click()
        await playwright.expect(queued).to_have_count(0)
        assert store.one('SELECT COUNT(*) n FROM queued_messages')['n'] == 0

        await page.get_by_role('button', name='Settings', exact=True).click()
        toggle = page.get_by_role('switch', name='Queue messages while agent works', exact=True)
        await toggle.click()
        await page.keyboard.press('Escape')
        await page.get_by_role('button', name='Stop conversation', exact=True).click()
        await page.get_by_role('button', name='New conversation', exact=True).click()
        await send('stop fixture interrupt')
        await page.get_by_text('Partial reply retained', exact=True).wait_for()
        await running_send('Interrupt immediately')  # setting off: the old interrupt-by-sending behavior
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await playwright.expect(queued).to_have_count(0)
        await page.reload()
        await page.get_by_role('button', name='Settings', exact=True).click()
        await playwright.expect(page.get_by_role('switch', name='Queue messages while agent works', exact=True)).to_have_attribute(
            'aria-checked', 'false')
        await browser.close()


async def test_browser_attach_picker_draft_debounce_and_dark_mode_fixes(browser_app):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844}, color_scheme='dark')
        await login(page, url)
        message = page.get_by_label('Message', exact=True)
        # Debounce: rapid typing does not write localStorage synchronously; it saves after ~500 ms.
        await page.evaluate('Object.keys(localStorage).filter(k => k.startsWith("dirigentenstab.draft.")).forEach(k => localStorage.removeItem(k))')
        await message.fill('Debounced draft text')
        assert await page.evaluate('Object.keys(localStorage).some(k => k.startsWith("dirigentenstab.draft."))') is False
        await page.wait_for_function('Object.keys(localStorage).some(k => k.startsWith("dirigentenstab.draft."))')
        # Clicking Attach image routes picked files through dsImages.add -> shrink() (2000 px -> 1568 px).
        async with page.expect_file_chooser() as chooser_info:
            await page.get_by_role('button', name='Attach image', exact=True).click()
        chooser = await chooser_info.value
        await chooser.set_files([{'name': 'big.png', 'mimeType': 'image/png', 'buffer': png(2000, 1000)}])
        await page.locator('.attachment').first.wait_for()
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Image received: image/png', exact=True).wait_for()
        large = page.locator('.chat-image').first
        await large.click()
        img_large = page.locator('.chat-image-large').last
        await img_large.wait_for()
        await img_large.evaluate('el => el.decode()')
        assert await img_large.evaluate('el => el.naturalWidth') == 1568
        await page.keyboard.press('Escape')
        # Sent draft is cleared from localStorage even if we already left the conversation.
        assert await page.evaluate(
            'Object.values(localStorage).every(v => !String(v).includes("Debounced draft text"))')
        # Dark mode: escalation keeps pulse animation, markdown links are light, zero horizontal overflow.
        await message.fill('escalation fixture')
        await page.get_by_role('button', name='Send', exact=True).click()
        pending = page.locator('.escalation-requests.pending')
        await pending.wait_for()
        assert await pending.evaluate('el => getComputedStyle(el).animationName') == 'escalation-pulse'
        await page.get_by_role('button', name='New conversation', exact=True).click()
        await message.fill('markdown stress')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.locator('.messages table').wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await browser.close()


async def test_browser_quick_switcher_toggles_ignores_modal_leaves_vm_and_sidebar_pinned(browser_app):
    url, _ = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        # Start a conversation with Research Admin so history_select has an option.
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill('Switchable conversation')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        # Repeated Ctrl+K toggles quick switcher open and closed.
        search = page.get_by_label('Quick switcher', exact=True)
        await page.keyboard.press('Control+k')
        await search.wait_for()
        await playwright.expect(search).to_be_focused()
        await playwright.expect(page.locator('[role="listbox"]')).to_be_visible()
        await playwright.expect(page.locator('[role="option"][aria-selected="true"]')).to_have_count(1)
        await page.keyboard.press('ArrowDown')
        await playwright.expect(page.locator('[role="option"]').nth(1)).to_have_attribute('aria-selected', 'true')
        await page.keyboard.press('Control+k')
        await search.wait_for(state='hidden')
        # Ctrl+K matches VM displayname alias ("Research Worker") and leaves VM view when selecting a conversation.
        await page.keyboard.press('Control+k')
        await search.fill('Research Worker')
        await playwright.expect(page.locator('.q-dialog .q-item--active')).to_contain_text('Research Worker (research-vm)')
        await page.keyboard.press('Enter')
        await page.locator('.terminal-pane').wait_for()
        await search.wait_for(state='hidden')  # still fading out: the next fill would type into the closing dialog
        # Desktop pinned sidebar stays open when opening VM and when clicking a domain; domain reopens on second click.
        await playwright.expect(page.get_by_label('Search agents and domains', exact=True)).to_be_visible()
        await page.keyboard.press('Control+k')
        await search.fill('Switchable conversation')
        await page.keyboard.press('Enter')
        await page.locator('.terminal-pane').wait_for(state='hidden')
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        # Open a domain dialog on desktop: sidebar stays pinned open, Ctrl+K is ignored while modal open, and re-clicking reopens it.
        toggle = page.locator('.q-drawer .sidebar-show-domains')
        await toggle.click()
        await page.get_by_label('Search agents and domains', exact=True).fill('Foreign')
        domain_node = page.locator('.q-drawer .q-tree').get_by_text('Foreign Empty', exact=True)
        await domain_node.click()
        await page.get_by_role('dialog').get_by_label('Agent name', exact=True).wait_for()
        await playwright.expect(page.get_by_label('Search agents and domains', exact=True)).to_be_visible()
        await page.keyboard.press('Control+k')
        await playwright.expect(search).to_have_count(0)
        await page.get_by_role('dialog').get_by_role('button', name='Close', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await domain_node.click()
        await page.get_by_role('dialog').get_by_label('Agent name', exact=True).wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        # A dialog that is still fading out must not swallow Ctrl+K: press it the moment the dialog starts closing.
        await page.evaluate("""() => new MutationObserver((_, observer) => {
                if (document.querySelector('.q-dialog--modal')) return;
                observer.disconnect();
                window.pressedWhileClosing = !!document.querySelector('.q-dialog');
                document.body.dispatchEvent(new KeyboardEvent('keydown', {key: 'k', ctrlKey: true, bubbles: true}));
            }).observe(document.body, {subtree: true, childList: true, attributes: true, attributeFilter: ['class']})""")
        await page.get_by_role('dialog').get_by_role('button', name='Close', exact=True).click()
        await playwright.expect(search).to_be_focused()
        assert await page.evaluate('window.pressedWhileClosing')
        await browser.close()


async def test_browser_part_b_qol_accessibility_mobile_wrap_and_dialog_cleanup(browser_app):
    url, state = browser_app
    from dirigentenstab.store import Store

    (state / 'vm-files' / 'empty').mkdir(parents=True, exist_ok=True)
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        await page.goto(url + '/login')
        await playwright.expect(page.get_by_label('Username', exact=True)).to_be_focused()
        await page.get_by_label('Username', exact=True).fill('alice')
        await page.get_by_label('Password', exact=True).fill('browser-fixture-password')
        await page.get_by_role('button', name='Sign in', exact=True).click()
        await wait_ready(page)
        # Sidebar ARIA attributes.
        await ensure_navigation_open(page)
        await playwright.expect(page.get_by_role('group', name='Sidebar view', exact=True)).to_be_visible()
        await playwright.expect(page.get_by_role('button', name='Sort hierarchy', exact=True)).to_have_attribute('aria-haspopup', 'menu')
        await page.get_by_role('button', name='Close agent hierarchy', exact=True).click()
        # Long unbroken MCP key label wraps without pushing Revoke off-screen, and Configure closes cleanly.
        await open_configuration(page)
        await page.get_by_role('dialog').wait_for()
        await open_tab(page, 'Tools')
        await page.get_by_text('MCP export', exact=True).click()
        key_input = page.get_by_label('Key label', exact=True)
        await key_input.fill('K' * 64)
        await key_input.press('Enter')
        await page.get_by_role('dialog').last.get_by_role('button', name='Close', exact=True).click()
        revoke = page.get_by_role('button', name='Revoke', exact=True)
        await revoke.wait_for()
        box = await revoke.bounding_box()
        assert box and box['x'] >= 0 and box['x'] + box['width'] <= 390
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.get_by_role('button', name='Cancel', exact=True).click()
        await page.locator('.q-dialog').wait_for(state='detached')
        # Chat image thumbnail keyboard open + visible Close button.
        await page.locator('.conversation input[type=file]').set_input_files(
            files=[{'name': 'thumb.png', 'mimeType': 'image/png', 'buffer': png(8, 8)}])
        await page.locator('.attachment').first.wait_for()
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Image received: image/png', exact=True).wait_for()
        thumb = page.locator('.chat-image').first
        await playwright.expect(thumb).to_have_attribute('role', 'button')
        await playwright.expect(thumb).to_have_attribute('tabindex', '0')
        await thumb.focus()
        await page.keyboard.press('Enter')
        await page.locator('.chat-image-large').last.wait_for()
        await page.get_by_role('dialog').get_by_role('button', name='Close', exact=True).click()
        await page.locator('.chat-image-large').wait_for(state='hidden')
        # Escalation inbox shows "just now" when created < 60s ago.
        store = Store(str(state / 'browser.db'), str(state / 'master'))
        conversation = store.one('SELECT * FROM conversations ORDER BY created DESC')
        run = store.one('SELECT * FROM chat_runs WHERE conversation_id=?', (conversation['id'],))
        now = int(time.time())
        store.execute('INSERT INTO escalation_requests (id,agent_id,conversation_id,run_id,call_id,human_id,command,description,'
                      "reason,params,status,created,updated) VALUES('inbox-now',?,?,?,'other',?,'listVolumes','Just now goal',"
                      "'Reason',?,'pending',?,?)", (conversation['agent_id'], conversation['id'], run['id'], conversation['human_id'], store.seal({}), now - 5, now))
        await page.get_by_role('button', name='Escalation requests: 1 pending', exact=True).click()
        await playwright.expect(page.get_by_role('dialog').locator('.escalation-summary').first).to_contain_text('just now')
        await page.get_by_role('dialog').get_by_role('button', name='Close', exact=True).click()
        # Empty folder placeholder in VM Files view.
        await page.goto(url + '/?vm=00000000-0000-0000-0000-000000000004&mode=files')
        files = page.locator('.files-pane')
        await files.get_by_text('empty', exact=True).click()
        await files.get_by_text('Empty folder', exact=True).wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await browser.close()


async def test_browser_builtin_skill_is_readonly_and_provider_timeout_persists(browser_app):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    builtin = store.one("SELECT id FROM skills WHERE builtin=1 AND name='workspace'")
    assert builtin
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await login(page, url)
        await page.goto(url + f'/?skill={builtin["id"]}')
        dialog = page.get_by_role('dialog')
        await dialog.get_by_text('Built-in skill (updated with the hub). Create a new skill to customize it.', exact=True).wait_for()
        await playwright.expect(dialog.get_by_label('Skill name', exact=True)).to_be_disabled()
        await playwright.expect(dialog.get_by_label('Short description', exact=True)).to_be_disabled()
        await playwright.expect(dialog.get_by_label('Full text', exact=True)).to_be_disabled()
        assert await dialog.get_by_role('button', name='Save skill', exact=True).count() == 0
        assert await dialog.get_by_role('button', name='Delete', exact=True).count() == 0
        assert await dialog.get_by_role('button', name='Approve global sharing', exact=True).count() == 0
        await dialog.get_by_role('button', name='Close', exact=True).click()
        await dialog.wait_for(state='detached')

        await open_sidebar(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Model providers', exact=True).click()
        await page.get_by_label('Provider', exact=True).click()
        await page.get_by_role('option', name='Local fixture', exact=True).click()
        timeout_field = page.get_by_label('Request timeout (seconds)', exact=True)
        await timeout_field.fill('240')
        await page.get_by_role('button', name='Save', exact=True).first.click()
        await page.get_by_text('Provider saved.', exact=False).wait_for()
        assert store.one("SELECT timeout_seconds FROM providers WHERE id='fixture'")['timeout_seconds'] == 240
        await page.reload()
        await wait_ready(page)
        await open_sidebar(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Model providers', exact=True).click()
        await page.get_by_label('Provider', exact=True).click()
        await page.get_by_role('option', name='Local fixture', exact=True).click()
        await playwright.expect(page.get_by_label('Request timeout (seconds)', exact=True)).to_have_value('240')
        await page.get_by_label('Request timeout (seconds)', exact=True).fill('')
        await page.get_by_role('button', name='Save', exact=True).first.click()
        await page.get_by_text('Provider saved.', exact=False).wait_for()
        assert store.one("SELECT timeout_seconds FROM providers WHERE id='fixture'")['timeout_seconds'] is None
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_export_global_search_compact_inbox_and_skill_usage(browser_app, width, height):
    from dirigentenstab.limits import APP_ROOT_AGENT
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height},
                                            accept_downloads=True)
        page = await context.new_page()
        await login(page, url)

        # Conversation in Main Agent for cross-agent search target.
        await select_agent(page, 'Main Agent')
        await page.get_by_label('Message', exact=True).fill('Cross-agent unique token omega-77')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()

        # Two-turn conversation in Research Admin for export & manual compaction.
        await select_agent(page, 'Research Admin')
        await page.get_by_label('Message', exact=True).fill('First research message')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Infrastructure checked. The research VM is running.', exact=True).wait_for()
        await page.get_by_label('Message', exact=True).fill('Second research message')
        await page.get_by_role('button', name='Send', exact=True).click()
        await playwright.expect(page.locator('.q-message')).to_have_count(4)
        await playwright.expect(page.locator('.q-message').nth(3)).to_contain_text('Infrastructure checked. The research VM is running.')
        await page.locator('.thinking-indicator').wait_for(state='hidden')

        # 1. Export Markdown & JSON from Run details.
        menu_button = page.get_by_role('button', name='Run details', exact=True)
        await menu_button.click()
        async with page.expect_download() as md_dl:
            await page.get_by_role('button', name='Export Markdown', exact=True).click()
        md_download = await md_dl.value
        assert md_download.suggested_filename.endswith('.md')
        await md_download.save_as(state / 'export.md')
        md_text = (state / 'export.md').read_text()
        assert 'First research message' in md_text and 'Second research message' in md_text

        # The export closes the menu: a click that lands in the closing menu does nothing.
        await playwright.expect(page.locator('.run-details-menu')).to_be_hidden()
        await menu_button.click()
        async with page.expect_download() as json_dl:
            await page.get_by_role('button', name='Export JSON', exact=True).click()
        json_download = await json_dl.value
        assert json_download.suggested_filename.endswith('.json')
        await json_download.save_as(state / 'export.json')
        exported = json.loads((state / 'export.json').read_text())
        assert exported['agent_id'] == 'research' and len(exported['messages']) >= 4 and len(exported['runs']) == 2

        # 2. Manual Compact now + Compaction summary inspection.
        await playwright.expect(page.locator('.run-details-menu')).to_be_hidden()
        await menu_button.click()
        await page.get_by_role('button', name='Compact now', exact=True).click()
        await page.get_by_text('Compacted 5 of 8 messages.', exact=True).wait_for()
        await page.get_by_text('Compaction summary', exact=True).wait_for()
        await page.get_by_text('Compaction summary', exact=True).click()
        await page.get_by_text('Covered 5 messages', exact=True).wait_for()
        await page.get_by_text('Fixture compaction summary.', exact=True).wait_for()
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.keyboard.press('Escape')

        # 3. Quick Switcher (Ctrl+K) -> Search messages across all visible agents.
        await page.locator('body').press('Control+k')
        switcher = page.get_by_label('Quick switcher', exact=True)
        await switcher.wait_for()
        await switcher.fill('omega-77')
        search_action = page.get_by_text('Search messages for "omega-77" (all agents)', exact=True)
        await search_action.wait_for()
        await search_action.click()
        dialog = page.get_by_role('dialog')
        await playwright.expect(dialog.get_by_role('checkbox', name='All visible agents', exact=True)).to_be_checked()
        result_item = dialog.locator('.q-item').first
        await playwright.expect(result_item).to_contain_text('Main Agent')
        await playwright.expect(result_item).to_contain_text('omega-77')
        assert await dialog.locator('.q-list').evaluate('el => el.scrollWidth <= el.clientWidth')
        await result_item.click()
        await page.get_by_role('button', name='Agent details', exact=True).get_by_text('Main Agent', exact=True).wait_for()
        await page.locator('.q-message').get_by_text('Cross-agent unique token omega-77', exact=True).wait_for()

        # 4. Escalation Inbox Filters + Bulk Dismiss.
        conv_res = store.one("SELECT * FROM conversations WHERE agent_id='research' ORDER BY created DESC")
        run_res = store.one('SELECT * FROM chat_runs WHERE conversation_id=?', (conv_res['id'],))
        conv_main = store.one('SELECT * FROM conversations WHERE agent_id=? ORDER BY created DESC', (APP_ROOT_AGENT,))
        run_main = store.one('SELECT * FROM chat_runs WHERE conversation_id=?', (conv_main['id'],))
        now = int(time.time())
        for req_id, aid, conv, run, cmd, ts in (
            ('esc-old-res', 'research', conv_res, run_res, 'listVolumes', now - 90000),
            ('esc-old-main', APP_ROOT_AGENT, conv_main, run_main, 'createServiceOffering', now - 7200),
            ('esc-new-main', APP_ROOT_AGENT, conv_main, run_main, 'createServiceOffering', now - 60),
        ):
            store.execute(
                'INSERT INTO escalation_requests (id,agent_id,conversation_id,run_id,call_id,human_id,command,description,'
                "reason,params,status,created,updated) VALUES(?,?,?,?,?,?,?,'Goal','Reason',?,'pending',?,?)",
                (req_id, aid, conv['id'], run['id'], req_id, conv['human_id'], cmd, store.seal({}), ts, ts),
            )
        await page.get_by_role('button', name='Escalation requests: 3 pending', exact=True).click()
        inbox = page.get_by_role('dialog')
        await playwright.expect(inbox.locator('.escalation-summary')).to_have_count(3)
        await inbox.get_by_label('Age', exact=True).click()
        await page.get_by_role('option', name='> 1 h', exact=True).click()
        await playwright.expect(inbox.locator('.escalation-summary')).to_have_count(2)
        await inbox.get_by_label('Command', exact=True).click()
        await page.get_by_role('option', name='createServiceOffering', exact=True).click()
        await playwright.expect(inbox.locator('.escalation-summary')).to_have_count(1)
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await inbox.get_by_role('button', name='Dismiss filtered', exact=True).click()
        confirm = page.get_by_role('dialog').last
        await confirm.get_by_text('Dismiss 1 pending escalation request?', exact=True).wait_for()
        await confirm.get_by_role('button', name='Dismiss', exact=True).click()
        await page.get_by_text('Dismissed 1 escalation request.', exact=True).wait_for()
        assert store.one("SELECT status FROM escalation_requests WHERE id='esc-old-main'")['status'] == 'deferred'
        assert store.one("SELECT status FROM escalation_requests WHERE id='esc-new-main'")['status'] == 'pending'
        await inbox.get_by_role('button', name='Close', exact=True).click()
        await inbox.wait_for(state='detached')

        # 5. Collapsible Skill Usage Telemetry (lazy load + saved open/closed state).
        builtin = store.one("SELECT id FROM skills WHERE builtin=1 AND name='workspace'")
        store.execute(
            'INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
            ('skill-usage-run', conv_res['id'], 'completed', 'research', now - 10, now - 5, store.seal([
                {'type': 'tool_call', 'name': 'get_skill', 'call_id': 'sk1', 'content': {'skill_id': builtin['id']}, 'started': now - 6},
            ])),
        )
        await page.goto(url + f'/?skill={builtin["id"]}')
        skill_dialog = page.get_by_role('dialog')
        await skill_dialog.get_by_text('Usage', exact=True).wait_for()
        assert await skill_dialog.get_by_text('Total: 1 call', exact=True).count() == 0
        await skill_dialog.get_by_text('Usage', exact=True).click()
        await skill_dialog.get_by_text('Total: 1 call', exact=True).wait_for()
        await skill_dialog.get_by_text('Research Admin: 1 ·', exact=False).wait_for()
        await page.wait_for_function("() => localStorage.getItem('dirigentenstab.skill_usage_open') === 'open'")
        await page.reload()
        await wait_ready(page)
        reloaded = page.get_by_role('dialog')
        await reloaded.get_by_text('Total: 1 call', exact=True).wait_for()
        await reloaded.get_by_text('Usage', exact=True).click()
        await page.wait_for_function("() => localStorage.getItem('dirigentenstab.skill_usage_open') === 'closed'")
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_settings_tabs_keep_save_in_view_edits_and_show_the_faulty_field(browser_app, width, height):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': height})
        await login(page, url)
        await open_configuration(page)
        dialog = page.get_by_role('dialog')
        save = dialog.get_by_role('button', name='Save', exact=True)
        await playwright.expect(save).to_be_enabled()
        for tab in ('Model', 'Prompt', 'Tools', 'Access', 'GPU', 'Advanced'):
            await open_tab(page, tab)
            await playwright.expect(save).to_be_in_viewport(ratio=1)
            assert await page.evaluate("""[document.documentElement, ...document.querySelectorAll(
                '.q-dialog .q-card, .q-dialog .q-panel')].every(e => e.scrollWidth <= e.clientWidth)""")
        await open_tab(page, 'Prompt')
        await page.get_by_label('System prompt', exact=True).fill('Unsaved prompt')
        await open_tab(page, 'Advanced')
        await page.get_by_text('Context compaction', exact=True).click()
        await page.get_by_role('checkbox', name='Automatically compact context', exact=True).click()
        await page.get_by_label('Compaction provider', exact=True).click()
        await page.get_by_role('option', name='Empty', exact=True).click()
        await open_tab(page, 'Prompt')
        await playwright.expect(page.get_by_label('System prompt', exact=True)).to_have_value('Unsaved prompt')
        # The phone's virtual keyboard shrinks the visual viewport.
        await page.set_viewport_size({'width': width, 'height': 500})
        await playwright.expect(save).to_be_in_viewport(ratio=1)
        await save.click()
        await page.get_by_text('Choose a compaction model', exact=False).first.wait_for()
        await playwright.expect(dialog.get_by_role('tab', name='Advanced', exact=True)).to_have_attribute('aria-selected', 'true')
        await dialog.get_by_role('button', name='Cancel', exact=True).click()
        await dialog.wait_for(state='hidden')
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_deletes_provider_and_reads_revoked_conversations(browser_app, width, height):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    human = '00000000-0000-0000-0000-000000000003'
    store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                  ('old', 'research', human, 'Research from before', 1, store.seal(
                      [{'kind': 'request', 'parts': [{'part_kind': 'user-prompt', 'content': 'Remember the haystack'}]}])))
    store.execute("UPDATE agents SET enabled=0 WHERE id='research'")
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)
        await open_sidebar(page)
        await page.get_by_role('button', name='Show revoked agents', exact=True).click()
        await tree_settled(page)
        await click_settled(page.locator('.q-tree').get_by_text('Research Admin (revoked)', exact=True))
        await page.get_by_text('Remember the haystack', exact=True).wait_for()
        await playwright.expect(page.get_by_label('Message', exact=True)).to_be_disabled()
        await playwright.expect(page.get_by_role('button', name='New conversation', exact=True)).to_be_hidden()
        await page.get_by_role('button', name='Run details', exact=True).click()
        menu = page.locator('.run-details-menu')
        await menu.get_by_role('button', name='Export Markdown').wait_for()
        for hidden in ('Rename', 'Delete conversation', 'Compact now'):
            await playwright.expect(menu.get_by_role('button', name=hidden)).to_be_hidden()
        async with page.expect_download() as download:
            await menu.get_by_role('button', name='Export Markdown').click()
        await (await download.value).save_as(state / f'revoked-{width}.md')
        assert 'Remember the haystack' in (state / f'revoked-{width}.md').read_text()
        await page.get_by_role('button', name='Run details', exact=True).click()
        await menu.get_by_role('button', name='Search messages').click()
        await page.get_by_label('Search messages', exact=True).fill('haystack')
        await page.get_by_label('Search messages', exact=True).press('Enter')
        await page.get_by_text('Searched 1 conversations.', exact=True).wait_for()
        await page.get_by_role('button', name='Close', exact=True).click()
        await page.get_by_role('dialog').wait_for(state='hidden')
        await page.screenshot(path=str(state / f'revoked-{width}.png'), animations='disabled')
        await page.reload()
        await wait_ready(page)
        await page.get_by_text('Remember the haystack', exact=True).wait_for()

        # Approvals still arrive while a revoked agent is shown, and a tapped push notification opens its request.
        main = store.one("SELECT id FROM agents WHERE name='Agents'")['id']
        store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                      ('ask', main, human, 'Ask', 1, store.seal([])))
        store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                      ('ask', 'ask', 'completed', main, 1, 1, store.seal([])))
        store.execute('INSERT INTO escalation_requests(id,agent_id,conversation_id,run_id,call_id,human_id,command,description,'
                      'reason,params,status,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                      ('ask', main, 'ask', 'ask', 'ask', human, 'updateVirtualMachine', 'Rename it', 'Not permitted',
                       store.seal({}), 'pending', 1, 1))
        await page.get_by_label('Escalation requests: 1 pending', exact=True).wait_for(state='attached')
        await playwright.expect(page.get_by_text('Remember the haystack', exact=True)).to_be_visible()
        tapped = await context.new_page()  # what the service worker opens
        await tapped.goto(url + '/?approval=Main%20Agent')
        await tapped.get_by_role('dialog').last.get_by_text(re.compile('^Goal: Rename it')).wait_for()
        await tapped.close()
        await page.goto(url + '/?approval=Main%20Agent')  # an installed app reuses its window
        await page.get_by_role('dialog').last.get_by_text(re.compile('^Goal: Rename it')).wait_for()
        await page.goto(url)
        await wait_ready(page)

        await open_sidebar(page)
        await page.get_by_role('button', name='Settings', exact=True).click()
        await page.get_by_role('button', name='Model providers', exact=True).click()
        dialog = page.get_by_role('dialog')
        delete = dialog.get_by_role('button', name='Delete provider', exact=True)
        await playwright.expect(delete).to_be_hidden()
        await dialog.get_by_label('Provider', exact=True).click()
        await page.get_by_role('option', name='Local fixture', exact=True).click()
        await delete.click()
        await page.get_by_text('Local fixture is still in use', exact=True).wait_for()
        await page.get_by_text(re.compile(r'Used by: Global Admin, Main Agent, ')).wait_for()
        await page.screenshot(path=str(state / f'delete-refused-{width}.png'), animations='disabled')
        await page.get_by_role('dialog').last.get_by_role('button', name='Close', exact=True).click()
        await dialog.get_by_label('Provider', exact=True).click()
        await page.get_by_role('option', name='Empty', exact=True).click()
        await delete.click()
        await page.get_by_text('Delete model provider Empty?', exact=True).wait_for()
        await page.screenshot(path=str(state / f'delete-confirm-{width}.png'), animations='disabled')
        await page.get_by_role('button', name='Delete', exact=True).click()
        await page.get_by_text('Model provider deleted.', exact=True).wait_for()
        assert not store.one("SELECT 1 FROM providers WHERE id='empty'")
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_first_run_leads_from_the_first_provider_to_the_first_vm(browser_app, width, height):
    from dirigentenstab.store import Store
    from fake_anthropic import serve

    def reply(body):
        last = body['messages'][-1]['content'][0]
        if 'probe' not in str(body.get('tools')):
            return [{'type': 'text', 'text': 'Hello from Claude.'}]
        if last['type'] == 'tool_result':
            return [{'type': 'text', 'text': 'pong'}]
        return [{'type': 'tool_use', 'id': 'toolu_1', 'name': 'probe',
                 'input': {'value': last['text'].split('value ')[1].split(',')[0]}}]

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    store.execute('UPDATE agents SET provider_id=NULL,model=\'\'')
    store.execute('DELETE FROM providers')

    async def fits(name):
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        for box in await page.locator('[data-marker~="first_run"], .q-dialog .q-card').all():
            assert await box.evaluate('el => el.scrollWidth <= el.clientWidth')
        await page.screenshot(path=str(state / f'{name}-{width}.png'), animations='disabled')

    with serve(reply) as claude:
        async with playwright.async_playwright() as p:
            browser = await p.chromium.launch()
            context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
            page = await context.new_page()
            await login(page, url)
            await page.get_by_text('Get started', exact=True).wait_for()
            await fits('first-run-start')
            await page.get_by_role('button', name='Open model providers', exact=True).click()
            dialog = page.get_by_role('dialog').first
            for preset, protocol, address in (
                    ('Ollama', 'OpenAI-compatible Chat Completions', 'http://ollama:11434/v1'),
                    ('OpenAI', 'OpenAI Responses', 'https://api.openai.com/v1'),
                    *((name, 'OpenAI-compatible Chat Completions', address) for name, address in (
                        ('DeepInfra', 'https://api.deepinfra.com/v1/openai'), ('DeepSeek', 'https://api.deepseek.com'),
                        ('Groq', 'https://api.groq.com/openai/v1'), ('NanoGPT', 'https://api.nano-gpt.com/api/v1'),
                        ('Together AI', 'https://api.together.ai/v1'), ('xAI', 'https://api.grok.com/v1'))),
                    ('Claude', 'Anthropic Messages (Claude)', 'https://api.anthropic.com/v1')):
                await dialog.get_by_label('Preset (fills in protocol and address)', exact=True).click()
                await page.get_by_role('option', name=preset, exact=True).click()
                # Opened again while it still closes, the menu takes the focus back 0.3 s later, in the middle of a fill().
                await page.get_by_role('listbox').wait_for(state='hidden')
                await playwright.expect(dialog.get_by_label('Base URL (including /v1)', exact=True)).to_have_value(address)
                await playwright.expect(dialog.get_by_label('Protocol', exact=True)).to_have_value(protocol)
            await playwright.expect(dialog.get_by_label('Name', exact=True)).to_have_value('')
            await dialog.get_by_label('Name', exact=True).fill('Claude')
            await fits('first-run-preset')
            await dialog.get_by_label('Base URL (including /v1)', exact=True).fill(claude.url + '/v1')
            await dialog.get_by_label('API key (blank keeps existing)', exact=True).fill('wrong-key-value')
            await dialog.get_by_label('Default model / test model', exact=True).fill('claude-new')
            await dialog.get_by_role('button', name='Test tool calling', exact=True).click()
            refused = dialog.get_by_text(re.compile('The provider rejected the API key'))
            await refused.scroll_into_view_if_needed()
            assert 'wrong-key-value' not in await refused.inner_text()
            await fits('first-run-wrong-key')
            await playwright.expect(dialog.get_by_label('Preset (fills in protocol and address)', exact=True)).to_be_hidden()
            await dialog.get_by_label('API key (blank keeps existing)', exact=True).fill('test-key')
            await dialog.get_by_role('button', name='Discover models', exact=True).click()
            await dialog.get_by_text(re.compile(r'^3 model\(s\) discovered')).wait_for()
            await dialog.get_by_role('button', name='Test tool calling', exact=True).click()
            await dialog.get_by_text(re.compile('Tool calling: True')).wait_for()
            await dialog.get_by_role('button', name='Close', exact=True).click()
            await dialog.wait_for(state='hidden')

            await page.get_by_role('button', name='Open agent settings', exact=True).click()
            dialog = page.get_by_role('dialog').first
            await dialog.get_by_label('Model provider', exact=True).click()
            await page.get_by_role('option', name='Claude', exact=True).click()
            await playwright.expect(dialog.get_by_label('Model ID', exact=True)).to_have_value('claude-new')
            await dialog.get_by_role('button', name='Save', exact=True).click()
            await dialog.wait_for(state='hidden')
            await page.get_by_text('Write to the agent in the message field below.', exact=True).wait_for()
            await fits('first-run-message')
            await page.get_by_label('Message', exact=True).fill('Hello')
            await page.get_by_role('button', name='Send', exact=True).click()
            await page.get_by_text('Hello from Claude.', exact=True).wait_for()
            await page.get_by_role('button', name='Write the request', exact=True).wait_for()
            await fits('first-run-vm')
            await page.get_by_role('button', name='Write the request', exact=True).click()
            await playwright.expect(page.get_by_label('Message', exact=True)).to_have_value(re.compile('^Please create a small first VM'))
            await page.get_by_text('Get started', exact=True).wait_for(state='detached')
            await page.reload()  # an installation with a working provider sees no guide
            await wait_ready(page)
            await page.get_by_label('Message', exact=True).wait_for()
            assert not await page.get_by_text('Get started', exact=True).count()
            await browser.close()
    assert all(body['tools'][-1].get('cache_control') for body in claude.requests if 'probe' not in str(body['tools']))


SIDEBAR_KEY = 'dirigentenstab.sidebar.00000000-0000-0000-0000-000000000003'


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_sidebar_view_tabs_fit_the_drawer_and_load_saved_choices(browser_app, width, height):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)
        await open_sidebar(page)
        await sidebar_restored(page)
        drawer = await page.locator('.q-drawer').bounding_box()
        for name in ('Agents', 'VMs', 'Workspaces', 'Skills'):
            box = await view_tab(page, name).bounding_box()
            assert box['width'] >= 44 and box['height'] >= 44, (name, box)
            assert box['x'] >= drawer['x'] and box['x'] + box['width'] <= drawer['x'] + drawer['width'], (name, box)
        assert await page.locator('.sidebar-tabs').evaluate('el => el.scrollWidth <= el.clientWidth')
        legend = page.get_by_role('note', name='Marker legend', exact=True)
        for text in ('▶ Running', '◷ Queued', '‖ Blocked or paused', '● Unread output'):
            await playwright.expect(legend.get_by_text(text, exact=True)).to_be_visible()
        await playwright.expect(legend.get_by_text('stopped VM')).to_be_hidden()
        await view_tab(page, 'VMs').click()
        await playwright.expect(legend.get_by_text('stopped VM')).to_be_visible()
        marker = page.locator('.q-drawer [aria-label="VM Running"]').first
        await playwright.expect(marker).to_have_text('▶')
        await playwright.expect(marker).to_have_attribute('title', 'VM Running')

        # A choice saved by the version with the dropdown still loads, also one that shows revoked agents alone.
        revoked = page.get_by_role('button', name='Show revoked agents', exact=True)
        for saved, pressed in ((['Revoked'], ()), (['Skills', 'VMs'], ('VMs', 'Skills'))):
            await page.evaluate(f'localStorage.setItem("{SIDEBAR_KEY}", {json.dumps(json.dumps({"view": saved}))})')
            await page.reload()
            await wait_ready(page)
            await open_sidebar(page)
            await expect_views(page, *pressed)
            await playwright.expect(revoked).to_have_attribute('aria-pressed', str('Revoked' in saved).lower())
            if saved == ['Revoked']:
                await revoked.click()  # the only view shown: it stays
                await page.wait_for_timeout(300)
                await playwright.expect(revoked).to_have_attribute('aria-pressed', 'true')
        assert await page.locator('.q-drawer .q-scrollarea__container').first.evaluate('el => el.scrollWidth <= el.clientWidth')
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        await page.screenshot(path=str(state / f'sidebar-tabs-{width}x{height}.png'), animations='disabled')
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_agent_setup_is_exported_and_fills_in_the_form_for_a_new_agent(browser_app, width, height):
    from dirigentenstab.store import Store

    url, state = browser_app
    store = Store(str(state / 'browser.db'), str(state / 'master'))
    store.execute("UPDATE agents SET instructions=?,thinking='high' WHERE id='research'",
                  ('Shared prompt <img src=x onerror="window.injected=true"> fixture-provider-key-DO-NOT-EXPOSE',))
    store.execute('INSERT INTO skills(id,creator_agent_id,name,description,text,created,updated) VALUES(?,?,?,?,?,0,0)',
                  ('weekly', 'research', 'Weekly report', 'Writes the report', store.seal('Steps ' + 'long' * 100)))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height},
                                            has_touch=width < 900, accept_downloads=True)
        page = await context.new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        dialog = page.get_by_role('dialog')

        async def fits(*buttons):
            for button in buttons:
                box = await button.bounding_box()
                assert box['height'] >= 44 and box['width'] >= 44 and box['x'] >= 0 and box['x'] + box['width'] <= width, box
            assert await dialog.locator('.q-card').evaluate('el => el.scrollWidth <= el.clientWidth')
            assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')

        await page.get_by_role('button', name='Agent details', exact=True).click()
        export = page.locator('.agent-details').get_by_role('button', name='Export agent setup', exact=True)
        await export.wait_for()
        await click_settled(export)
        await dialog.get_by_text('Prompt and skills can hold private text', exact=False).wait_for()
        await dialog.get_by_text('Prompt', exact=True).click()
        await dialog.get_by_text('Shared prompt <img', exact=False).wait_for()
        await dialog.get_by_text('Skill: Weekly report', exact=True).click()
        await dialog.get_by_text('Steps long', exact=False).wait_for()
        download_button = dialog.get_by_role('button', name='Download', exact=True)
        # The opened texts are readable at full height, not cut off by the dialog's limited height.
        text = dialog.get_by_text('Steps long', exact=False)
        await page.wait_for_function('el => { const box = el.closest(".q-expansion-item").getBoundingClientRect(), own = '
                                     'el.getBoundingClientRect(); return own.height > 20 && own.bottom <= box.bottom + 1 }',
                                     arg=await text.element_handle())
        await fits(download_button)
        await page.screenshot(path=str(state / f'setup-export-{width}.png'), animations='disabled')
        async with page.expect_download() as download:
            await download_button.click()
        saved = await download.value
        assert saved.suggested_filename == 'research-admin-setup.json'
        await saved.save_as(state / 'exported-setup.json')
        setup = json.loads((state / 'exported-setup.json').read_text())
        assert setup['prompt'].endswith('> [redacted]') and setup['model'] == {'name': 'fixture-model', 'thinking': 'high'}
        assert [skill['name'] for skill in setup['skills']] == ['Weekly report'] and 'research-account' not in str(setup)
        await dialog.get_by_role('button', name='Close', exact=True).click()
        await dialog.wait_for(state='hidden')

        # Another person's file: a skill of the same name with other content, and parts this installation lacks.
        setup.update(name='Imported Agent', vm_size={'cpu': 2, 'memory_mib': 4096, 'disk_gib': 20})
        setup['skills'][0]['text'] = 'Different steps'
        setup['tools'] = {'request_escalation': False, 'mcp_servers': [{'name': 'Elsewhere', 'tools': 'all'}]}
        await page.get_by_role('button', name='Agent details', exact=True).click()
        await click_settled(page.locator('.agent-details').get_by_role('button', name='Create subgroup', exact=True))
        choose = dialog.get_by_role('button', name='Import from file', exact=True)
        await choose.wait_for()

        async def upload(content):
            async with page.expect_file_chooser() as chooser:
                await choose.click()
            await (await chooser.value).set_files(files=[{
                'name': 'setup.json', 'mimeType': 'application/json', 'buffer': json.dumps(content).encode()}])

        await upload({**setup, 'version': 2})
        await page.get_by_text('Update Dirigentenstab, then import it again.', exact=False).wait_for()
        await playwright.expect(dialog.get_by_label('Name', exact=True)).to_have_value('')
        await upload(setup)
        await playwright.expect(dialog.get_by_label('Name', exact=True)).to_have_value('Imported Agent')
        await playwright.expect(dialog.get_by_label('Model ID (blank inherits parent)')).to_have_value('fixture-model')
        await playwright.expect(dialog.get_by_label('System prompt (blank inherits parent)')).to_have_value(setup['prompt'])
        await dialog.get_by_text('MCP server "Elsewhere" is not set up here.', exact=True).wait_for()
        await dialog.get_by_text('No compute offering found here', exact=False).wait_for()
        await playwright.expect(dialog.get_by_role('checkbox', name='Request permission escalation')).not_to_be_checked()
        await dialog.get_by_text('Skill: Weekly report (2)', exact=True).click()
        await playwright.expect(dialog.get_by_label('Full text', exact=True)).to_have_value('Different steps')
        create = dialog.get_by_role('button', name='Create subgroup', exact=True)
        await create.scroll_into_view_if_needed()
        await fits(create, dialog.get_by_role('checkbox', name='Create this skill', exact=True))
        await page.screenshot(path=str(state / f'setup-import-{width}.png'), animations='disabled')
        await choose.scroll_into_view_if_needed()
        await fits(choose)
        await page.screenshot(path=str(state / f'setup-import-top-{width}.png'), animations='disabled')
        # Nothing exists before the person confirms; the ordinary creation then answers.
        assert not store.one("SELECT 1 FROM provisioning WHERE name='Imported Agent'")
        await create.click()
        await page.get_by_text('This CI fixture only supports listing domains and VMs', exact=False).wait_for()
        assert store.one("SELECT parent_id FROM provisioning WHERE name='Imported Agent'")['parent_id'] == 'research'
        assert await page.evaluate('window.injected') is None
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_approvals_icon_is_explained_by_tooltip_and_dialog(browser_app, width, height):
    url, state = browser_app
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        phone = width < 900
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height},
                                            has_touch=phone, is_mobile=phone)
        page = await context.new_page()
        await login(page, url)
        button = page.get_by_role('button', name='Escalation requests: 0 pending', exact=True)
        if not phone:
            await button.hover()
            await playwright.expect(page.get_by_role('tooltip')).to_have_text('Approvals (escalation requests) · 0 pending')
        await button.click()
        dialog = page.get_by_role('dialog')
        await playwright.expect(dialog.get_by_text('Approvals: requests from your agents that wait for your decision.',
                                                   exact=True)).to_be_visible()
        await page.screenshot(path=str(state / f'approvals-{width}x{height}.png'), animations='disabled')
        await browser.close()


def seed_conversation(state, identifier, title, history):
    from dirigentenstab.store import Store
    from scripts.browser_fixture import HUMAN_ID

    store = Store(str(state / 'browser.db'), str(state / 'master'))
    store.execute('INSERT INTO conversations(id,agent_id,human_id,title,created,messages) VALUES(?,?,?,?,?,?)',
                  (identifier, 'research', HUMAN_ID, title, 1, store.seal(history)))
    return store


def long_history(turns=100):
    """Per turn a question, a tool call with its result, and an answer. Turn 3 holds an image and a rare word."""
    png = ('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhWpHVQAAAABJRU5ErkJggg==')
    history = []
    for turn in range(turns):
        question = f'Question {turn}'
        if turn == 3:
            question = ['Question 3 about the aardvark', {'kind': 'binary', 'data': png, 'media_type': 'image/png'}]
        history += [
            {'kind': 'request', 'parts': [{'part_kind': 'user-prompt', 'content': question}]},
            {'kind': 'response', 'parts': [{'part_kind': 'tool-call', 'tool_name': 'run_vm_command', 'tool_call_id': f'c{turn}',
                                            'args': {'command': f'uptime {turn}'}}]},
            {'kind': 'request', 'parts': [{'part_kind': 'tool-return', 'tool_name': 'run_vm_command', 'tool_call_id': f'c{turn}',
                                           'content': {'stdout': f'load of node {turn}'}}]},
            {'kind': 'response', 'parts': [{'part_kind': 'text', 'content': f'Answer {turn}\n\n- healthy'}]},
        ]
    return history


async def open_saved(page, title):
    await page.get_by_label('Conversation', exact=True).click()
    await page.get_by_role('option', name=conversation_name(title)).click()


async def on_screen(page, text):
    """Wait until the message holding exactly this text starts inside the visible chat."""
    await page.wait_for_function("""text => { const box = document.querySelector('.messages .q-scrollarea__container');
        const hit = [...document.querySelectorAll('.messages .q-message p, .messages .q-message div')]
            .find(el => el.textContent === text);
        if (!box || !hit) return false;
        const a = hit.getBoundingClientRect(), b = box.getBoundingClientRect();
        return a.top >= b.top - 1 && a.top < b.bottom - 10; }""", arg=text)


async def place(page, text):
    """Where the message with this text sits on the screen."""
    return (await page.locator('.messages .q-message').get_by_text(text, exact=True).bounding_box())['y']


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_long_conversation_loads_in_pages_without_jumping(browser_app, width, height):
    url, state = browser_app
    seed_conversation(state, 'long', 'Long talk', long_history())
    seed_conversation(state, 'short', 'Short talk', [
        {'kind': 'request', 'parts': [{'part_kind': 'user-prompt', 'content': 'Only question'}]}])
    calls = [f'many-{index}' for index in range(70)]
    seed_conversation(state, 'tools', 'Many tools', [
        {'kind': 'request', 'parts': [{'part_kind': 'user-prompt', 'content': 'Check every node'}]},
        {'kind': 'response', 'parts': [{'part_kind': 'tool-call', 'tool_name': 'run_vm_command', 'tool_call_id': call,
                                        'args': {}} for call in calls]},
        {'kind': 'request', 'parts': [{'part_kind': 'tool-return', 'tool_name': 'run_vm_command', 'tool_call_id': call,
                                       'content': 'ok'} for call in calls]},
        {'kind': 'response', 'parts': [{'part_kind': 'text', 'content': 'All nodes are fine'}]}])
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height})
        page = await context.new_page()
        await login(page, url)
        await select_agent(page, 'Research Admin')
        scroll = page.locator('.messages .q-scrollarea__container')
        cards = page.locator('.messages .q-expansion-item')
        earlier = page.get_by_role('button', name='Show earlier messages', exact=True)

        async def at_end():
            await page.wait_for_function("""() => { const el = document.querySelector('.messages .q-scrollarea__container');
                return el.scrollTop > 0 && el.scrollHeight - el.clientHeight - el.scrollTop < 5; }""")

        # The newest 60 blocks: twenty turns of question, card and answer. Closed cards have no content yet.
        await open_saved(page, 'Long talk')
        await on_screen(page, 'Answer 99')
        await at_end()
        await playwright.expect(cards).to_have_count(20)
        await playwright.expect(page.locator('.messages .q-message')).to_have_count(40)
        assert await page.get_by_text('load of node 99').count() == 0
        await cards.last.click()
        await playwright.expect(cards.last).to_contain_text('load of node 99')
        await playwright.expect(cards.last).to_contain_text('uptime 99')  # the call and its result are one card
        await playwright.expect(page.get_by_role('button', name='Retry reply', exact=True)).to_have_count(1)
        await playwright.expect(page.get_by_role('button', name='Edit message', exact=True)).to_have_count(1)
        await page.wait_for_timeout(1500)  # the activity poll redraws once: nothing may move or load
        await playwright.expect(cards).to_have_count(20)

        # The button adds the page before; what was on screen stays where it was.
        await scroll.evaluate('el => el.scrollTop = 260')
        before = await place(page, 'Question 80')
        await earlier.evaluate('el => el.click()')  # without scrolling to it
        await page.wait_for_function('document.querySelector(".messages .q-scrollarea__container").scrollTop > 260')
        assert abs(await place(page, 'Question 80') - before) <= 2

        # Scrolling up to the top does the same. Here at once, with a request that is slow to reach the server: the page
        # arrives after everything that the page before it had set to happen a second later.
        await page.evaluate('''() => { const emit = window.socket.emit;
            window.socket.emit = function (...args) { setTimeout(() => emit.apply(this, args), 1200); return this; }; }''')
        await scroll.evaluate('el => el.scrollTop = 0')
        first = await place(page, 'Question 60')
        await playwright.expect(cards).to_have_count(60)
        await page.wait_for_function('document.querySelector(".messages .q-scrollarea__container").scrollTop > 200')
        assert abs(await place(page, 'Question 60') - first) <= 2
        await page.wait_for_timeout(600)
        assert abs(await place(page, 'Question 60') - first) <= 2  # also what grew a moment later
        await playwright.expect(cards).to_have_count(60)  # one page per trip to the top
        await playwright.expect(cards.nth(59)).to_contain_text('load of node 99')  # opened cards stay open
        await page.evaluate('() => delete window.socket.emit')

        # Quick switching ends on the chosen conversation, with its own page only.
        await open_saved(page, 'Short talk')
        await open_saved(page, 'Long talk')
        await open_saved(page, 'Short talk')
        await page.locator('.messages .q-message').get_by_text('Only question', exact=True).wait_for()
        await page.wait_for_timeout(500)
        await playwright.expect(page.locator('.messages .q-message')).to_have_count(1)
        await playwright.expect(earlier).to_have_count(0)
        await open_saved(page, 'Long talk')
        await on_screen(page, 'Answer 99')
        await playwright.expect(cards).to_have_count(20)

        # Retry and Edit go by the whole history, also when the message they belong to is not loaded yet.
        await open_saved(page, 'Many tools')
        await page.locator('.messages .q-message').get_by_text('All nodes are fine', exact=True).wait_for()
        await playwright.expect(cards).to_have_count(59)
        await playwright.expect(page.get_by_role('button', name='Retry reply', exact=True)).to_have_count(1)
        await playwright.expect(page.get_by_role('button', name='Edit message', exact=True)).to_have_count(0)
        await earlier.evaluate('el => el.click()')
        await playwright.expect(cards).to_have_count(70)
        await playwright.expect(page.get_by_role('button', name='Edit message', exact=True)).to_have_count(1)
        await playwright.expect(earlier).to_have_count(0)
        await open_saved(page, 'Long talk')
        await on_screen(page, 'Answer 99')

        # A search hit far back loads the conversation down to it and shows it, image included, and it stays there.
        await page.get_by_role('button', name='Run details', exact=True).click()
        async with page.expect_download() as download:
            await page.locator('.run-details-menu').get_by_role('button', name='Export Markdown').click()
        await (await download.value).save_as(state / 'long.md')
        assert 'Question 0\n' in (state / 'long.md').read_text()  # export holds what is not loaded, too
        # The export closes the menu: a click that lands in the closing menu does nothing.
        await playwright.expect(page.locator('.run-details-menu')).to_be_hidden()
        await page.get_by_role('button', name='Run details', exact=True).click()
        await page.locator('.run-details-menu').get_by_role('button', name='Search messages').click()
        await page.get_by_label('Search messages', exact=True).fill('AARDVARK')
        await page.get_by_label('Search messages', exact=True).press('Enter')
        await page.get_by_role('dialog').get_by_text('Long talk', exact=True).click()
        await on_screen(page, 'Question 3 about the aardvark')
        await page.wait_for_timeout(1500)
        await on_screen(page, 'Question 3 about the aardvark')
        await page.screenshot(path=str(state / f'search-hit-{width}x{height}.png'), animations='disabled')
        await page.get_by_role('button', name='Open image', exact=True).click()
        await page.locator('.chat-image-large').wait_for()
        await page.get_by_role('button', name='Close', exact=True).click()

        # A new answer arrives in the same conversation; what was loaded stays.
        loaded = await cards.count()
        await page.get_by_label('Message', exact=True).fill('background fixture')
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.get_by_text('Background work completed.', exact=False).wait_for()
        await at_end()
        await playwright.expect(cards).to_have_count(loaded)
        assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        assert await scroll.evaluate('el => el.scrollWidth <= el.clientWidth')
        await browser.close()


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_late_history_never_replaces_the_conversation_picked_last(browser_app, width, height):
    url, state = browser_app
    store = seed_conversation(state, 'long', 'Long talk', long_history())
    seed_conversation(state, 'short', 'Short talk', [
        {'kind': 'request', 'parts': [{'part_kind': 'user-prompt', 'content': 'Only question'}]}])

    def hold(conversation):
        (state / f'held-{conversation}').unlink(missing_ok=True)
        (state / f'hold-{conversation}').touch()

    async def held(conversation):
        for _ in range(300):
            if (state / f'held-{conversation}').exists():
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f'The page did not read the conversation {conversation}')

    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': height})
        await login(page, url)
        await select_agent(page, 'Research Admin')
        messages = page.locator('.messages .q-message')
        only = messages.get_by_text('Only question', exact=True)
        selected = page.get_by_label('Conversation', exact=True)
        composer = page.get_by_label('Message', exact=True)
        await on_screen(page, 'Answer 99')  # the agent has finished opening

        async def shows_short():
            await page.wait_for_timeout(1500)  # time for anything late, and for two activity polls
            await playwright.expect(messages).to_have_count(1)
            await playwright.expect(only).to_be_visible()
            await playwright.expect(selected).to_have_value(re.compile('Short talk'))

        # Back to the conversation still shown, before the other one has arrived.
        await open_saved(page, 'Short talk')
        await only.wait_for()
        hold('long')
        await open_saved(page, 'Long talk')
        await held('long')
        await open_saved(page, 'Short talk')
        (state / 'hold-long').unlink()
        await shows_short()
        await playwright.expect(composer).to_be_enabled()

        # A pick that is still being read stays, also when the list of choices changes meanwhile.
        hold('long')
        await open_saved(page, 'Long talk')
        await held('long')
        store.execute("UPDATE conversations SET title='Renamed talk' WHERE id='short'")
        await page.wait_for_timeout(1500)
        await playwright.expect(selected).to_have_value(re.compile('Long talk'))
        (state / 'hold-long').unlink()
        await on_screen(page, 'Answer 99')

        # A sent message whose history is read late is not drawn over the conversation picked meanwhile.
        await open_saved(page, 'Renamed talk')
        await only.wait_for()
        hold('short')
        await composer.fill('One more thing')
        await page.get_by_role('button', name='Send', exact=True).click()
        await held('short')
        await open_saved(page, 'Long talk')
        await on_screen(page, 'Answer 99')
        (state / 'hold-short').unlink()
        await page.wait_for_timeout(1500)
        await on_screen(page, 'Answer 99')
        assert await messages.get_by_text('One more thing', exact=True).count() == 0
        await playwright.expect(selected).to_have_value(re.compile('Long talk'))
        await browser.close()


async def finger_area(locator):
    """Size of an element and whether a tap just inside each of its edges reaches it: the corners, and for a round
    button, which is a circle, the middle of its four sides."""
    await locator.scroll_into_view_if_needed()
    return await locator.evaluate("""el => { const r = el.getBoundingClientRect();
        const round = getComputedStyle(el).borderTopLeftRadius === '50%';
        const x = round ? [r.left + 2, r.left + r.width / 2, r.right - 2, r.left + r.width / 2]
            : [r.left + 2, r.right - 2, r.left + 2, r.right - 2];
        const y = round ? [r.top + r.height / 2, r.top + 2, r.top + r.height / 2, r.bottom - 2]
            : [r.top + 2, r.top + 2, r.bottom - 2, r.bottom - 2];
        const hits = x.map((at, i) => el.contains(document.elementFromPoint(at, y[i])));
        return {width: r.width, height: r.height, hits: hits.filter(Boolean).length}; }""")


async def test_browser_touch_targets_are_finger_sized_without_a_taller_chat(browser_app):
    url, state = browser_app
    seed_conversation(state, 'touch', 'Touch talk', [
        {'kind': 'request', 'parts': [{'part_kind': 'user-prompt', 'content': 'ok'}]},
        {'kind': 'response', 'parts': [{'part_kind': 'text', 'content': 'Run this:\n\n```\nuptime\n```'}]},
        {'kind': 'request', 'parts': [{'part_kind': 'user-prompt', 'content': 'again'}]},
        {'kind': 'response', 'parts': [{'part_kind': 'text', 'content': 'Done.'}]}])
    heights = {}
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        for touch in (False, True):
            context = await browser.new_context(ignore_https_errors=True, viewport={'width': 390, 'height': 844},
                                                has_touch=touch, is_mobile=touch,
                                                permissions=['clipboard-read', 'clipboard-write'])
            page = await context.new_page()
            await login(page, url)
            await select_agent(page, 'Research Admin')
            await open_saved(page, 'Touch talk')
            await page.locator('.markdown pre .code-copy').wait_for()
            await page.wait_for_function("[...document.querySelectorAll('.msg-time')].every(el => el.textContent !== null)")
            assert await page.evaluate("matchMedia('(pointer: coarse)').matches") is touch
            # Text stays put and the bubbles are no taller: only the reachable area grows.
            heights[touch] = await page.evaluate("""() => ({
                rows: [...document.querySelectorAll('.messages .msg-actions')].map(el => el.offsetHeight),
                messages: [...document.querySelectorAll('.messages .q-message')].map(el => el.offsetHeight)})""")
            if not touch:
                await context.close()
                continue
            await page.screenshot(path=str(state / 'touch-chat.png'), animations='disabled')
            buttons = [page.get_by_role('button', name='Copy message', exact=True).nth(index) for index in range(4)]
            buttons += [page.get_by_role('button', name=name, exact=True)
                        for name in ('Edit message', 'Retry reply', 'Copy code', 'Attach image', 'New conversation',
                                     'Run details', 'Open agent hierarchy', 'Quick switcher (Ctrl+K)')]
            for button in buttons:
                area = await finger_area(button)
                assert area['width'] >= 44 and area['height'] >= 44 and area['hits'] == 4, (button, area)
            await buttons[0].tap(position={'x': 3, 'y': 40})
            await playwright.expect(buttons[0].locator('.q-icon')).to_have_text('check')
            assert await page.evaluate('navigator.clipboard.readText()') == 'ok'
            # The image chip's small cross answers a finger around it.
            await page.locator('.q-uploader input[accept^="image/"]').first.set_input_files(files=[{
                'name': 'dot.png', 'mimeType': 'image/png', 'buffer': base64.b64decode(
                    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhWpHVQAAAABJRU5ErkJggg==')}])
            cross = page.locator('.attachment .q-chip__icon--remove')
            box = await cross.bounding_box()
            x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
            for dx, dy in ((-21, 0), (21, 0), (0, -21), (0, 21)):
                assert await cross.evaluate('(el, point) => el.contains(document.elementFromPoint(...point))',
                                            [x + dx, y + dy]), (dx, dy)
            await page.touchscreen.tap(x - 18, y)
            await playwright.expect(page.locator('.attachment')).to_have_count(0)
            # Sidebar: every icon button, and the arrow that opens a node.
            await open_sidebar(page)
            await tree_settled(page)
            for name in ('Close agent hierarchy', 'Sort hierarchy', 'Refresh hierarchy', 'Show revoked agents'):
                area = await finger_area(page.get_by_role('button', name=name, exact=True))
                assert area['width'] >= 44 and area['height'] >= 44 and area['hits'] == 4, (name, area)
            arrow = page.locator('.q-drawer .q-tree__arrow').first
            area = await finger_area(arrow)
            assert area['width'] >= 44 and area['height'] >= 44 and area['hits'] == 4, area
            expanded = 'q-tree__arrow--rotate' in await arrow.get_attribute('class')
            await arrow.tap(position={'x': 4, 'y': 4})
            await playwright.expect(arrow).to_have_class(
                re.compile(r'^(?!.*arrow--rotate)' if expanded else r'arrow--rotate'))
            assert await page.locator('.q-drawer .q-scrollarea__container').first.evaluate('el => el.scrollWidth <= el.clientWidth')
            assert await page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')
            await page.screenshot(path=str(state / 'touch-sidebar.png'), animations='disabled')
            await context.close()
        await browser.close()
    # The second bubble holds the one-line code block, which grows the few pixels its 44 px copy button needs.
    code, plain = heights[True]['messages'].pop(1), heights[False]['messages'].pop(1)
    assert 0 <= code - plain <= 4, (code, plain)
    assert heights[True] == heights[False], heights
    assert set(heights[True]['rows']) == {18}, heights


async def route_websocket(page, route):
    """Let `route(websocket, server)` decide what passes between the page and the server, for every connection."""
    async def connect(websocket):
        await route(websocket, websocket.connect_to_server())
    await page.route_web_socket(re.compile('socket[.]io'), connect)


@pytest.mark.parametrize('width,height', [(1440, 900), (390, 844)])
async def test_browser_shows_the_newest_state_after_missed_updates_and_a_reconnect(browser_app, width, height):
    # The line dies while a run is being drawn: the page misses those updates, and the run ends before it is back.
    # NiceGUI sent the end first and the missed updates after it, so the page showed a finished run as active for good.
    url, state = browser_app
    from dirigentenstab.store import Store

    store = Store(str(state / 'browser.db'), str(state / 'master'))
    online, missed = asyncio.Event(), asyncio.Event()
    online.set()
    dead, lines = False, []

    async def route(websocket, server):
        await online.wait()
        lines[:] = [websocket, server]
        websocket.on_message(server.send)

        def deliver(message):
            if not dead:
                websocket.send(message)
            elif 'Background work accepted.' in message:
                missed.set()
        server.on_message(deliver)

    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': width, 'height': height})
        await route_websocket(page, route)
        await login(page, url)
        await page.evaluate('window.samePage = true')
        message = page.get_by_label('Message', exact=True)
        await message.fill('background fixture')
        send = page.get_by_role('button', name='Send', exact=True)
        await playwright.expect(send).to_be_enabled()
        dead = True
        await send.click()
        await asyncio.wait_for(missed.wait(), 20)
        online.clear()
        for end in lines:
            closing = end.close()
            if closing is not None:
                await closing
        await message.fill('Written while offline')
        for _ in range(100):  # the server keeps an absent page for 3 s: the run takes 2 s
            if store.one("SELECT 1 FROM chat_runs WHERE status='completed'"):
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # the server draws the end of the run for the absent page
        dead = False
        online.set()
        await page.get_by_text('Background work accepted. Background work completed.', exact=True).wait_for()
        await page.wait_for_timeout(1500)  # anything old would follow the newest state
        await playwright.expect(page.locator('.thinking-indicator')).to_be_hidden()
        await playwright.expect(page.get_by_role('button', name='Stop conversation', exact=True)).to_be_hidden()
        await playwright.expect(page.locator('.q-message')).to_have_count(2)
        await playwright.expect(message).to_have_value('Written while offline')
        await playwright.expect(send).to_be_enabled()
        assert await page.evaluate('window.samePage')  # caught up without a reload
        await browser.close()


async def test_browser_domain_reopens_at_once_over_a_slow_connection(browser_app):
    # The domain used to stay selected until the server had heard of the closed dialog: a click within that round trip
    # only unselected it.
    url, _ = browser_app
    delay = 0

    async def route(websocket, server):
        def forward(send):
            return lambda message: asyncio.get_running_loop().call_later(delay, send, message)
        websocket.on_message(forward(server.send))
        server.on_message(forward(websocket.send))

    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True, viewport={'width': 1440, 'height': 900})
        await route_websocket(page, route)
        await login(page, url)
        await page.locator('.q-drawer .sidebar-show-domains').click()
        await page.get_by_label('Search agents and domains', exact=True).fill('Foreign')
        await click_tree_node(page, 'Foreign Empty')
        dialog = page.get_by_role('dialog')
        await dialog.get_by_label('Agent name', exact=True).wait_for()
        delay = 0.5
        await dialog.get_by_role('button', name='Close', exact=True).click()
        await dialog.wait_for(state='hidden')
        await page.locator('.q-drawer .q-tree').get_by_text('Foreign Empty', exact=True).click()
        await dialog.get_by_label('Agent name', exact=True).wait_for()
        await browser.close()


async def test_browser_half_a_surrogate_pair_breaks_neither_the_view_nor_a_message(browser_app):
    url, state = browser_app
    arguments = '{"command": "echo cut \\ud83d off"}'  # as a model may write it; the string cannot be sent as UTF-8
    store = seed_conversation(state, 'surrogate', 'Cut character', [
        {'kind': 'request', 'parts': [{'part_kind': 'user-prompt', 'content': 'Question'}]},
        {'kind': 'response', 'parts': [{'part_kind': 'tool-call', 'tool_name': 'run_vm_command', 'tool_call_id': 'c1',
                                        'args': arguments}]}])
    store.execute('INSERT INTO chat_runs(id,conversation_id,status,agent_id,created,updated,events) VALUES(?,?,?,?,?,?,?)',
                  ('surrogate-run', 'surrogate', 'completed', 'research', 1, 1, store.seal([
                      {'type': 'tool_call', 'name': 'run_vm_command', 'call_id': 'c1', 'content': json.loads(arguments)}])))
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(ignore_https_errors=True)
        await login(page, url)
        await page.evaluate("window.socketFailures = []; window.socket.on('disconnect', reason => socketFailures.push(reason))")
        await select_agent(page, 'Research Admin')
        await open_saved(page, 'Cut character')
        card = page.get_by_text('echo cut ? off')
        await card.first.click()
        await playwright.expect(card).to_have_count(2)  # the title and the opened content
        message = page.get_by_label('Message', exact=True)
        await message.evaluate("el => { el.value = 'typed \\ud83d here'; el.dispatchEvent(new Event('input', {bubbles: true})) }")
        await page.get_by_role('button', name='Send', exact=True).click()
        await page.locator('.messages').get_by_text('typed ? here', exact=True).wait_for()
        await page.get_by_text('The research VM is running.', exact=False).wait_for()
        assert await page.evaluate('window.socket.connected && socketFailures.length === 0')
        await browser.close()

"""When a browser test fails, save what the browser saw into the test's directory (browser.yaml uploads it):
failure.log (console, page errors, failed requests, navigations, websocket traffic), and per browser context a
screenshot, the HTML, a DOM state dump and a Playwright trace. Nothing is written for passing tests."""

import asyncio
import collections
import json
import time

import pytest
from playwright.async_api import Browser
from playwright.async_api._context_manager import PlaywrightContextManager

# What decides whether a click lands: sockets, overlays, and where each tree node is and what covers it.
STATE_JS = """() => {
  const name = e => e && (e.tagName + (e.id ? '#' + e.id : '') + ' ' + (e.getAttribute('class') || '')).slice(0, 160);
  const box = e => { const r = e.getBoundingClientRect(); return [r.x, r.y, r.width, r.height].map(Math.round); };
  const all = selector => [...document.querySelectorAll(selector)];
  const hit = e => { const r = e.getBoundingClientRect(); return name(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)); };
  return {now: Date.now() / 1000, url: location.href, viewport: [innerWidth, innerHeight], visibility: document.visibilityState,
    socket: [window.socket?.connected, window.did_handshake], active: name(document.activeElement),
    drawers: all('.q-drawer').map(e => [name(e), box(e)]),
    inputs: all('input[aria-label]').map(e => [e.getAttribute('aria-label'), e.value]),
    tree: all('.q-tree span').filter(e => e.textContent.trim()).map(e => [e.textContent.trim(), box(e), e.getClientRects().length, hit(e)]),
    overlays: all('.q-dialog, .q-menu, .q-notification, #popup:not([aria-hidden="true"])').map(
      e => [name(e), box(e), e.textContent.trim().slice(0, 120)]),
    scrolled: all('*').filter(e => e.scrollTop || e.scrollLeft).map(e => [name(e), e.scrollTop, e.scrollLeft])};
}"""


@pytest.fixture(autouse=True)
def browser_evidence(monkeypatch, tmp_path):
    contexts, log = [], collections.deque(maxlen=2000)

    def note(kind, detail):
        detail = str(detail)
        if detail.startswith('42["update",'):  # which elements changed matters more than their first 300 characters
            detail = 'update ' + ' '.join(f'{key}:{value["tag"] if value else "deleted"}'
                                          for key, value in json.loads(detail[2:])[1].items() if key != '_id')
        log.append(f'{time.time():.3f} {kind} {detail[:600]}')

    def watch_socket(socket):
        note('websocket open', socket.url)
        socket.on('framesent', lambda data: note('sent', data))
        socket.on('framereceived', lambda data: note('received', data))
        socket.on('close', lambda _: note('websocket close', socket.url))

    def watch_page(page):
        page.on('websocket', watch_socket)
        page.on('pageerror', lambda error: note('pageerror', error))
        page.on('framenavigated', lambda frame: frame == page.main_frame and note('navigated', frame.url))

    async def watch_context(context):
        contexts.append(context)
        context.on('console', lambda message: note('console ' + message.type, message.text))
        context.on('requestfailed', lambda request: note('requestfailed', f'{request.url} {request.failure}'))
        context.on('page', watch_page)
        await context.tracing.start(snapshots=True)

    new_context, new_page = Browser.new_context, Browser.new_page

    async def watched_context(browser, *args, **kwargs):
        context = await new_context(browser, *args, **kwargs)
        await watch_context(context)
        return context

    async def watched_page(browser, *args, **kwargs):
        page = await new_page(browser, *args, **kwargs)
        await watch_context(page.context)
        watch_page(page)
        return page

    async def attempt(what, awaitable):
        try:
            return await asyncio.wait_for(awaitable, 15)
        except Exception as error:  # evidence is best effort and must never hide the test's own failure
            note('evidence failed', f'{what}: {error!r}')

    async def save():
        for number, context in enumerate(contexts):
            for index, page in enumerate(context.pages):
                stem = tmp_path / f'failure-{number}-{index}'
                states = [await attempt('state', page.evaluate(STATE_JS))]
                await asyncio.sleep(0.5)  # a second sample shows whether something is still moving
                states.append(await attempt('state', page.evaluate(STATE_JS)))
                stem.with_suffix('.json').write_text(json.dumps(states, indent=1))
                await attempt('screenshot', page.screenshot(path=f'{stem}.png'))
                if html := await attempt('html', page.content()):
                    stem.with_suffix('.html').write_text(html)
            await attempt('trace', context.tracing.stop(path=tmp_path / f'failure-{number}-trace.zip'))
        (tmp_path / 'failure.log').write_text('\n'.join(log) + '\n')

    leave = PlaywrightContextManager.__aexit__

    async def leave_with_evidence(manager, exc_type, *args):
        if exc_type is not None:  # runs before the browser closes
            await save()
        return await leave(manager, exc_type, *args)

    monkeypatch.setattr(Browser, 'new_context', watched_context)
    monkeypatch.setattr(Browser, 'new_page', watched_page)
    monkeypatch.setattr(PlaywrightContextManager, '__aexit__', leave_with_evidence)

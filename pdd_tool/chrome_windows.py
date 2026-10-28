"""Thread-owned windows in an existing context, with page-scoped UI operations.

Each worker owns its own Playwright connection. Never pass a Playwright object
between threads, create a browser profile, or expose another worker's popups.
"""
from __future__ import annotations

from contextlib import contextmanager
import threading
import time
import uuid

from playwright.sync_api import Page, Locator, ElementHandle, FileChooser

from .core import ToolError
from .ui_guard import UI_LOCK

_CLAIMS = set()
_CLAIM_LOCK = threading.Lock()


def unwrap(value):
    if isinstance(value, FocusObject): return value.raw
    if isinstance(value, list): return [unwrap(v) for v in value]
    if isinstance(value, tuple): return tuple(unwrap(v) for v in value)
    if isinstance(value, dict): return {k: unwrap(v) for k, v in value.items()}
    return value


class FocusObject:
    def __init__(self, raw, owner, page):
        self.raw, self.owner, self.raw_page = raw, owner, page

    @contextmanager
    def ui_transaction(self):
        with UI_LOCK:
            if not self.raw_page.is_closed(): self.raw_page.bring_to_front()
            yield

    def __getattr__(self, name):
        if name == 'context' and isinstance(self.raw, Page): return self.owner.context
        attribute = getattr(self.raw, name)
        if not callable(attribute): return self.owner.wrap(attribute, self.raw_page)
        def call(*args, **kwargs):
            args, kwargs = unwrap(args), unwrap(kwargs)
            # Locator construction is lazy. Long network/hydration waits do not
            # keep the focus mutex, allowing the other windows to make progress.
            if name in {'locator','filter','nth','first','last','get_by_role','get_by_text',
                        'get_by_label','get_by_test_id','get_by_placeholder','wait_for_timeout',
                        'goto','wait_for_load_state','set_default_timeout','is_closed'}:
                result = attribute(*args, **kwargs)
            else:
                with self.ui_transaction(): result = attribute(*args, **kwargs)
            return self.owner.wrap(result, self.raw_page)
        return call


class FocusPage(FocusObject):
    def __init__(self, raw, owner):
        super().__init__(raw, owner, raw)
        self.listeners = {}

    def on(self, event, callback):
        def receive(value): callback(self.owner.wrap(value, self.raw))
        self.listeners[(event, callback)] = receive
        self.raw.on(event, receive)

    def remove_listener(self, event, callback):
        self.raw.remove_listener(event, self.listeners.pop((event, callback), callback))

    @property
    def mouse(self): return FocusObject(self.raw.mouse, self.owner, self.raw)

    @property
    def keyboard(self): return FocusObject(self.raw.keyboard, self.owner, self.raw)


class WindowContext:
    def __init__(self, owner): self.owner = owner

    @property
    def pages(self): return self.owner.pages()

    def new_page(self): return self.owner.new_page()

    def new_cdp_session(self, page): return self.owner.raw_context.new_cdp_session(unwrap(page))


class WindowBrowser:
    def __init__(self, context): self.contexts = [context]


class ChromeWindow:
    def __init__(self, browser, context):
        self.raw_browser, self.raw_context = browser, context
        self.context = WindowContext(self)
        self.browser = WindowBrowser(self.context)
        self.known, self.proxies, self.claims = {}, {}, set()
        self.launcher = None

    def wrap(self, value, page=None):
        if isinstance(value, Page):
            key = id(value)
            if key not in self.proxies: self.proxies[key] = FocusPage(value, self)
            return self.proxies[key]
        if isinstance(value, (Locator, ElementHandle, FileChooser)):
            return FocusObject(value, self, page)
        if isinstance(value, list): return [self.wrap(v, page) for v in value]
        return value

    def pages(self):
        # Only explicit roots and their opener descendants belong to this task.
        # A concurrent worker opening a matching product never enters this list.
        candidates = list(self.raw_context.pages)
        for _ in range(len(candidates)+1):
            added = False
            for page in candidates:
                if id(page) in self.known: continue
                opener = page.opener()
                if opener is not None and id(opener) in self.known:
                    self.adopt(page); added = True
            if not added: break
        return [self.wrap(p) for p in self.known.values() if not p.is_closed()]

    def adopt(self, page):
        page = unwrap(page)
        session = self.raw_context.new_cdp_session(page)
        try: target = session.send('Target.getTargetInfo')['targetInfo']['targetId']
        finally: session.detach()
        with _CLAIM_LOCK:
            if target in _CLAIMS and target not in self.claims:
                raise ToolError('WINDOW_PAGE_BUSY', '该商品页面正由另一个任务处理，未重复操作。')
            _CLAIMS.add(target); self.claims.add(target)
        self.known[id(page)] = page
        return self.wrap(page)

    def _launcher(self):
        if self.launcher is not None: return self.launcher
        url = 'about:blank#pdd-window-' + uuid.uuid4().hex
        session = self.raw_browser.new_browser_cdp_session()
        try:
            params = {'url': url, 'newWindow': True, 'background': False}
            if self.raw_context.pages:
                target_session = self.raw_context.new_cdp_session(self.raw_context.pages[0])
                try: info = target_session.send('Target.getTargetInfo')['targetInfo']
                finally: target_session.detach()
                if info.get('browserContextId'): params['browserContextId'] = info['browserContextId']
            with UI_LOCK: session.send('Target.createTarget', params)
        finally: session.detach()
        deadline = time.monotonic()+10
        while time.monotonic() < deadline:
            for page in self.raw_context.pages:
                if page.url == url:
                    self.launcher = page; self.known[id(page)] = page
                    page.set_content('<title>商品处理窗口</title><a id="new-page" target="_blank" href="about:blank">打开商品页面</a>')
                    return page
            # Dispatch CDP events on this thread's own connection.
            if self.raw_context.pages: self.raw_context.pages[0].wait_for_timeout(50)
        raise ToolError('WINDOW_CREATE_FAILED', '未确认到本任务的新处理窗口，没有操作其他窗口。')

    def new_page(self):
        root = self._launcher()
        # Popups opened by this neutral owned page stay in its Chrome window.
        # No window.open overrides or edits to merchant page scripts are used.
        with UI_LOCK:
            root.bring_to_front()
            with root.expect_popup(timeout=10000) as popup:
                root.locator('#new-page').click()
            page = popup.value
        return self.adopt(page)

    def close(self, keep_pages):
        try:
            with UI_LOCK:
                if not keep_pages:
                    for page in reversed(self.pages()):
                        if not page.raw.is_closed(): page.raw.close()
                elif self.launcher is not None and not self.launcher.is_closed():
                    self.launcher.close()
        finally:
            with _CLAIM_LOCK:
                _CLAIMS.difference_update(self.claims)

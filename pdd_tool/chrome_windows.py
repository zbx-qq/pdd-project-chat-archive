"""Thread-owned windows in an existing context, with page-scoped UI operations.

Each worker owns its own Playwright connection. Never pass a Playwright object
between threads, create a browser profile, or expose another worker's popups.
"""
from __future__ import annotations

from contextlib import contextmanager
import threading
import time
import uuid

from playwright.sync_api import Page, Locator, ElementHandle, FileChooser, Error as PlaywrightError

from .core import ToolError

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
        # Native CDP input is scoped to a page, not the desktop mouse. Lock
        # only this worker's page; reading or filling never steals OS focus.
        with self.owner.page_locks.setdefault(self.raw_page, threading.RLock()):
            yield

    def __getattr__(self, name):
        if name == 'context' and isinstance(self.raw, Page): return self.owner.context
        attribute = getattr(self.raw, name)
        if not callable(attribute): return self.owner.wrap(attribute, self.raw_page)
        def call(*args, **kwargs):
            if name!='close':self.owner.operation_guard()
            args, kwargs = unwrap(args), unwrap(kwargs)
            result = attribute(*args, **kwargs)
            return self.owner.wrap(result, self.raw_page)
        return call


class FocusPage(FocusObject):
    def __init__(self, raw, owner):
        super().__init__(raw, owner, raw)
        self.listeners = {}

    def on(self, event, callback):
        def receive(value):
            # Popup events prove ownership even when noopener strips the
            # regular opener metadata or Chrome uses another native window.
            wrapped=self.owner.adopt(value) if event=='popup' else self.owner.wrap(value,self.raw)
            callback(wrapped)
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
    def __init__(self, browser, context, *, operation_guard=None):
        self.raw_browser, self.raw_context = browser, context
        self.operation_guard=operation_guard or (lambda:None)
        self.context = WindowContext(self)
        self.browser = WindowBrowser(self.context)
        self.known, self.proxies, self.claims = {}, {}, set()
        self.launcher = None
        self.window_id = None
        self.window_ids = set()
        self.existing_pages = set(context.pages)
        self.target_info, self.foreign_windows = {}, set()
        self.page_locks = {}

    def _target_info(self, page):
        if page not in self.target_info:
            session = self.raw_context.new_cdp_session(page)
            try: self.target_info[page] = session.send('Target.getTargetInfo')['targetInfo']
            finally: session.detach()
        return self.target_info[page]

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
        # Explicit roots, opener descendants and new pages in our own native
        # window belong to this task. noopener pages can lose Page.opener(), so
        # use browser target ancestry/window IDs, never a matching URL alone.
        candidates = list(self.raw_context.pages)
        for _ in range(len(candidates)+1):
            added = False
            for page in candidates:
                if id(page) in self.known or page in self.existing_pages or page.is_closed(): continue
                try:
                    opener = page.opener()
                    info = self._target_info(page)
                    belongs = (opener is not None and id(opener) in self.known) or info.get('openerId') in self.claims
                    if not belongs and self.window_ids and page not in self.foreign_windows:
                        session = self.raw_context.new_cdp_session(page)
                        try: belongs = session.send('Browser.getWindowForTarget')['windowId'] in self.window_ids
                        finally: session.detach()
                        if not belongs: self.foreign_windows.add(page)
                    if belongs:
                        self.adopt(page); added = True
                except PlaywrightError:
                    # Another independent worker may close its own page while
                    # this connection inspects target metadata. Ignore that
                    # closed foreign page, never swallow a browser disconnect.
                    if page.is_closed() and self.raw_browser.is_connected():continue
                    raise
            if not added: break
        return [self.wrap(p) for p in self.known.values() if not p.is_closed()]

    def adopt(self, page):
        page = unwrap(page)
        target = self._target_info(page)['targetId']
        with _CLAIM_LOCK:
            if target in _CLAIMS and target not in self.claims:
                raise ToolError('WINDOW_PAGE_BUSY', '该商品页面正由另一个任务处理，未重复操作。')
            _CLAIMS.add(target); self.claims.add(target)
        self.known[id(page)] = page
        if self.launcher is not None:
            # Chrome can place an explicitly owned popup in a separate native
            # window. Its descendants must still be discoverable without an
            # opener reference; the neutral launcher is not always that window.
            session = self.raw_context.new_cdp_session(page)
            try: self.window_ids.add(session.send('Browser.getWindowForTarget')['windowId'])
            finally: session.detach()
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
            session.send('Target.createTarget', params)
        finally: session.detach()
        deadline = time.monotonic()+10
        while time.monotonic() < deadline:
            for page in self.raw_context.pages:
                if page.url == url:
                    self.launcher = page
                    self.adopt(page)
                    target_session = self.raw_context.new_cdp_session(page)
                    try: self.window_id = target_session.send('Browser.getWindowForTarget')['windowId']
                    finally: target_session.detach()
                    page.set_content('<title>商品处理窗口</title><a id="new-page" target="_blank" href="about:blank">打开商品页面</a>')
                    return page
            # Dispatch CDP events on this thread's own connection.
            if self.raw_context.pages: self.raw_context.pages[0].wait_for_timeout(50)
        raise ToolError('WINDOW_CREATE_FAILED', '未确认到本任务的新处理窗口，没有操作其他窗口。')

    def new_page(self):
        self.operation_guard()
        root = self._launcher()
        # Popups opened by this neutral owned page stay in its Chrome window.
        # This link belongs to our own blank launcher, not the merchant page.
        # Dispatch it once without click actionability/animation-frame waits:
        # the launcher can remain a background tab when a retry starts.
        with root.expect_popup(timeout=10000) as popup:
            root.locator('#new-page').evaluate('link => link.click()', timeout=5000)
        page = popup.value
        return self.adopt(page)

    def close(self, keep_pages):
        try:
            if not keep_pages:
                for page in reversed(self.pages()):
                    if not page.raw.is_closed(): page.raw.close()
            elif self.launcher is not None and not self.launcher.is_closed():
                self.launcher.close()
        finally:
            with _CLAIM_LOCK:
                _CLAIMS.difference_update(self.claims)

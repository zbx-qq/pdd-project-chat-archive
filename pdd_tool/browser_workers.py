"""Persistent thread-owned Chrome clients; never close the user's browser."""
from concurrent.futures import Future
from contextlib import contextmanager
import queue
import threading

from .browser_attach import connected_browser


class _Worker:
    def __init__(self, owner, index):
        self.owner = owner
        self.queue = queue.Queue()
        self.manager = self.browser = self.endpoint = None
        self.thread = threading.Thread(target=self.run, name=f'pdd-window-{index+1}', daemon=True)
        self.thread.start()

    def disconnect(self):
        manager, self.manager = self.manager, None
        self.browser = self.endpoint = None
        if manager is not None:
            manager.__exit__(None, None, None)  # disconnect only, no Browser.close()

    @contextmanager
    def connection(self, endpoint):
        if self.browser is not None and (endpoint != self.endpoint or not self.browser.is_connected()):
            self.disconnect()
        if self.browser is None:
            manager = self.owner.connector(endpoint)
            browser = manager.__enter__()
            self.manager, self.browser, self.endpoint = manager, browser, endpoint
        yield self.browser
        # Batch adapters release their windows/pages, but keep this client for
        # the next job on the same thread. Never share Playwright across threads.

    def pump(self):
        if self.browser is None:
            return
        try:
            if not self.browser.is_connected():
                return
            pages = [p for c in self.browser.contexts for p in c.pages if not p.is_closed()]
            if pages:
                pages[0].wait_for_timeout(20)
            else:
                session = self.browser.new_browser_cdp_session()
                try:
                    session.send('Browser.getVersion')
                finally:
                    session.detach()
        except Exception:
            # Idle observation never reconnects or operates on a page. A later
            # explicit task checks the connection before borrowing it again.
            pass

    def run(self):
        self.owner.local.worker = self
        try:
            while True:
                try:
                    request = self.queue.get(timeout=.1)
                except queue.Empty:
                    self.pump()
                    continue
                if request is None:
                    return
                function, future = request
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    future.set_result(function())
                except BaseException as error:
                    future.set_exception(error)
        finally:
            self.disconnect()


class BrowserWorkers:
    """Fixed slots keep both Python threads and their CDP clients across jobs."""
    def __init__(self, maximum=5, connector=None):
        self.maximum = maximum
        self.connector = connector or connected_browser
        self.local = threading.local()
        self.lock = threading.Lock()
        self.workers = {}
        self.closed = False

    def submit(self, index, function):
        if not 0 <= index < self.maximum:
            raise ValueError('Worker index outside the configured limit')
        with self.lock:
            if self.closed:
                raise RuntimeError('Browser workers are closed')
            if index not in self.workers:
                self.workers[index] = _Worker(self, index)
            future = Future()
            self.workers[index].queue.put((function, future))
            return future

    @contextmanager
    def connection(self, endpoint):
        worker = getattr(self.local, 'worker', None)
        if worker is None:
            raise RuntimeError('Chrome connection must be borrowed on its owning worker')
        with worker.connection(endpoint) as browser:
            yield browser

    def close(self):
        with self.lock:
            if not self.closed:
                self.closed = True
                for worker in self.workers.values():
                    worker.queue.put(None)
            workers = list(self.workers.values())
        for worker in workers:
            if worker.thread is not threading.current_thread():
                worker.thread.join()

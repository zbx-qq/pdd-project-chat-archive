"""Short focus transactions shared by the five original-Chrome workers."""
from contextlib import contextmanager
import threading
from functools import wraps

UI_LOCK = threading.RLock()
WINDOW_SLOTS = threading.BoundedSemaphore(5)


@contextmanager
def ui_transaction(page):
    # Plain Playwright pages (CLI/tests) need no concurrency wrapper.
    transaction = getattr(type(page), 'ui_transaction', None)
    if transaction is None:
        yield
    else:
        with page.ui_transaction():
            yield


def ui_operation(function):
    @wraps(function)
    def run(page, *args, **kwargs):
        with ui_transaction(page):
            return function(page, *args, **kwargs)
    return run

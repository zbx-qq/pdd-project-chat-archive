"""Per-attempt diagnostic paths, isolated between concurrent worker threads."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_folder = ContextVar('merchant_diagnostic_folder', default=None)


def diagnostic_folder(default):
    return Path(_folder.get() or default)


@contextmanager
def diagnostic_scope(folder):
    token = _folder.set(Path(folder))
    try:
        yield
    finally:
        _folder.reset(token)

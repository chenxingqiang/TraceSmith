"""Operation markers for a process running under the MACA capture collector."""

import ctypes
from contextlib import contextmanager


def _api():
    lib = ctypes.CDLL(None)
    try:
        push = lib.maca_capture_push
        pop = lib.maca_capture_pop
    except AttributeError as e:
        raise RuntimeError('libmaca-capture.so is not loaded in this process') from e
    push.argtypes = [ctypes.c_char_p]
    push.restype = ctypes.c_uint64
    pop.argtypes = [ctypes.c_uint64]
    pop.restype = ctypes.c_int
    return push, pop


@contextmanager
def operation(name):
    push, pop = _api()
    token = push(str(name).encode())
    if not token:
        raise RuntimeError('MACA capture not active')
    try:
        yield token
    finally:
        if pop(token):
            raise RuntimeError('Unbalanced MACA capture operation')


def stop_capture():
    """Stop capture. Call after the last GPU work and before runtime teardown."""
    lib = ctypes.CDLL(None)
    stop = lib.maca_capture_stop
    stop.argtypes = []
    stop.restype = ctypes.c_int
    if stop():
        raise RuntimeError('MACA capture stop failed')

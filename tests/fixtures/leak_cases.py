"""반복 검사의 정답 모음. leak_*는 새고, ok_*는 새지 않는다. limit_*는 구분하기 어려운 경우다.

원인이 되는 할당 줄에는 LEAK 표시를 붙였다.
"""
import collections
import ctypes
import functools
import json
import logging
import random
import re
import sqlite3
import tempfile
import threading

KB = 1024
libc = ctypes.CDLL("msvcrt") if hasattr(ctypes, "WinDLL") else ctypes.CDLL(None)
libc.malloc.restype = ctypes.c_void_p
libc.malloc.argtypes = [ctypes.c_size_t]
libc.memset.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t]
libc.free.argtypes = [ctypes.c_void_p]

count = 0
items, table, handlers, held = [], {}, [], []
recent = collections.deque(maxlen=10)


def tick():
    global count
    count += 1
    return count


def leak_list():
    items.append(bytearray(20 * KB))  # LEAK


def leak_dict_new_keys():
    table[f"user-{tick()}"] = list(range(1000))  # LEAK


@functools.lru_cache(maxsize=None)
def _unbounded(n):
    return bytes(10 * KB + n)  # LEAK


def leak_unbounded_cache():
    _unbounded(tick())


def leak_event_handler():
    state = bytearray(30 * KB)  # LEAK
    handlers.append(lambda: len(state))


class Node:
    everyone = []

    def __init__(self):
        self.data = [0.0] * 2000  # LEAK
        Node.everyone.append(self)


def leak_class_registry():
    Node()


def leak_small():
    items.append("x" * (2 * KB) + str(tick()))  # LEAK


def leak_every_fifth():
    if tick() % 5 == 0:
        items.append(bytearray(100 * KB))  # LEAK


def leak_with_noise():
    junk = [bytearray(random.randrange(1, 500) * KB) for _ in range(5)]
    items.append(bytearray(8 * KB))  # LEAK
    return len(junk)


def leak_logger():
    logger = logging.getLogger(f"job-{tick()}")  # LEAK
    for _ in range(10):
        logger.addHandler(logging.StreamHandler())  # LEAK


def leak_connection():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE t (x)")
    held.append((db, bytearray(5 * KB)))  # LEAK


def leak_native():
    p = libc.malloc(300 * KB)
    libc.memset(p, 1, 300 * KB)


def leak_thread():
    stop = threading.Event()
    data = bytearray(40 * KB)  # LEAK
    threading.Thread(target=lambda: (stop.wait(), len(data)), daemon=True).start()


def ok_compute():
    sum(len(str(i)) for i in range(20000))


def ok_large_temporary():
    len([bytearray(1000 * KB) for _ in range(20)])


def ok_random_temporary():
    len([bytearray(random.randrange(1, 900) * KB) for _ in range(10)])


def ok_deque():
    recent.append(bytearray(50 * KB))


@functools.lru_cache(maxsize=15)
def _bounded(n):
    return bytes(20 * KB + n)


def ok_bounded_cache():
    _bounded(tick())


def ok_cycle():
    a, b = {"d": bytearray(50 * KB)}, {}
    a["b"], b["a"] = b, a


def ok_native_freed():
    p = libc.malloc(300 * KB)
    libc.memset(p, 1, 300 * KB)
    libc.free(p)


def ok_batch_then_clear():
    items.append(bytearray(50 * KB))
    if len(items) >= 10:
        items.clear()


def ok_file():
    with tempfile.TemporaryFile() as f:
        f.write(b"x" * 100 * KB)


def ok_json():
    json.loads(json.dumps({str(i): [i] * 10 for i in range(2000)}))


def ok_thread_joined():
    t = threading.Thread(target=ok_compute)
    t.start()
    t.join()


def ok_regex():
    re.compile(f"a{tick() % 7}b+").search("aaab" * 100)


def ok_lazy_load():
    if not held:
        held.append(bytearray(5000 * KB))


def ok_cache_filling_40():
    table[tick() % 40] = bytearray(20 * KB)


def ok_overwrite():
    table["last"] = bytearray(random.randrange(100, 200) * KB)


def limit_large_bounded_cache():
    """상한이 1000개라 90회 안에는 누수와 구분되지 않는다."""
    table[tick() % 1000] = bytearray(20 * KB)


def limit_tiny_leak():
    """반복당 약 100바이트로, 최소 기준보다 작다."""
    items.append(tick() * 10**40)

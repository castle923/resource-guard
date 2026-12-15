"""Linux(WSL 포함)에서만 생기는 상황."""
import os
import subprocess
import sys
import time

import psutil
import pytest

from resource_guard import processes

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux 전용")


def test_start_time_survives_clock_adjustment(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    me = psutil.Process()
    processes._boot_time.cache_clear()
    try:
        before = processes.start_time(me)
        assert abs(before - me.create_time()) < 1.5
        processes._boot_time.cache_clear()  # 다른 프로세스가 나중에 읽는 상황
        monkeypatch.setattr(psutil, "boot_time", lambda: 1.0)
        assert processes.start_time(me) == before
        assert processes.is_alive(os.getpid(), before)
    finally:
        processes._boot_time.cache_clear()


def test_zombie_is_not_alive():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    started = processes.start_time(psutil.Process(p.pid))
    deadline = time.time() + 10
    while psutil.Process(p.pid).status() != psutil.STATUS_ZOMBIE and time.time() < deadline:
        time.sleep(0.05)
    assert not processes.is_alive(p.pid, started)
    p.wait()

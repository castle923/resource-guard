"""정리 기능 시험. 이 시험이 띄운 프로세스만 대상으로 한다."""
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import psutil
import pytest

from resource_guard import audit, cleaner, jupyter, scan
from resource_guard.processes import Proc, link_children, start_time
from resource_guard.store import Store

FIX = Path(__file__).resolve().parent / "fixtures"


def kill_tree(pid):
    try:
        root = psutil.Process(pid)
        procs = [*root.children(recursive=True), root]
    except psutil.Error:
        return
    for p in procs:
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(procs, timeout=5)


@pytest.fixture
def kernel(tmp_path):
    """부모가 끝난 커널을 띄우는 함수."""
    pids = []

    def start(name, busy=False):
        from jupyter_client import BlockingKernelClient

        conn = str(tmp_path / f"kernel-{name}.json")
        out = subprocess.run(
            [sys.executable, str(FIX / "kernel_host.py"), conn, "exit"], capture_output=True, text=True, timeout=30
        )
        pid = int(out.stdout)
        pids.append(pid)
        c = BlockingKernelClient(connection_file=conn)
        c.load_connection_file()
        c.start_channels(stdin=False, hb=False)
        c.wait_for_ready(timeout=60)
        if busy:
            c.execute("while True: pass")
            time.sleep(0.5)
        c.stop_channels()
        time.sleep(0.5)
        return pid

    yield start
    for pid in pids:
        kill_tree(pid)


def find(data, pid, protect=()):
    with Store(data) as store:
        return next((c for c in cleaner.candidates(store, list(protect)) if c["pid"] == pid), None)


def actions(data):
    with Store(data) as store:
        return store.db.execute("SELECT pid, type, method, result FROM actions ORDER BY id").fetchall()


def test_only_approved_kernel_is_stopped(tmp_path, kernel):
    a, b = kernel("a"), kernel("b")
    target = find(tmp_path, a)
    assert target["kind"] == "orphan" and target["execution"] == "idle" and not target["blocked"]
    (r,) = cleaner.clean(tmp_path, [target["code"]])
    assert r["ok"] and r["method"] == "request"  # 강제 종료가 아니라 커널이 스스로 끝남
    assert not psutil.pid_exists(a) and psutil.pid_exists(b)
    assert actions(tmp_path) == [(a, "orphan", "request", "종료함")]


def test_busy_kernel_is_shown_as_no_reply_and_can_be_stopped(tmp_path, kernel):
    pid = kernel("busy", busy=True)
    target = find(tmp_path, pid)
    assert target["execution"] == "no_reply"
    (r,) = cleaner.clean(tmp_path, [target["code"]])
    assert r["ok"] and not psutil.pid_exists(pid)


def test_kernel_that_started_working_after_approval_is_kept(tmp_path, kernel):
    from jupyter_client import BlockingKernelClient

    pid = kernel("later")
    target = find(tmp_path, pid)
    c = BlockingKernelClient(connection_file=str(tmp_path / "kernel-later.json"))
    c.load_connection_file()
    c.start_channels(stdin=False, hb=False)
    c.execute("while True: pass")
    time.sleep(1)
    c.stop_channels()
    time.sleep(0.5)
    (r,) = cleaner.clean(tmp_path, [target["code"]])
    assert not r["ok"] and psutil.pid_exists(pid)
    assert actions(tmp_path) == []


def test_kernel_that_got_connected_after_approval_is_kept(tmp_path, kernel):
    from jupyter_client import BlockingKernelClient

    pid = kernel("conn")
    target = find(tmp_path, pid)
    c = BlockingKernelClient(connection_file=str(tmp_path / "kernel-conn.json"))
    c.load_connection_file()
    c.start_channels(stdin=False, hb=False)
    c.wait_for_ready(timeout=30)
    try:
        (r,) = cleaner.clean(tmp_path, [target["code"]])
        assert not r["ok"] and psutil.pid_exists(pid)
    finally:
        c.stop_channels()


def test_protected_and_broken_config_stop_nothing(tmp_path, kernel):
    pid = kernel("keep")
    code = find(tmp_path, pid)["code"]
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"protect": ["kernel-keep.json", "x/kernel-none"]}))
    assert find(tmp_path, pid, cleaner.load_config(tmp_path)["protect"])["blocked"] is None  # 경로가 아니면 이름만 비교
    config.write_text(json.dumps({"protect": ["/kernel-keep.json"]}))
    (r,) = cleaner.clean(tmp_path, [code])
    assert not r["ok"] and "보호" in r["result"]
    for broken in ("{", '{"protect": "python.exe"}', '{"protect": [""]}', '{"auto_clean": "on"}'):
        config.write_text(broken)
        with pytest.raises(ValueError):
            cleaner.clean(tmp_path, [code])
    assert psutil.pid_exists(pid)


def test_arbitrary_pid_is_refused(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        for code in (str(p.pid), f"{p.pid}-0000000000", "", "*"):
            assert not cleaner.clean(tmp_path, [code])[0]["ok"]
        assert p.poll() is None and actions(tmp_path) == []
    finally:
        kill_tree(p.pid)


LEFT = (
    "import subprocess, sys, time;"
    "c = subprocess.Popen([sys.executable, '-c', 'import time; x = bytearray(b\"1\") * 30_000_000; time.sleep(90)'],"
    " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL);"
    "print(c.pid, flush=True); time.sleep(90)"
)
HOST = (
    "import subprocess, sys;"
    "p = subprocess.Popen([sys.executable, '-c', sys.argv[1]], stdout=subprocess.PIPE,"
    " stderr=subprocess.DEVNULL, text=True);"
    "print(p.pid, p.stdout.readline().strip(), flush=True)"
)


@pytest.fixture
def leftover():
    out = subprocess.run([sys.executable, "-c", HOST, LEFT], capture_output=True, text=True, timeout=30)
    root, child = map(int, out.stdout.split())
    yield root, child
    kill_tree(root)
    kill_tree(child)


def test_leftover_is_stopped_with_its_children(tmp_path, leftover):
    root, child = leftover
    assert find(tmp_path, root) is None  # 장부에 없으면 대상이 아니다
    with Store(tmp_path) as store:
        rows = [(p, start_time(psutil.Process(p)), "python.exe", 999999, 1.0, "gone") for p in (root, child)]
        store.add_processes(rows)
    target = find(tmp_path, root)
    assert target["kind"] == "leftover" and child in {p for p, _ in target["members"]}
    assert find(tmp_path, child) is None  # 부모와 겹치는 항목은 하나로 보여 준다
    (r,) = cleaner.clean(tmp_path, [target["code"]])
    assert r["ok"] and not psutil.pid_exists(root) and not psutil.pid_exists(child)


def test_process_of_live_session_is_not_a_target(tmp_path, leftover):
    root, _ = leftover
    me = psutil.Process(root)
    with Store(tmp_path) as store:
        store.add_processes([(root, start_time(me), "python.exe", root, start_time(me), "live")])
        store.start_session("live", root, start_time(me), "x")
    assert find(tmp_path, root) is None


def test_code_changes_with_members_start_time_and_state():
    def procs(started):
        return {1: Proc(1, 0, started, "a", [], 1, 1.0), 2: Proc(2, 1, 9.0, "b", [], 1, 1.0)}

    base = cleaner._code("orphan", 1, [1], "idle", procs(5.0))
    assert base == cleaner._code("orphan", 1, [1], "idle", procs(5.0))
    assert len({
        base, cleaner._code("orphan", 1, [1, 2], "idle", procs(5.0)), cleaner._code("orphan", 1, [1], "idle", procs(5.1)),
        cleaner._code("orphan", 1, [1], "no_reply", procs(5.0)), cleaner._code("leftover", 1, [1], "idle", procs(5.0)),
    }) == 5


def test_system_claude_and_self_are_protected():
    me = psutil.Process()
    procs = {
        4: Proc(4, 0, 1.0, "System", None, 1, 1.0),
        50: Proc(50, 0, 1.0, "lsass.exe", None, 1, 1.0),
        51: Proc(51, 0, 1.0, "claude.exe", [], 1, 1.0),
        me.pid: Proc(me.pid, me.ppid(), start_time(me), me.name(), me.cmdline(), 1, 1.0),
    }
    link_children(procs)
    shielded = cleaner.shielded_pids(procs, [])
    assert {me.pid, me.ppid()} <= shielded
    for pid in (*procs, 123456789):
        assert cleaner.protected_reason(pid, procs, shielded, []), pid
    assert cleaner.protected_reason(me.pid, procs, set(), []) is None  # 나머지 규칙은 통과하는 대조군
    reused = {me.pid: Proc(me.pid, 0, 1.0, me.name(), [], 1, 1.0)}
    assert cleaner.protected_reason(me.pid, reused, set(), []) == "프로세스가 바뀜"


def test_idle_kernel_is_stopped_through_its_server(tmp_path, monkeypatch):
    """서버가 관리하는 커널은 서버에 요청해야 다시 살아나지 않는다."""
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("JUPYTER_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(scan, "IDLE_MINUTES", 0)
    # 시험 프로세스의 자식이면 보호 규칙에 걸리므로, 띄운 프로세스가 먼저 끝나게 한다.
    launch = (
        "import subprocess, sys; q = subprocess.DEVNULL;"
        "print(subprocess.Popen([sys.executable, *sys.argv[1:]], stdin=q, stdout=q, stderr=q).pid)"
    )
    server = int(subprocess.run(
        [sys.executable, "-c", launch, "-m", "jupyter_server", "--no-browser", "--port=0",
         f"--ServerApp.root_dir={tmp_path}"],
        env={**os.environ, "JUPYTER_TOKEN": secrets.token_hex(16)}, capture_output=True, text=True, timeout=30,
    ).stdout)
    try:
        deadline = time.time() + 60
        while not (files := list(runtime.glob("jpserver-*.json"))) and time.time() < deadline:
            time.sleep(0.3)
        time.sleep(1)
        info = json.loads(files[0].read_text())

        def call(method):
            req = urllib.request.Request(
                info["url"] + "api/kernels", data=b"{}" if method == "POST" else None, method=method,
                headers={"Authorization": f"token {info['token']}"},
            )
            return json.load(urllib.request.urlopen(req, timeout=60))

        keep, stop = call("POST")["id"], call("POST")["id"]
        target = None
        deadline = time.time() + 30
        while target is None and time.time() < deadline:
            time.sleep(1)
            with Store(tmp_path) as store:
                target = next((c for c in cleaner.candidates(store, []) if c["kernel_id"] == stop), None)
        (r,) = cleaner.clean(tmp_path, [target["code"]])
        assert r["ok"] and r["method"] == "server"
        time.sleep(4)  # 서버의 자동 재시작 검사 주기를 넘긴다
        assert [k["id"] for k in call("GET")] == [keep]
        assert psutil.pid_exists(server)
    finally:
        kill_tree(server)


def kernel_row(**change):
    return {
        "pid": 1, "started": 1.0, "pids": [1], "status": "orphan", "complete": True,
        "private_bytes": 1, "vram_bytes": 0, **change,
    }


def test_record_mode_needs_every_condition(tmp_path, monkeypatch):
    now = 1_000_000.0
    key = {(1, 1.0)}
    monkeypatch.setattr(jupyter, "probe_state", lambda conn: "idle")
    with Store(tmp_path) as store:
        store.add_samples([(int(now - 3700), 1, 1.0, 1, 10.0, 0), (int(now), 1, 1.0, 1, 10.5, 0)])
        for change, ended in [
            ({"status": "review"}, key), ({"complete": False}, key), ({"private_bytes": None}, key),
            ({"private_bytes": 2 * 1024**3}, key), ({"vram_bytes": None}, key), ({"vram_bytes": 5}, key),
            ({"pids": [1, 2]}, key), ({}, set()),
        ]:
            audit.record(store, [kernel_row(**change)], {}, ended, now)
            assert store.audits() == [], change
        monkeypatch.setattr(jupyter, "probe_state", lambda conn: "no_reply")
        audit.record(store, [kernel_row()], {}, key, now)
        assert store.audits() == []
        monkeypatch.setattr(jupyter, "probe_state", lambda conn: "idle")
        for _ in range(2):
            audit.record(store, [kernel_row()], {}, key, now)
        assert len(store.audits()) == 1
        assert store.mark_audit(1, "ok") and not store.mark_audit(9, "ok")


def test_quiet_for():
    now = 10_000.0
    row = lambda ago, cpu: {"at": now - ago, "cpu_seconds": cpu}  # noqa: E731
    assert audit.quiet_for([row(3600, 1), row(0, 2)], now)
    assert not audit.quiet_for([row(3600, 1), row(0, 100)], now)
    assert not audit.quiet_for([row(3000, 1), row(0, 1)], now)  # 관찰 시간이 부족함
    assert not audit.quiet_for([], now)


def test_error_bound_matches_design():
    assert [round(audit.error_bound(n, 0)) for n in (50, 100, 300)] == [6, 3, 1]
    assert audit.error_bound(0, 0) is None and audit.error_bound(10, 1) is None


def test_stray_runtime_is_listed_and_stopped(tmp_path, leftover, monkeypatch):
    from resource_guard import runtimes

    root, child = leftover
    assert find(tmp_path, root) is None  # 시작한 지 30분이 안 됨
    monkeypatch.setattr(runtimes, "STRAY_MINUTES", 0)
    monkeypatch.setattr(runtimes, "IDLE_CPU_PERCENT", 50)  # 시작할 때 쓴 CPU는 보지 않는다
    target = find(tmp_path, root)
    assert target["kind"] == "runtime_stray" and child in {p for p, _ in target["members"]}
    assert find(tmp_path, child) is None
    assert find(tmp_path, root, protect=[target["name"]])["blocked"] == "사용자가 보호한 프로세스"
    (r,) = cleaner.clean(tmp_path, [target["code"]])
    assert r["ok"] and not psutil.pid_exists(root) and not psutil.pid_exists(child)
    assert actions(tmp_path)[-1][:2] == (root, "runtime_stray")

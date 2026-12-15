"""샘플러와 훅 시험. 가짜 Claude 프로세스를 띄워 세션이 끝나는 상황을 만든다."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from resource_guard import sampler
from resource_guard.processes import Proc, link_children, start_time
from resource_guard.session import summarize
from resource_guard.store import Store

ROOT = Path(__file__).resolve().parent.parent
# 30MB를 쓰는 자식을 하나 띄우고 기다리는 가짜 Claude
FAKE = (
    "import subprocess, sys, time;"
    "p = subprocess.Popen([sys.executable, '-c', 'import time; x = bytearray(b\"1\") * 30_000_000; time.sleep(120)']);"
    "print(p.pid, flush=True); time.sleep(120)"
)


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


def run_sampler(data, grace=3.0):
    return subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "rg.py"), "--data", str(data),
         "sampler", "--interval", "1", "--grace", str(grace)]
    )


def wait_until(check, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.2)
    return False


@pytest.fixture
def fake_claude(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", FAKE], stdout=subprocess.PIPE, text=True)
    child = int(p.stdout.readline())
    # 가상환경에서는 실행기 아래에 실제 Python이 한 단계 더 있다.
    yield p, child
    kill_tree(child)
    kill_tree(p.pid)


def test_crashed_session_stops_sampler_and_reports_leftover(tmp_path, fake_claude):
    claude, child = fake_claude
    with Store(tmp_path) as store:
        store.start_session("s", claude.pid, start_time(psutil.Process(claude.pid)), "x")
        worker = run_sampler(tmp_path)
        try:
            assert wait_until(lambda: any(r[0] == child for r in store.ledger()))
            # 세션이 살아 있으면 남은 프로세스가 아니다. PC에 원래 있던 고아 커널은 상관없다.
            assert all(kind != "leftover" for _, _, kind, _ in store.findings())
            time.sleep(4)
            assert worker.poll() is None  # 유예 시간이 지나도 세션이 있으면 계속 돈다

            # 종료 훅 없이 죽는다. 자식은 남긴다.
            middle = [p for p in psutil.Process(child).parents() if p.pid != os.getpid()]
            for p in middle:
                if p.pid == claude.pid or claude.pid in [q.pid for q in p.parents()]:
                    p.kill()
            worker.wait(timeout=20)
            assert worker.returncode == 0
            kinds = {(pid, kind) for pid, _, kind, _ in store.findings()}
            assert any(kind == "leftover" for _, kind in kinds), kinds
            assert store.open_sessions() == []
        finally:
            kill_tree(worker.pid)


def test_only_one_sampler_runs(tmp_path, fake_claude):
    claude, _ = fake_claude
    with Store(tmp_path) as store:
        store.start_session("s", claude.pid, start_time(psutil.Process(claude.pid)), "x")
    first = run_sampler(tmp_path)
    second = None
    try:
        assert wait_until(lambda: sampler.is_running(tmp_path))
        second = run_sampler(tmp_path)
        assert second.wait(timeout=20) == 0
        assert first.poll() is None
    finally:
        kill_tree(first.pid)
        if second:
            kill_tree(second.pid)
    # 강제로 죽어도 잠금이 풀려 다음 샘플러가 뜰 수 있다.
    assert wait_until(lambda: not sampler.is_running(tmp_path), 5)


def test_session_survives_repeated_start(tmp_path):
    with Store(tmp_path) as store:
        store.start_session("s", 10, 1.0, "x")
        store.start_session("s", 10, 1.0, "x")
        assert len(store.open_sessions()) == 1
        store.end_session("s")
        assert store.open_sessions() == []
        store.start_session("s", 11, 2.0, "x")  # 종료 후 재개
        assert store.open_sessions() == [("s", 11, 2.0)]


def test_nested_session_owns_its_processes():
    def proc(pid, ppid, name="x.exe"):
        return Proc(pid, ppid, float(pid), name, [], 1, 1.0)

    procs = {p.pid: p for p in [proc(1, 0), proc(2, 1), proc(3, 2), proc(4, 1), proc(5, 4, "conhost.exe")]}
    link_children(procs)
    rows = sampler.session_processes(procs, [("outer", 1, 1.0), ("inner", 2, 2.0)])
    assert {(r[0], r[5]) for r in rows} == {(3, "inner"), (4, "outer")}


def test_detached_process_joins_its_session_by_id():
    procs = {
        p.pid: p
        for p in [
            Proc(10, 999, 150.0, "python.exe", [], 1, 1.0),  # 부모가 끝남, 세션 ID 일치 → 세션의 것
            Proc(11, 999, 150.0, "python.exe", [], 1, 1.0),  # 세션 ID 없음 (사용자가 띄움)
            Proc(12, 999, 150.0, "python.exe", [], 1, 1.0),  # 기록에 없는 세션
            Proc(13, 1, 150.0, "python.exe", [], 1, 1.0),  # 부모가 살아 있음
            Proc(14, 999, 150.0, "python.exe", [], 1, 1.0),  # 이미 장부에 있음
            Proc(15, 999, 90.0, "python.exe", [], 1, 1.0),  # 세션보다 먼저 시작 (PID 재사용 등)
            Proc(1, 0, 1.0, "explorer.exe", [], 1, 1.0),
        ]
    }
    link_children(procs)
    ids = {10: "s1", 12: "other", 13: "s1", 14: "s1", 15: "s1"}
    rows = sampler.detached_processes(procs, [("s1", 500, 100.0)], {(14, 150.0)}, session_of=ids.get)
    assert rows == [(10, 150.0, "python.exe", 500, 100.0, "s1")]
    # 한 번 본 프로세스는 다시 읽지 않는다
    assert sampler.detached_processes(procs, [("s1", 500, 100.0)], {(14, 150.0)}, session_of=ids.get) == []


def test_reused_claude_pid_is_not_a_session():
    procs = {1: Proc(1, 0, 99.0, "x", [], 1, 1.0), 2: Proc(2, 1, 100.0, "y", [], 1, 1.0)}
    link_children(procs)
    assert sampler.session_processes(procs, [("old", 1, 5.0)]) == []


def test_prune_by_age_and_size(tmp_path):
    now = time.time()
    with Store(tmp_path) as store:
        store.add_samples([(int(now - 8 * 86400), 1, 1.0, 1, 1.0, 0), (int(now), 2, 1.0, 1, 1.0, 0)])
        store.prune(now)
        assert store.sample_stats()[0] == 1
        store.add_samples((int(now) + i, 3, 1.0, i, 1.0, 0) for i in range(20000))
        before = store.used_bytes()
        store.prune(now, max_bytes=before // 2)
        assert store.used_bytes() <= before // 2
        assert store.history(3, 60)[-1]["private_bytes"] == 19999  # 최근 기록은 남는다


def test_history_ignores_previous_owner_of_pid(tmp_path):
    now = int(time.time())
    with Store(tmp_path) as store:
        store.add_samples([(now - 10, 7, 1.0, 111, 1.0, 0), (now, 7, 2.0, 222, 1.0, 0)])
        assert [r["private_bytes"] for r in store.history(7, 60)] == [222]


def test_summary_is_empty_or_short_and_has_no_names():
    assert summarize([]) == ""
    text = summarize([(i, 1.0, "orphan", 1024**2) for i in range(9)] + [(50, 1.0, "leftover", None)])
    assert len(text.splitlines()) == 1
    assert "고아 커널 9개" in text and "외" in text


def hook(mode, data, payload):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "hook.py"), mode, str(data)],
        input=payload, capture_output=True, timeout=30,
    )


def test_hook_never_fails(tmp_path):
    r = hook("start", tmp_path / "none", b"{}")
    out = json.loads(r.stdout)
    assert r.returncode == 0 and "/resource-guard:setup" in out["systemMessage"]
    assert out["systemMessage"] in out["hookSpecificOutput"]["additionalContext"]
    with Store(tmp_path):
        pass
    r = hook("end", tmp_path, b"not json")
    assert (r.returncode, r.stdout, r.stderr) == (0, b"", b"")
    assert (tmp_path / "hook.log").is_file()


def test_end_hook_is_fast_enough(tmp_path):
    with Store(tmp_path) as store:
        store.start_session("s", 10, 1.0, "x")
        begin = time.perf_counter()
        hook("end", tmp_path, json.dumps({"session_id": "s"}).encode())
        assert time.perf_counter() - begin < 1.5  # Claude Code의 종료 훅 기본 제한
        assert store.open_sessions() == []


def test_sampler_is_never_a_leftover(tmp_path):
    sampler_cmd = ["pythonw.exe", "C:\\rg\\scripts\\rg.py", "--data", "C:\\data", "sampler"]
    procs = {
        1: Proc(1, 0, 10.0, "pythonw.exe", sampler_cmd, 1, 0.0),
        2: Proc(2, 0, 10.0, "python.exe", ["python.exe", "server.py"], 1, 0.0),
    }
    with Store(tmp_path) as store:
        store.add_processes([(pid, 10.0, p.name, 999999, 1.0, "gone") for pid, p in procs.items()])
        assert sampler.leftovers(store, procs, []) == [(2, 10.0)]

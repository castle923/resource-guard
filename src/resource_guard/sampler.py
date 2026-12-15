"""PC에 하나만 도는 샘플러. 살아 있는 세션이 없으면 스스로 종료한다."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import audit, gpu, jupyter, leaks
from .processes import Proc, is_alive, parent_of, snapshot, total, tree
from .scan import inspect_kernels
from .store import Store

INTERVAL = 30.0
GRACE = 120.0
LEAK_EVERY = 10  # 누수 판정은 측정 10번마다 한 번
SAMPLE_MIN_BYTES = 100 * 1024**2
LEFTOVER_MIN_BYTES = 20 * 1024**2
# 콘솔을 유지하는 Windows 보조 프로세스
HELPERS = {"conhost.exe", "openconsole.exe"}


class Lock:
    """프로세스가 비정상 종료해도 OS가 풀어 주는 파일 잠금."""

    def __init__(self, path: Path):
        self.file = open(path, "a+b")

    def acquire(self, wait: float = 0.0) -> bool:
        deadline = time.monotonic() + wait
        while True:
            try:
                self.file.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.25)

    def close(self) -> None:
        self.file.close()


def is_running(data: Path) -> bool:
    lock = Lock(data / "sampler.lock")
    try:
        return not lock.acquire()
    finally:
        lock.close()


def spawn(data: Path, script: Path) -> None:
    """훅과 분리해 실행한다. 입출력을 이어 두면 훅이 샘플러를 기다리며 멈춘다."""
    exe = Path(sys.executable)
    if os.name == "nt" and exe.with_name("pythonw.exe").exists():
        exe = exe.with_name("pythonw.exe")
    cmd = [str(exe), str(script), "--data", str(data), "sampler"]
    options = dict(
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, cwd=Path.home(),
    )
    if os.name != "nt":
        subprocess.Popen(cmd, start_new_session=True, **options)
        return
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        # 상위 Job이 끝날 때 함께 종료되지 않게 한다. 허용되지 않으면 일반 방식으로 띄운다.
        subprocess.Popen(cmd, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except OSError:
        subprocess.Popen(cmd, creationflags=flags, **options)


def live_sessions(store: Store) -> list[tuple[str, int, float]]:
    """살아 있는 세션. 종료 훅 없이 죽은 세션은 여기서 닫는다."""
    live = []
    for session in store.open_sessions():
        if is_alive(session[1], session[2]):
            live.append(session)
        else:
            store.end_session(session[0])
    return live


def session_processes(procs: dict[int, Proc], live) -> list[tuple]:
    """세션이 띄운 프로세스. 세션이 겹치면 가장 가까운 세션의 것으로 본다."""
    roots = {s[1]: s for s in live if s[1] in procs and procs[s[1]].started == s[2]}
    own = set(tree(os.getpid(), procs))
    nearest: dict[int, tuple[int, tuple]] = {}
    for root, session in roots.items():
        members = tree(root, procs)
        for pid in members[1:]:
            if pid in roots or pid in own or procs[pid].name.lower() in HELPERS:
                continue
            if pid not in nearest or len(members) < nearest[pid][0]:
                nearest[pid] = (len(members), session)
    return [
        (pid, procs[pid].started, procs[pid].name, claude_pid, claude_started, sid)
        for pid, (_, (sid, claude_pid, claude_started)) in nearest.items()
    ]


_checked: set[tuple[int, float]] = set()  # 환경을 이미 읽어 본 프로세스


def _session_id_of(pid: int) -> str | None:
    """Claude Code 도구가 띄운 프로세스에 붙는 세션 ID. 다른 환경 변수는 읽어 두지 않는다."""
    import psutil

    try:
        return psutil.Process(pid).environ().get("CLAUDE_CODE_SESSION_ID")
    except (psutil.Error, OSError):
        return None


def detached_processes(procs: dict[int, Proc], windows, known: set[tuple[int, float]], session_of=None) -> list[tuple]:
    """부모가 먼저 끝나 세션 트리에서 떨어진 프로세스.

    `(cmd &)`, `Start-Process`처럼 띄운 쪽이 바로 끝나면 트리로는 찾을 수 없다. 부모가 없는
    프로세스만 환경 변수의 세션 ID를 읽어, 기록된 세션과 맞으면 그 세션의 것으로 본다.
    """
    session_of = session_of or _session_id_of
    sessions = {sid: (cpid, cstarted) for sid, cpid, cstarted in windows}
    if not sessions:
        return []
    earliest = min(cstarted for _, cstarted in sessions.values())
    own = set(tree(os.getpid(), procs))
    rows = []
    for proc in procs.values():
        key = (proc.pid, proc.started)
        if key in known or key in _checked or proc.pid in own or proc.started < earliest:
            continue
        if proc.name.lower() in HELPERS or parent_of(proc, procs) is not None:
            continue
        _checked.add(key)  # 환경은 바뀌지 않으므로 한 번만 읽는다
        sid = session_of(proc.pid)
        if sid in sessions and proc.started >= sessions[sid][1]:
            rows.append((proc.pid, proc.started, proc.name, *sessions[sid], sid))
    _checked.intersection_update((p.pid, p.started) for p in procs.values())
    return rows


def is_sampler(proc: Proc) -> bool:
    """샘플러 자신. venv의 pythonw는 실행용 부모와 실제 작업용 자식, 두 프로세스로 돈다."""
    cmd = proc.cmdline or []
    return cmd[-1:] == ["sampler"] and any(arg.endswith("rg.py") for arg in cmd)


def leftovers(store: Store, procs: dict[int, Proc], live) -> list[tuple[int, float]]:
    """띄운 Claude Code가 끝났는데 남아 있는 프로세스. 부모도 남아 있으면 부모만 낸다."""
    in_live = {p for _, root, _ in live for p in tree(root, procs)}
    out, gone = [], []
    for pid, started, claude_pid, claude_started in store.ledger():
        if pid not in procs or procs[pid].started != started:
            gone.append((pid, started))
        elif pid not in in_live and not is_sampler(procs[pid]) and not is_alive(claude_pid, claude_started):
            out.append((pid, started))
    store.forget_processes(gone)
    pids = {pid for pid, _ in out}

    def has_listed_ancestor(pid: int) -> bool:
        seen, parent = {pid}, parent_of(procs[pid], procs)
        while parent is not None and parent.pid not in seen:
            if parent.pid in pids:
                return True
            seen.add(parent.pid)
            parent = parent_of(parent, procs)
        return False

    return [row for row in out if not has_listed_ancestor(row[0])]


def sample_once(store: Store, live, record: bool = True, check_leaks: bool = False) -> None:
    procs = snapshot(0)
    vram = gpu.process_memory()
    now = time.time()
    launched = session_processes(procs, live)
    known = {(row[0], row[1]) for row in launched} | {(pid, started) for pid, started, _, _ in store.ledger()}
    launched += detached_processes(procs, store.all_sessions(), known)
    store.add_processes(launched)

    kernels, _ = inspect_kernels(procs, vram, probe=False)
    kernel_pids = {p for k in kernels for p in k["pids"]}
    found = [
        (k["pid"], k["started"], k["status"], k["private_bytes"])
        for k in kernels
        if k["status"] in ("orphan", "idle")
    ]
    for pid, started in leftovers(store, procs, live):
        size = total(procs[p].private for p in tree(pid, procs))[0]
        if pid not in kernel_pids and size is not None and size >= LEFTOVER_MIN_BYTES:
            found.append((pid, started, "leftover", size))
    if check_leaks:
        suspects = [(x["pid"], x["started"], x["kind"]) for x in leaks.find(store, procs)]
    else:  # 판정하지 않는 회차에는 이전 결과를 유지한다
        suspects = [f[:3] for f in store.findings() if f[2] in ("leak", "vram_leak")]
    for pid, started, kind in suspects:
        if pid in procs and procs[pid].started == started:
            found.append((pid, started, kind, procs[pid].private))
    store.set_findings(found, now)

    watched = {row[0] for row in launched} | kernel_pids
    store.add_samples(
        (int(now), p.pid, p.started, p.private, p.cpu_seconds, None if vram is None else vram.get(p.pid, 0))
        for p in procs.values()
        if p.private is not None and (p.private >= SAMPLE_MIN_BYTES or p.pid in watched)
    )
    if record and any(k["status"] == "orphan" for k in kernels):
        ended = {(pid, started) for pid, started, cp, cs in store.ledger() if not is_alive(cp, cs)}
        audit.record(store, kernels, {k.root: k.connection_file for k in jupyter.find_kernels(procs)}, ended)


def run(data: Path, interval: float = INTERVAL, grace: float = GRACE) -> int:
    # 끝나가는 샘플러와 새 세션이 겹칠 수 있어 잠시 기다린 뒤 포기한다.
    data.mkdir(parents=True, exist_ok=True)
    lock = Lock(data / "sampler.lock")
    if not lock.acquire(wait=10.0):
        return 0
    last_live = time.monotonic()
    rounds = 0
    with Store(data) as store:
        while True:
            begin = time.monotonic()
            try:
                live = live_sessions(store)
                if live:
                    last_live = begin
                elif begin - last_live >= grace:
                    return 0
                sample_once(store, live, _recording(data), check_leaks=rounds % LEAK_EVERY == 0)
                if rounds % 120 == 0:
                    store.prune()
            except Exception:
                _log(data)
                if begin - last_live >= grace:
                    return 1
            rounds += 1
            time.sleep(max(0.1, interval - (time.monotonic() - begin)))


def _recording(data: Path) -> bool:
    from .cleaner import load_config  # 정리기가 샘플러를 쓰므로 순환을 피해 여기서 부른다

    try:
        return load_config(data)["auto_clean"] == "record"
    except (OSError, ValueError):
        return False


def _log(data: Path) -> None:
    path = data / "sampler.log"
    try:
        mode = "w" if path.exists() and path.stat().st_size > 256 * 1024 else "a"
        with open(path, mode, encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S\n") + traceback.format_exc() + "\n")
    except OSError:
        pass

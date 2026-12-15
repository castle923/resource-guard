"""프로세스 조회. 읽지 못한 값은 0이 아니라 None(알 수 없음)으로 둔다."""

from __future__ import annotations

import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import psutil

# 시작 시각 비교 허용 오차(초). 부모와 자식이 거의 동시에 생기는 경우를 위한 것이다.
START_TOLERANCE = 0.05
# Linux에서 부모가 끝난 프로세스를 넘겨받는 프로세스. WSL은 systemd 대신 Relay 등이 받는다.
_REAPER = re.compile(r"^(systemd|init|init[-(].*|SessionLeader|Relay\(.*)$")


@dataclass
class Proc:
    pid: int
    ppid: int
    started: float
    name: str
    cmdline: list[str] | None
    private: int | None
    cpu_seconds: float | None
    cpu_percent: float | None = None  # 논리 코어 1개 = 100
    children: list[int] = field(default_factory=list)


@lru_cache(maxsize=1)
def _boot_time() -> float:
    """이번 부팅에서 처음 본 부팅 시각. 시계를 맞추면 /proc의 값이 바뀌므로 파일에 고정한다."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        folder = Path.home() / ".cache" / "resource-guard"
        path = folder / f"boot-{boot}"
        if not path.exists():
            folder.mkdir(parents=True, exist_ok=True)
            for old in folder.glob("boot-*"):
                if boot not in old.name:
                    old.unlink(missing_ok=True)
            temp = folder / f"boot-{boot}.{os.getpid()}"
            temp.write_text(repr(psutil.boot_time()))
            try:
                os.link(temp, path)  # 동시에 만들면 먼저 만든 값을 쓴다
            except FileExistsError:
                pass
            finally:
                temp.unlink()
        return float(path.read_text())
    except (OSError, ValueError):
        return psutil.boot_time()


def start_time(p: psutil.Process) -> float:
    """시작 시각. 다른 프로세스가 기록한 값과 그대로 비교할 수 있다."""
    if not sys.platform.startswith("linux"):
        return p.create_time()
    try:
        stat = Path(f"/proc/{p.pid}/stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        raise psutil.NoSuchProcess(p.pid) from None
    ticks = int(stat[stat.rindex(b")") + 2 :].split()[19])
    return _boot_time() + ticks / os.sysconf("SC_CLK_TCK")


def _private_bytes(p: psutil.Process) -> int | None:
    try:
        mem = p.memory_info()
        if hasattr(mem, "private"):  # Windows
            return mem.private
        return p.memory_full_info().uss
    except (psutil.Error, OSError):
        return None


def _cpu_seconds(p: psutil.Process) -> float | None:
    try:
        t = p.cpu_times()
        return t.user + t.system
    except (psutil.Error, OSError):
        return None


def _parent_pids() -> dict[int, int]:
    """모든 프로세스의 부모 PID. 하나씩 물으면 Windows에서 1초 넘게 걸린다."""
    try:
        return psutil._ppid_map()  # 비공개 함수라 없어지면 하나씩 묻는 방식으로 돌아간다
    except Exception:
        return {}


def snapshot(interval: float = 1.0, detail: Callable[[str], bool] | None = None) -> dict[int, Proc]:
    """전체 프로세스를 조회하고 interval 동안의 평균 CPU를 구한다.

    detail을 주면 이름이 맞는 프로세스만 명령줄과 사용량을 읽어 빨라진다.
    """
    procs: dict[int, Proc] = {}
    handles: dict[int, tuple[psutil.Process, float]] = {}
    parents = _parent_pids()
    for p in psutil.process_iter():
        try:
            with p.oneshot():
                pid, started, name = p.pid, start_time(p), p.name()
                ppid = parents[pid] if pid in parents else p.ppid()
                if detail is not None and not detail(name):
                    procs[pid] = Proc(pid, ppid, started, name, None, None, None)
                    continue
                try:
                    cmdline = p.cmdline()
                except (psutil.Error, OSError):
                    cmdline = None
                cpu = _cpu_seconds(p)
                now = time.perf_counter()
                procs[pid] = Proc(pid, ppid, started, name, cmdline, _private_bytes(p), cpu)
                handles[pid] = (p, now)
        except (psutil.Error, OSError):
            continue

    if interval > 0:
        time.sleep(interval)
        for pid, (p, t0) in handles.items():
            proc = procs[pid]
            # psutil은 종료된 프로세스의 값을 주지 않으며, 재사용된 PID는 시작 시각으로 거른다.
            try:
                if proc.cpu_seconds is None or start_time(psutil.Process(pid)) != proc.started:
                    continue
            except (psutil.Error, OSError):
                continue
            after = _cpu_seconds(p)
            elapsed = time.perf_counter() - t0
            if after is not None and elapsed > 0:
                proc.cpu_percent = max(0.0, (after - proc.cpu_seconds) / elapsed * 100)

    link_children(procs)
    return procs


def parent_of(proc: Proc, procs: dict[int, Proc]) -> Proc | None:
    """살아 있는 진짜 부모. PID가 재사용된 경우는 부모로 보지 않는다."""
    parent = procs.get(proc.ppid)
    if parent is None or parent.pid == proc.pid:
        return None
    if parent.started > proc.started + START_TOLERANCE or _REAPER.match(parent.name):
        return None
    return parent


def link_children(procs: dict[int, Proc]) -> None:
    for proc in procs.values():
        proc.children = []
    for proc in procs.values():
        parent = parent_of(proc, procs)
        if parent is not None:
            parent.children.append(proc.pid)


def tree(pid: int, procs: dict[int, Proc]) -> list[int]:
    """pid와 모든 자손."""
    seen: list[int] = []
    stack = [pid]
    while stack:
        cur = stack.pop()
        if cur in seen or cur not in procs:
            continue
        seen.append(cur)
        stack.extend(procs[cur].children)
    return seen


def total(values) -> tuple[float | None, bool]:
    """합계와 '빠진 값이 없는가'. 값이 하나도 없으면 None."""
    values = list(values)
    known = [v for v in values if v is not None]
    return (sum(known) if known else None), len(known) == len(values)


_SECRET_NAME = r"[\w.-]*(?:token|password|passwd|secret|api[-_]?key|access[-_]?key|credential)[\w.-]*"
_SECRET_PAIR = re.compile(rf"(?i)({_SECRET_NAME}\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s&\"']+)")
_SECRET_FLAG = re.compile(rf"(?i)^-{{1,2}}{_SECRET_NAME}$")
_SECRET_VALUE = re.compile(r"\b(?:gh[pousr]_|github_pat_|hf_|sk-|xox[abpr]-|AKIA)[\w-]{8,}")
_URL_AUTH = re.compile(r"(?i)(\w+://)[^/\s@]+@")


def redact(cmdline: list[str] | None, limit: int = 200) -> str | None:
    """명령줄에서 비밀값으로 보이는 부분을 가린다."""
    if cmdline is None:
        return None
    out, hide_next = [], False
    for arg in cmdline:
        if hide_next:
            out.append("***")
            hide_next = False
            continue
        hide_next = bool(_SECRET_FLAG.match(arg))
        arg = _SECRET_PAIR.sub(r"\1***", arg)
        arg = _URL_AUTH.sub(r"\1***@", arg)
        out.append(_SECRET_VALUE.sub("***", arg))
    text = " ".join(out)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def is_alive(pid: int, started: float) -> bool:
    """같은 프로세스가 아직 살아 있는가. 재사용된 PID는 살아 있다고 보지 않는다."""
    try:
        p = psutil.Process(pid)
        if os.name != "nt" and p.status() == psutil.STATUS_ZOMBIE:  # 끝났지만 부모가 거두지 않음
            return False
        return abs(start_time(p) - started) <= START_TOLERANCE
    except (psutil.Error, OSError):
        return False

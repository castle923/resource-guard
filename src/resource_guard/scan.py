"""수집한 값으로 판정한다. 어떤 프로세스도 종료하거나 바꾸지 않는다."""

from __future__ import annotations

import time
from datetime import datetime, timezone

import psutil

from . import gpu, jupyter
from .processes import Proc, parent_of, redact, snapshot, total, tree

IDLE_MINUTES = 60
IDLE_PRIVATE_BYTES = 500 * 1024**2
IDLE_CPU_PERCENT = 0.5


def classify_kernel(
    *,
    has_parent: bool,
    in_server: bool,
    servers_complete: bool,
    external_client: bool | None,
    idle_min: float | None,
    server_state: str | None,
) -> tuple[str, list[str]]:
    """커널 하나의 판정과 이유. status: normal, idle, orphan, review."""
    if in_server:
        # 한 번도 접속하지 않은 커널은 서버가 계속 starting으로 보고한다.
        if server_state in ("idle", "starting") and idle_min is not None and idle_min >= IDLE_MINUTES:
            return "idle", [f"서버가 관리 중이며 {idle_min:.0f}분간 실행 없음"]
        return "normal", ["실행 중인 Jupyter 서버가 관리함"]
    if has_parent:
        return "normal", ["커널을 띄운 프로세스가 살아 있음"]
    if external_client:
        return "normal", ["부모는 없지만 다른 프로그램이 연결되어 있음"]
    reasons = ["부모 프로세스 없음"]
    unknown = []
    if external_client is None:
        unknown.append("연결 여부를 확인하지 못함")
    if not servers_complete:
        unknown.append("응답하지 않는 Jupyter 서버가 있음")
    if unknown:
        return "review", reasons + unknown
    return "orphan", reasons + ["관리하는 서버 없음", "연결된 프로그램 없음"]


def usage(pid: int, procs: dict[int, Proc], vram: dict[int, int] | None) -> dict:
    pids = tree(pid, procs)
    private, mem_ok = total(procs[p].private for p in pids)
    cpu, cpu_ok = total(procs[p].cpu_percent for p in pids)
    return {
        "private_bytes": private,
        "cpu_percent": None if cpu is None else round(cpu, 1),
        "vram_bytes": None if vram is None else sum(vram.get(p, 0) for p in pids),
        "vram_confidence": None if vram is None else "trend_only",
        "process_count": len(pids),
        "complete": mem_ok and cpu_ok,
    }


def inspect_kernels(
    procs: dict[int, Proc], vram: dict[int, int] | None, probe: bool
) -> tuple[list[dict], bool]:
    """모든 커널의 판정과 '모든 서버를 확인했는가'."""
    now = datetime.now(timezone.utc)
    kernels = jupyter.find_kernels(procs)
    managed, complete = jupyter.server_kernels(procs) if kernels else ({}, True)
    out = []
    for k in kernels:
        info = managed.get(k.kernel_id) if k.kernel_id else None
        has_parent = parent_of(procs[k.root], procs) is not None
        need_check = not info and not has_parent
        client = jupyter.has_external_client(k) if need_check else None
        idle = jupyter.idle_minutes(info.get("last_activity"), now) if info else None
        status, reasons = classify_kernel(
            has_parent=has_parent,
            in_server=info is not None,
            servers_complete=complete,
            external_client=client,
            idle_min=idle,
            server_state=info.get("execution_state") if info else None,
        )
        if info:
            state = info.get("execution_state") or "unknown"
        elif probe and status in ("orphan", "review"):
            state = jupyter.probe_state(k.connection_file)
        else:
            state = "not_checked"
        out.append(
            {
                "pid": k.root,
                "started": procs[k.root].started,
                "pids": k.pids,
                "kernel_id": k.kernel_id,
                "status": status,
                "execution": state,
                "idle_minutes": None if idle is None else round(idle, 1),
                "reasons": reasons,
                **usage(k.root, procs, vram),
            }
        )
    return out, complete


def scan(interval: float = 1.0, probe: bool = True) -> dict:
    procs = snapshot(interval)
    vram = gpu.process_memory()
    vm = psutil.virtual_memory()
    kernel_out, complete = inspect_kernels(procs, vram, probe)

    kernel_pids = {p for k in kernel_out for p in k["pids"]}
    table = []
    for p in procs.values():
        if p.pid == 0 or p.private is None:
            continue
        table.append(
            {
                "pid": p.pid,
                "started": p.started,
                "name": p.name,
                "command": redact(p.cmdline),
                "private_bytes": p.private,
                "cpu_percent": None if p.cpu_percent is None else round(p.cpu_percent, 1),
                "vram_bytes": None if vram is None else vram.get(p.pid, 0),
            }
        )

    # 한 번의 조회로는 최근 60분을 알 수 없어, 시작 후 평균 CPU로 대신한다.
    idle_procs = []
    for p in procs.values():
        age = time.time() - p.started
        if (
            p.pid not in kernel_pids
            and p.private is not None
            and p.private >= IDLE_PRIVATE_BYTES
            and p.cpu_seconds is not None
            and p.cpu_percent is not None
            and p.cpu_percent < IDLE_CPU_PERCENT
            and age >= IDLE_MINUTES * 60
            and p.cpu_seconds / age * 100 < IDLE_CPU_PERCENT
        ):
            idle_procs.append(
                {
                    "pid": p.pid,
                    "started": p.started,
                    "name": p.name,
                    "private_bytes": p.private,
                    "lifetime_cpu_percent": round(p.cpu_seconds / age * 100, 3),
                    "age_minutes": round(age / 60),
                }
            )

    return {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "system": {
            "cpu_percent": _system_cpu(procs),
            "memory_used_bytes": vm.total - vm.available,
            "memory_total_bytes": vm.total,
            "gpus": gpu.devices(),
        },
        "kernels": kernel_out,
        "idle_processes": sorted(idle_procs, key=lambda x: -x["private_bytes"]),
        "processes": sorted(table, key=lambda x: -x["private_bytes"]),
        "servers_complete": complete,
    }


def _system_cpu(procs: dict[int, Proc]) -> float | None:
    """PC 전체 기준 CPU 사용률(0~100). Windows의 유휴 프로세스(PID 0)는 뺀다."""
    known = [p.cpu_percent for p in procs.values() if p.pid != 0 and p.cpu_percent is not None]
    if not known:
        return None
    return round(min(100.0, sum(known) / (psutil.cpu_count() or 1)), 1)

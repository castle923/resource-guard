"""기록 모드. 자동 종료 조건을 만족한 커널을 종료하지 않고 적어 두기만 한다."""

from __future__ import annotations

import time

from . import jupyter
from .store import Store

STEADY_MINUTES = 60
MAX_CPU_PERCENT = 0.5
MAX_PRIVATE_BYTES = 1024**3


def quiet_for(rows: list[dict], now: float) -> bool:
    """기록된 시간 내내 거의 일하지 않았는가.

    샘플러가 꺼져 있던 구간도 누적 CPU 시간의 차이로 확인할 수 있다.
    """
    old = [r for r in rows if r["at"] <= now - STEADY_MINUTES * 60 and r["cpu_seconds"] is not None]
    if not old or rows[-1]["cpu_seconds"] is None:
        return False
    first, last = old[-1], rows[-1]
    elapsed = last["at"] - first["at"]
    return elapsed > 0 and (last["cpu_seconds"] - first["cpu_seconds"]) / elapsed * 100 < MAX_CPU_PERCENT


def would_clean(store: Store, kernel: dict, ended_session: set[tuple[int, float]], now: float) -> bool:
    """자동 종료 조건을 모두 만족하는가. 하나라도 알 수 없으면 아니다."""
    key = (kernel["pid"], kernel["started"])
    return (
        kernel["status"] == "orphan"
        and key in ended_session
        and kernel["complete"]
        and kernel["private_bytes"] is not None
        and kernel["private_bytes"] < MAX_PRIVATE_BYTES
        and kernel["vram_bytes"] == 0
        and all(quiet_for(store.samples_of(pid, now - 86400), now) for pid in kernel["pids"])
    )


def record(store: Store, kernels: list[dict], connections: dict[int, str | None], ended_session, now=None) -> None:
    now = now or time.time()
    for k in kernels:
        if store.is_audited(k["pid"], k["started"]) or not would_clean(store, k, ended_session, now):
            continue
        # 다른 조건을 모두 만족할 때만 커널에 상태를 묻는다.
        if jupyter.probe_state(connections.get(k["pid"])) == "idle":
            store.add_audit(k["pid"], k["started"], k["private_bytes"], now)


def error_bound(reviewed: int, wrong: int) -> float | None:
    """잘못 고른 사례가 0건일 때 95% 신뢰수준의 최대 오류율(%)."""
    if reviewed == 0 or wrong:
        return None
    return (1 - 0.05 ** (1 / reviewed)) * 100

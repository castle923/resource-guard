"""오래 쉬거나 작업이 끝나고 남은 node, python 프로세스를 고른다. 아무것도 종료하지 않는다.

누가 띄웠는지 모르는 프로세스이므로 좁게 고른다.
- 남은 프로세스(runtime_stray): 띄운 프로세스가 끝났고, 30분 넘게 CPU를 거의 쓰지 않음
- 오래 쉰 프로세스(runtime_idle): 사람이 쓰는 터미널에서 띄웠고, 60분 넘게 CPU를 거의 쓰지 않으며 100MB 이상
  셸만 보지 않고 셸을 띄운 프로그램까지 확인한다. 앱이 `cmd /c`로 띄운 MCP 서버 같은 것은 고르지 않는다.
다른 프로그램(VS Code, 앱의 보조 프로세스 등)이 띄운 것, Jupyter 서버와 커널,
쓰고 있는 Claude Code 세션의 프로세스, Resource Guard 자신은 고르지 않는다.
"""

from __future__ import annotations

import re
import time
from typing import Callable

from .processes import Proc, parent_of, total, tree

RUNTIME = re.compile(r"(?i)^(node|python[\d.]*w?|py|pyw)(\.exe)?$")
SHELLS = {
    "cmd.exe", "powershell.exe", "pwsh.exe", "bash.exe", "sh.exe", "zsh.exe", "nu.exe",
    "bash", "sh", "zsh", "fish",
}
# 사람이 셸을 여는 프로그램. 시작 메뉴나 실행 창으로 연 셸은 explorer.exe 아래에 있다.
TERMINALS = {
    "windowsterminal.exe", "openconsole.exe", "conhost.exe", "explorer.exe", "mintty.exe",
    "code.exe", "cursor.exe", "windsurf.exe", "idea64.exe", "pycharm64.exe", "webstorm64.exe",
    "wezterm-gui.exe", "alacritty.exe", "tabby.exe", "hyper.exe",
    "gnome-terminal-server", "konsole", "xterm", "tmux: server", "sshd",
}
IDLE_CPU_PERCENT = 0.5
STRAY_MINUTES = 30
STRAY_MIN_BYTES = 20 * 1024**2
IDLE_MINUTES = 60
IDLE_MIN_BYTES = 100 * 1024**2

History = Callable[[int, float, float], list[tuple[float, float | None]]]


def _ancestors(proc: Proc, procs: dict[int, Proc]):
    seen, parent = {proc.pid}, parent_of(proc, procs)
    while parent is not None and parent.pid not in seen:
        yield parent
        seen.add(parent.pid)
        parent = parent_of(parent, procs)


def _idle(members: list[int], root: Proc, procs, minutes: float, now: float, history: History | None):
    """(쉬는 중인가, 이유). 확인할 수 없으면 쉬지 않는 것으로 본다."""
    cpu_now, ok = total(procs[p].cpu_percent for p in members)
    if cpu_now is None or not ok or cpu_now >= IDLE_CPU_PERCENT:
        return False, None
    window = minutes * 60
    points = history(root.pid, root.started, now - window) if history else []
    points = [(at, cpu) for at, cpu in points if cpu is not None]
    if points and points[0][0] <= now - window + 120 and root.cpu_seconds is not None:
        # 샘플러 기록이 구간 전체를 덮으면 그 구간의 CPU 사용량으로 판단한다.
        used = (root.cpu_seconds - points[0][1]) / (now - points[0][0]) * 100
        if used >= IDLE_CPU_PERCENT:
            return False, None
        return True, f"최근 {minutes:.0f}분 평균 CPU {used:.2f}%"
    cpu_total, ok = total(procs[p].cpu_seconds for p in members)
    age = now - root.started
    if cpu_total is None or not ok or age <= 0:
        return False, None
    lifetime = cpu_total / age * 100
    if lifetime >= IDLE_CPU_PERCENT:
        return False, None
    return True, f"시작 후 평균 CPU {lifetime:.2f}%"


def find(
    procs: dict[int, Proc],
    skip: set[int],
    own_markers: list[str],
    history: History | None = None,
    now: float | None = None,
) -> list[tuple[int, str, list[str]]]:
    """(루트 PID, 종류, 이유). skip에 든 프로세스가 트리에 있으면 고르지 않는다."""
    now = time.time() if now is None else now
    out = []
    for proc in procs.values():
        if not RUNTIME.match(proc.name) or proc.pid in skip:
            continue
        ancestors = list(_ancestors(proc, procs))
        if any(RUNTIME.match(a.name) for a in ancestors):
            continue  # 위쪽 node, python과 함께 다룬다
        members = tree(proc.pid, procs)
        if skip & set(members):
            continue
        commands = [" ".join(procs[p].cmdline or []).lower().replace("\\", "/") for p in members]
        if any("jupyter" in c or any(m in c for m in own_markers) for c in commands):
            continue
        size = total(procs[p].private for p in members)[0] or 0
        age = (now - proc.started) / 60
        if not ancestors:
            kind, minutes, min_bytes, why = "runtime_stray", STRAY_MINUTES, STRAY_MIN_BYTES, "띄운 프로세스가 끝났는데 남아 있음"
        else:
            shells = []
            for a in ancestors:
                if a.name.lower() not in SHELLS:
                    break
                shells.append(a)
            host = ancestors[len(shells)] if len(shells) < len(ancestors) else None
            if not shells or host is None or host.name.lower() not in TERMINALS:
                continue
            kind, minutes, min_bytes = "runtime_idle", IDLE_MINUTES, IDLE_MIN_BYTES
            why = f"터미널에서 띄움({host.name} → {shells[-1].name})"
        if age < minutes or size < min_bytes:
            continue
        idle, basis = _idle(members, proc, procs, minutes, now, history)
        if idle:
            out.append((proc.pid, kind, [why, f"{age:.0f}분 전 시작", basis]))
    return out

"""세션 시작 훅의 본체."""

from __future__ import annotations

import os
from pathlib import Path

import psutil

from . import sampler
from .jupyter import is_python
from .processes import is_alive, snapshot, start_time
from .scan import inspect_kernels
from .store import Store

LABELS = {"orphan": "고아 커널", "idle": "오래 쉰 커널", "leftover": "이전 세션이 남긴 프로세스",
          "leak": "메모리가 계속 느는 프로세스", "vram_leak": "VRAM이 계속 느는 프로세스"}


def claude_process() -> psutil.Process | None:
    """이 훅을 실행한 Claude Code. 가장 가까운 상위 프로세스에서 찾는다."""
    try:
        parents = psutil.Process().parents()
    except psutil.Error:
        return None
    for p in parents:
        try:
            name = p.name().lower()
            if name in ("claude", "claude.exe"):
                return p
            if name in ("node", "node.exe") and "claude" in " ".join(p.cmdline()).lower():
                return p
        except psutil.Error:
            continue
    return None


def summarize(found: list[tuple[int, float, str, int | None]]) -> str:
    """시작할 때 알릴 한 줄. 외부에서 정한 이름과 명령줄은 넣지 않는다."""
    parts = []
    for kind, label in LABELS.items():
        items = [f for f in found if f[2] == kind]
        if not items:
            continue
        size = sum(f[3] or 0 for f in items) / 1024**2
        pids = ", ".join(str(f[0]) for f in items[:5]) + (" 외" if len(items) > 5 else "")
        parts.append(f"{label} {len(items)}개 (PID {pids}, 메모리 {size:.0f}MB)")
    if not parts:
        return ""
    guide = "/resource-guard:leak" if all(f[2].endswith("leak") for f in found) else "/resource-guard:check"
    return "[Resource Guard] " + " / ".join(parts) + f". 자세한 확인: {guide}"


def start(payload: dict, data: Path, script: Path) -> str:
    with Store(data, timeout=1.0) as store:
        claude = claude_process()
        if claude is not None:
            store.start_session(
                payload.get("session_id") or f"pid-{claude.pid}",
                claude.pid, start_time(claude), payload.get("cwd") or os.getcwd(),
            )
            sampler.spawn(data, script)
        # 압축 때는 이미 알린 내용이므로 반복하지 않는다.
        if payload.get("source") == "compact":
            return ""
        kernels, _ = inspect_kernels(snapshot(0, detail=is_python), None, probe=False)
        found = [
            (k["pid"], k["started"], k["status"], k["private_bytes"])
            for k in kernels
            if k["status"] in ("orphan", "idle")
        ]
        known = {f[0] for f in found}
        found += [
            f for f in store.findings()
            if f[2] in ("leftover", "leak", "vram_leak") and f[0] not in known and is_alive(f[0], f[1])
        ]
    return summarize(found)

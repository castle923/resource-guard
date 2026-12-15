"""승인된 대상만 종료한다.

종료할 수 있는 것은 지금 고아 커널, 유휴 커널, 남은 프로세스, 쉬고 있는 node·python으로
판정된 것뿐이다.
임의의 PID는 받지 않는다. 승인 코드는 대상의 상태로 만들기 때문에, 보여 준 뒤에
프로세스 구성이나 실행 상태가 달라지면 코드가 맞지 않아 종료하지 않는다.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import psutil

from . import gpu, jupyter, runtimes
from .processes import Proc, is_alive, redact, snapshot, start_time, total, tree
from .sampler import HELPERS, LEFTOVER_MIN_BYTES, leftovers, live_sessions
from .scan import inspect_kernels
from .store import Store

SHUTDOWN_WAIT = 10.0
_CRITICAL = {
    "system", "registry", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe",
    "lsass.exe", "svchost.exe", "dwm.exe", "explorer.exe", "fontdrvhost.exe", "sihost.exe",
    "launchd", "systemd", "init", "claude", "claude.exe",
}


def load_config(data: Path) -> dict:
    """설정 파일. 읽을 수 없으면 보호 목록을 알 수 없으므로 오류를 낸다."""
    path = data / "config.json"
    if not path.is_file():
        return {"protect": [], "auto_clean": "record"}
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    protect = config.get("protect", [])
    if not isinstance(protect, list) or not all(isinstance(p, str) and p.strip() for p in protect):
        raise ValueError("config.json의 protect는 비어 있지 않은 문자열 목록이어야 합니다")
    mode = config.get("auto_clean", "record")
    if mode not in ("record", "off"):
        raise ValueError("config.json의 auto_clean은 record 또는 off여야 합니다")
    return {"protect": protect, "auto_clean": mode}


def protected_reason(pid: int, procs: dict[int, Proc], shielded: set[int], protect: list[str]) -> str | None:
    """종료하면 안 되는 이유. 확인할 수 없는 것도 보호한다."""
    proc = procs.get(pid)
    if proc is None:
        return "프로세스를 찾을 수 없음"
    if pid <= 4 or proc.name.lower() in _CRITICAL:
        return "시스템 또는 Claude Code 프로세스"
    if pid in shielded:
        return "사용 중인 세션이나 Resource Guard가 쓰는 프로세스"
    try:
        p = psutil.Process(pid)
        if start_time(p) != proc.started:
            return "프로세스가 바뀜"
        if p.username() != psutil.Process().username():
            return "다른 사용자의 프로세스"
        exe = p.exe()
    except (psutil.Error, OSError):
        return "소유자를 확인할 수 없음"
    places = [proc.name.lower(), exe.lower().replace("\\", "/"), " ".join(proc.cmdline or []).lower().replace("\\", "/")]
    for rule in protect:
        rule = rule.strip().lower().replace("\\", "/")
        if rule == places[0] or ("/" in rule and any(rule in place for place in places[1:])):
            return "사용자가 보호한 프로세스"
    return None


def shielded_pids(procs: dict[int, Proc], live) -> set[int]:
    """자신과 상위 프로세스, 살아 있는 세션에 속한 모든 프로세스."""
    out = set(tree(os.getpid(), procs))
    try:
        out |= {p.pid for p in psutil.Process().parents()}
    except psutil.Error:
        pass
    for _, root, started in live:
        if root in procs and procs[root].started == started:
            out |= set(tree(root, procs))
    return out


def _own_markers(store: Store) -> list[str]:
    """Resource Guard 자신의 프로세스를 알아보는 경로."""
    root = Path(__file__).resolve().parents[2] / "scripts"  # rg.py가 있는 곳
    data = Path(store.db.execute("PRAGMA database_list").fetchone()[2]).parent
    return [str(p).lower().replace("\\", "/") for p in (root, data)]


def _code(kind: str, root: int, members: list[int], state: str, procs: dict[int, Proc]) -> str:
    parts = [kind, state, *(f"{pid}:{procs[pid].started!r}" for pid in sorted(members))]
    return f"{root}-{hashlib.sha256('|'.join(parts).encode()).hexdigest()[:10]}"


def candidates(store: Store, protect: list[str]) -> list[dict]:
    """지금 정리할 수 있는 대상. blocked가 있으면 종료할 수 없다."""
    procs = snapshot(1.0)  # 쉬고 있는지 보려면 지금 CPU가 필요하다
    vram = gpu.process_memory()
    live = live_sessions(store)
    shielded = shielded_pids(procs, live)
    kernels, _ = inspect_kernels(procs, vram, probe=True)
    found = [
        (k["pid"], k["status"], k["execution"], k["reasons"], k["kernel_id"])
        for k in kernels
        if k["status"] in ("orphan", "idle")
    ]
    kernel_pids = {p for k in kernels for p in k["pids"]}
    for pid, _ in leftovers(store, procs, live):
        if pid not in kernel_pids:
            found.append((pid, "leftover", "not_checked", ["띄운 Claude Code 세션이 끝났는데 남아 있음"], None))
    skip = shielded | kernel_pids | {p for f in found for p in tree(f[0], procs)}
    skip |= runtimes.service_pids(procs)
    for pid, kind, reasons in runtimes.find(procs, skip, _own_markers(store), store.cpu_points):
        found.append((pid, kind, "not_checked", reasons, None))

    out = []
    for root, kind, state, reasons, kernel_id in found:
        # 콘솔 보조 프로세스는 주인이 끝나면 함께 사라지므로 대상에 넣지 않는다.
        members = [p for p in tree(root, procs) if p == root or procs[p].name.lower() not in HELPERS]
        size = total(procs[p].private for p in members)[0]
        if kind == "leftover" and (size or 0) < LEFTOVER_MIN_BYTES:
            continue
        blocked = next((r for p in members if (r := protected_reason(p, procs, shielded, protect))), None)
        out.append(
            {
                "code": _code(kind, root, members, state, procs),
                "pid": root,
                "started": procs[root].started,
                "kind": kind,
                "execution": state,
                "name": procs[root].name,
                "command": redact(procs[root].cmdline),
                "private_bytes": size,
                "vram_bytes": None if vram is None else sum(vram.get(p, 0) for p in members),
                "members": [(p, procs[p].started) for p in members],
                "kernels_inside": 0 if kind != "leftover" else sum(k["pid"] in members for k in kernels),
                "kernel_id": kernel_id,
                "reasons": reasons,
                "blocked": blocked,
            }
        )
    return out


def _handles(members) -> list[psutil.Process]:
    """같은 프로세스가 맞는 것만. psutil은 종료할 때도 PID 재사용을 다시 확인한다."""
    out = []
    for pid, started in members:
        try:
            p = psutil.Process(pid)
            if start_time(p) == started:
                out.append(p)
        except psutil.Error:
            pass
    return out


def _wait(handles: list[psutil.Process], members, timeout: float) -> list[psutil.Process]:
    """아직 살아 있는 것. 부모가 거두지 않은 좀비는 끝난 것으로 본다."""
    _, alive = psutil.wait_procs(handles, timeout=timeout)
    return [p for p in alive if is_alive(p.pid, dict(members)[p.pid])]


def _ask_kernel_to_stop(connection: str | None) -> bool:
    if not connection or not os.path.isfile(connection):
        return False
    try:
        from jupyter_client import BlockingKernelClient

        client = BlockingKernelClient(connection_file=connection)
        client.load_connection_file()
        client.start_channels(shell=False, iopub=False, stdin=False, hb=False, control=True)
        try:
            client.shutdown()
            time.sleep(0.5)  # 채널을 닫기 전에 요청이 나가도록 잠시 기다린다
        finally:
            client.stop_channels()
        return True
    except Exception:
        return False


def _stop(target: dict) -> tuple[str, str]:
    """(방식, 결과)."""
    handles = _handles(target["members"])
    if target["kind"] == "idle":
        # 서버가 관리하는 커널을 직접 끄면 서버가 다시 띄우므로 서버에 요청한다.
        procs = snapshot(0, detail=jupyter.is_python)
        if not jupyter.delete_kernel(target["kernel_id"], procs):
            return "server", "서버가 요청을 받지 않아 종료하지 않음"
        alive = _wait(handles, target["members"], SHUTDOWN_WAIT)
        return "server", "아직 종료되지 않음" if alive else "종료함"

    method = "force"
    if target["kind"] == "orphan":
        procs = snapshot(0, detail=jupyter.is_python)
        conn = next((k.connection_file for k in jupyter.find_kernels(procs) if k.root == target["pid"]), None)
        if _ask_kernel_to_stop(conn):
            handles = _wait(handles, target["members"], SHUTDOWN_WAIT)
            if not handles:
                return "request", "종료함"
            method = "request+force"
    denied = False
    for p in handles:
        try:
            p.kill()
        except psutil.NoSuchProcess:
            pass
        except (psutil.Error, OSError):
            denied = True
    alive = _wait(handles, target["members"], 5)
    if alive:
        return method, "권한이 없어 종료하지 못함" if denied else "아직 종료되지 않음"
    return method, "종료함"


def clean(data: Path, codes: list[str]) -> list[dict]:
    """승인 코드에 해당하는 대상만 종료하고 모두 기록한다."""
    protect = load_config(data)["protect"]
    out = []
    with Store(data) as store:
        for code in dict.fromkeys(codes):
            # 앞 대상을 끄는 동안 상황이 바뀔 수 있어 대상마다 다시 확인한다.
            target = next((c for c in candidates(store, protect) if c["code"] == code), None)
            if target is None:
                out.append({"code": code, "ok": False, "result": "대상이 없거나 확인한 뒤 상태가 바뀌어 종료하지 않음"})
                continue
            if target["blocked"]:
                out.append({"code": code, "ok": False, "result": f"보호됨: {target['blocked']}"})
                continue
            action = store.begin_action(target["pid"], target["started"], target["kind"])
            method, result = _stop(target)
            store.finish_action(action, method, result)
            out.append({"code": code, "ok": result == "종료함", "method": method, "result": result})
    return out

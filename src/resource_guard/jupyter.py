"""Jupyter 커널과 서버 조회. 커널에서 코드를 실행하지 않는다."""

from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import psutil

from .processes import Proc, parent_of, tree

_PYTHON = re.compile(r"(?i)^python[\d.]*w?(\.exe)?$")
_KERNEL_ID = re.compile(r"kernel-(?:v\d+-?)?(.+)\.json$")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


@dataclass
class Kernel:
    root: int  # 가상환경 실행기를 포함한 최상위 PID
    pids: list[int]  # 커널로 묶인 PID. 작업용 자식은 포함하지 않는다
    connection_file: str | None
    kernel_id: str | None


def is_python(name: str) -> bool:
    return bool(_PYTHON.match(name))


def is_kernel(proc: Proc) -> bool:
    if not proc.cmdline or not is_python(proc.name):
        return False
    args = proc.cmdline
    for i, arg in enumerate(args[1:], 1):
        if arg == "-c":
            return False
        if arg == "-m":
            return args[i + 1 : i + 2] in (["ipykernel_launcher"], ["ipykernel"])
        if not arg.startswith("-"):
            return os.path.basename(arg.replace("\\", "/")) == "ipykernel_launcher.py"
    return False


def connection_file(cmdline: list[str]) -> str | None:
    for i, arg in enumerate(cmdline):
        if arg in ("-f", "--f") and i + 1 < len(cmdline):
            return cmdline[i + 1]
        for prefix in ("--f=", "-f=", "--IPKernelApp.connection_file="):
            if arg.startswith(prefix):
                return arg[len(prefix):]
    return None


def find_kernels(procs: dict[int, Proc]) -> list[Kernel]:
    """커널 목록. Windows 가상환경의 실행기와 실제 Python은 하나로 묶는다."""
    out = []
    for proc in procs.values():
        if not is_kernel(proc):
            continue
        conn = connection_file(proc.cmdline)
        parent = parent_of(proc, procs)
        if parent and is_kernel(parent) and connection_file(parent.cmdline) == conn:
            continue
        pids = [
            p for p in tree(proc.pid, procs)
            if is_kernel(procs[p]) and connection_file(procs[p].cmdline) == conn
        ]
        m = _KERNEL_ID.search(os.path.basename(conn.replace("\\", "/"))) if conn else None
        out.append(Kernel(proc.pid, pids, conn, m.group(1) if m else None))
    return out


def runtime_dir() -> Path:
    if os.environ.get("JUPYTER_RUNTIME_DIR"):
        return Path(os.environ["JUPYTER_RUNTIME_DIR"])
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home())) / "jupyter" / "runtime"
    return Path.home() / ".local" / "share" / "jupyter" / "runtime"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


# 프록시와 리다이렉트를 막아 토큰이 이 PC 밖으로 나가지 않게 한다.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _request(info: dict, path: str, method: str = "GET"):
    """이 PC의 서버에만 요청한다."""
    url = info["url"]
    if urlparse(url).hostname not in _LOCAL_HOSTS:
        raise ValueError("이 PC의 서버가 아님")
    req = urllib.request.Request(url.rstrip("/") + path, method=method)
    if info.get("token"):
        req.add_header("Authorization", f"token {info['token']}")
    return _OPENER.open(req, timeout=2 if method == "GET" else 10)


def _live_servers(procs: dict[int, Proc], directory: Path | None = None):
    """살아 있는 서버의 정보. 읽지 못한 파일은 None."""
    directory = directory or runtime_dir()
    for path in [*directory.glob("jpserver-*.json"), *directory.glob("nbserver-*.json")]:
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            yield None
            continue
        if info.get("pid") in procs:  # 죽은 서버가 남긴 파일은 건너뛴다
            yield info


def server_kernels(procs: dict[int, Proc], directory: Path | None = None) -> tuple[dict[str, dict], bool]:
    """살아 있는 서버가 관리하는 커널과 '모든 서버를 확인했는가'."""
    kernels: dict[str, dict] = {}
    complete = True
    for info in _live_servers(procs, directory):
        try:
            with _request(info, "/api/kernels") as res:
                for k in json.load(res):
                    kernels[k["id"]] = k
        except Exception:
            complete = False
    return kernels, complete


def delete_kernel(kernel_id: str, procs: dict[int, Proc], directory: Path | None = None) -> bool:
    """커널을 관리하는 서버에 종료를 요청한다."""
    if not re.fullmatch(r"[\w-]+", kernel_id or ""):
        return False
    for info in _live_servers(procs, directory):
        try:
            with _request(info, "/api/kernels") as res:
                if kernel_id not in {k["id"] for k in json.load(res)}:
                    continue
            with _request(info, f"/api/kernels/{kernel_id}", "DELETE"):
                return True
        except Exception:
            continue
    return False


def idle_minutes(last_activity: str | None, now: datetime) -> float | None:
    try:
        then = datetime.fromisoformat(last_activity.replace("Z", "+00:00"))
        return max(0.0, (now - then).total_seconds() / 60)
    except (ValueError, TypeError, AttributeError):
        return None


def has_external_client(kernel: Kernel) -> bool | None:
    """커널이 연 포트에 다른 프로세스가 접속했는가. 알 수 없으면 None."""
    try:
        conns = psutil.net_connections(kind="tcp")
    except (psutil.Error, OSError):
        return None
    own = set(kernel.pids)
    ports = {c.laddr.port for c in conns if c.pid in own and c.status == psutil.CONN_LISTEN}
    if not ports:
        return None
    return any(
        c.status == psutil.CONN_ESTABLISHED and c.raddr and c.raddr.port in ports and c.pid not in own
        for c in conns
    )


def probe_state(conn: str | None, timeout: float = 2.0) -> str:
    """'idle', 'no_reply'(계산 중이거나 멈춤), 'unknown' 중 하나.

    정보 요청만 보내며 커널에서 코드를 실행하지 않는다.
    """
    if not conn or not os.path.isfile(conn):
        return "unknown"
    try:
        from queue import Empty

        from jupyter_client import BlockingKernelClient
    except ImportError:
        return "unknown"
    client = BlockingKernelClient(connection_file=conn)
    try:
        client.load_connection_file()
        client.start_channels(shell=True, iopub=False, stdin=False, hb=False, control=False)
        msg_id = client.kernel_info()
        while True:
            msg = client.get_shell_msg(timeout=timeout)
            if msg["parent_header"].get("msg_id") == msg_id:
                return "idle"
    except Empty:
        return "no_reply"
    except Exception:
        return "unknown"
    finally:
        client.stop_channels()

"""정확도 시험. 이 시험이 띄운 프로세스만 종료한다.

실행: python tests/accuracy/measure.py [--rounds 10]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as st
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

from resource_guard import gpu
from resource_guard.processes import snapshot
from resource_guard.scan import scan, usage

HERE = Path(__file__).resolve().parent
FIX = HERE.parent / "fixtures"
MB = 1024**2


class Load:
    def __init__(self):
        self.p = subprocess.Popen(
            [sys.executable, str(FIX / "workload.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        self.read()

    def read(self):
        line = self.p.stdout.readline().strip()
        if not line:
            raise RuntimeError("부하 프로그램이 종료됨")
        return line

    def send(self, cmd):
        self.p.stdin.write(cmd + "\n")
        self.p.stdin.flush()
        return self.read()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        kill_tree(self.p.pid)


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


def errors(pairs):
    """(정답, 측정값) 목록의 오차율(%)."""
    e = [(m - t) / t * 100 for t, m in pairs]
    return {"n": len(e), "mean_pct": round(st.mean(e), 3), "max_abs_pct": round(max(map(abs, e)), 3)}


def private(pid):
    procs = snapshot(0)
    return usage(pid, procs, None)["private_bytes"] / MB


def memory(rounds):
    out = {}
    for size in (10, 100, 500):
        single, child = [], []
        for _ in range(rounds):
            with Load() as w:
                before = private(w.p.pid)
                w.send(f"alloc {size}")
                single.append((size, private(w.p.pid) - before))
            with Load() as w:
                w.send("child")
                before = private(w.p.pid)
                w.send(f"child_alloc {size}")
                child.append((size, private(w.p.pid) - before))
        out[f"{size}MB"] = {"single": errors(single), "child_tree": errors(child)}
    return out


def cpu(rounds):
    out = {}
    for ratio in (0.1, 0.5, 1.0):
        diffs = []
        for _ in range(rounds):
            with Load() as w:
                w.send(f"duty {ratio} 4")
                time.sleep(0.5)
                procs = snapshot(2.0)
                measured = usage(w.p.pid, procs, None)["cpu_percent"]
                diffs.append(measured - float(w.read()))
        out[f"{ratio:.0%}"] = {
            "n": len(diffs), "mean_diff_pp": round(st.mean(diffs), 2),
            "max_abs_diff_pp": round(max(map(abs, diffs)), 2),
        }
    return out


def vram(rounds):
    if not gpu.devices():
        return "GPU 없음"
    out = {}
    for size in (100, 500):
        device, process = [], []
        for _ in range(rounds):
            with Load() as w:
                w.send("cuda_init")
                time.sleep(0.5)

                def read():
                    pids = [w.p.pid, *[c.pid for c in psutil.Process(w.p.pid).children(recursive=True)]]
                    per = gpu.process_memory() or {}
                    return gpu.devices()[0]["used_bytes"] / MB, sum(per.get(p, 0) for p in pids) / MB

                d0, p0 = read()
                w.send(f"cuda_alloc {size}")
                time.sleep(0.5)
                d1, p1 = read()
                device.append((size, d1 - d0))
                process.append((size, p1 - p0))
        out[f"{size}MB"] = {"device_total": errors(device), "per_process": errors(process)}
    return out


def start_kernel(tmp, name, mode):
    conn = str(Path(tmp) / f"kernel-{name}.json")
    host = subprocess.Popen(
        [sys.executable, str(FIX / "kernel_host.py"), conn, mode], stdout=subprocess.PIPE, text=True
    )
    pid = int(host.stdout.readline())
    if mode == "exit":
        host.wait(timeout=20)
    return conn, pid, host


def client_for(conn):
    from jupyter_client import BlockingKernelClient

    c = BlockingKernelClient(connection_file=conn)
    c.load_connection_file()
    c.start_channels(stdin=False, hb=False)
    c.wait_for_ready(timeout=60)
    return c


def orphans(rounds):
    """상황별로 만든 커널을 모두 한 번에 조회해 기대값과 비교한다."""
    expected = {
        "orphan_idle": ("orphan", "idle"),
        "orphan_busy": ("orphan", "no_reply"),
        "connected": ("normal", "not_checked"),
        "parent_alive": ("normal", "not_checked"),
    }
    table = {k: {"n": 0, "correct": 0, "wrong": []} for k in expected}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for r in range(rounds):
            started, clients = {}, []
            try:
                for case in expected:
                    mode = "stay" if case == "parent_alive" else "exit"
                    conn, pid, host = start_kernel(tmp, f"{case}-{r}", mode)
                    started[case] = (pid, host)
                    c = client_for(conn)
                    if case == "orphan_busy":
                        c.execute("while True: pass")
                        time.sleep(0.5)
                    if case == "connected":
                        clients.append(c)
                    else:
                        c.stop_channels()
                time.sleep(1)
                found = {p: k for k in scan(0.3)["kernels"] for p in k["pids"]}
                for case, want in expected.items():
                    k = found.get(started[case][0])
                    got = (k["status"], k["execution"]) if k else None
                    table[case]["n"] += 1
                    if got == want:
                        table[case]["correct"] += 1
                    else:
                        table[case]["wrong"].append(got)
            finally:
                for c in clients:
                    c.stop_channels()
                for pid, host in started.values():
                    kill_tree(pid)
                    kill_tree(host.pid)
    return table


def server_managed():
    """실제 Jupyter 서버가 관리하는 커널. 서버를 강제 종료한 뒤의 상태도 본다."""
    import secrets
    import urllib.request

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        old = os.environ.get("JUPYTER_RUNTIME_DIR")
        os.environ["JUPYTER_RUNTIME_DIR"] = tmp
        token = secrets.token_hex(16)
        server = subprocess.Popen(
            [sys.executable, "-m", "jupyter_server", "--no-browser", "--port=0", f"--ServerApp.root_dir={tmp}"],
            env={**os.environ, "JUPYTER_TOKEN": token}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        pids = []
        try:
            deadline = time.time() + 60
            while not (files := list(Path(tmp).glob("jpserver-*.json"))):
                if time.time() > deadline:
                    raise RuntimeError("서버가 시작되지 않음")
                time.sleep(0.3)
            time.sleep(1)
            info = json.loads(files[0].read_text())
            req = urllib.request.Request(
                info["url"] + "api/kernels", data=b"{}", method="POST",
                headers={"Authorization": f"token {info['token']}", "Content-Type": "application/json"},
            )
            kid = json.load(urllib.request.urlopen(req, timeout=60))["id"]
            time.sleep(3)
            before = [k for k in scan(0.3)["kernels"] if k["kernel_id"] == kid]
            pids = before[0]["pids"] if before else []
            kill = [psutil.Process(info["pid"]), psutil.Process(server.pid)]
            for p in kill:
                try:
                    p.kill()
                except psutil.Error:
                    pass
            time.sleep(5)
            after = [k for k in scan(0.3)["kernels"] if k["kernel_id"] == kid]
            return {
                "with_server": [before[0]["status"], before[0]["reasons"]] if before else None,
                "after_server_killed": [after[0]["status"], after[0]["execution"]] if after else "커널이 스스로 종료함",
            }
        finally:
            kill_tree(server.pid)
            for p in pids:
                kill_tree(p)
            if old is None:
                os.environ.pop("JUPYTER_RUNTIME_DIR")
            else:
                os.environ["JUPYTER_RUNTIME_DIR"] = old


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--rounds", type=int, default=10)
    a.add_argument("--only", choices=["memory", "cpu", "vram", "orphans", "server"])
    args = a.parse_args()
    jobs = {
        "memory": lambda: memory(args.rounds), "cpu": lambda: cpu(args.rounds),
        "vram": lambda: vram(args.rounds), "orphans": lambda: orphans(args.rounds), "server": server_managed,
    }
    sys.stdout.reconfigure(encoding="utf-8")
    result = {}
    for name, job in jobs.items():
        if args.only in (None, name):
            result[name] = job()
            print(name, json.dumps(result[name], ensure_ascii=False, indent=1), flush=True)
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    (out / f"{time.strftime('%Y%m%d-%H%M%S')}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()

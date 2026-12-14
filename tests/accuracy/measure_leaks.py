"""누수 판정 정확도.

  --only trend : 실제 프로세스의 추세 판정. 시간 조건을 1/30로 줄여 30분을 1분에 시험한다.
  --only check : 반복 검사 도구(leakcheck.py)의 판정과 위치.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil

from resource_guard.leaks import RULES, Rules, suspect

FIX = Path(__file__).resolve().parent.parent / "fixtures"
ROOT = FIX.parent.parent
SCALE = 30
FAST = Rules(
    warmup=RULES.warmup / SCALE, block=RULES.block / SCALE, min_span=RULES.min_span / SCALE,
    windows=tuple(w / SCALE for w in RULES.windows),
)
SHAPES = re.findall(r'"((?:leak|ok|limit)_\w+)"', (FIX / "trend_load.py").read_text(encoding="utf-8"))


def private(pid):
    """가상환경 실행기 아래의 실제 Python까지 포함한 값."""
    p = psutil.Process(pid)
    return sum(getattr(q.memory_info(), "private", q.memory_info().rss) for q in [p, *p.children(recursive=True)])


def trend(rounds, seed=0, batch=16, seconds=60.0, keep=None):
    jobs = [(s, seed + r) for r in range(rounds) for s in SHAPES]
    out = {s: {"n": 0, "flagged": 0} for s in SHAPES}
    for i in range(0, len(jobs), batch):
        running = []
        for shape, number in jobs[i : i + batch]:
            p = subprocess.Popen([sys.executable, str(FIX / "trend_load.py"), shape, str(seconds), str(number)])
            running.append((shape, p, time.time(), []))
        try:
            end = time.time() + seconds
            while time.time() < end:
                begin = time.time()
                for _, p, _, points in running:
                    points.append((time.time(), private(p.pid)))
                time.sleep(max(0, 1 - (time.time() - begin)))
            for shape, _, started, points in running:
                if keep is not None:
                    keep.append((shape, started, points))
                out[shape]["n"] += 1
                out[shape]["flagged"] += suspect(points, started, FAST) is not None
        finally:
            for _, p, *_ in running:
                for q in [*psutil.Process(p.pid).children(recursive=True), p]:
                    try:
                        q.kill()
                    except psutil.Error:
                        pass
                p.wait()
    return out


def check(rounds, seed=0):
    source = (FIX / "leak_cases.py").read_text(encoding="utf-8").splitlines()
    marked = {i for i, line in enumerate(source, 1) if "# LEAK" in line}
    cases = [m.group(1) for line in source if (m := re.match(r"def ((?:leak|ok|limit)_\w+)\(", line))]

    def one(case):
        r = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "leakcheck.py"), f"{FIX / 'leak_cases.py'}:{case}", "--json"],
            capture_output=True, timeout=300,
        )
        if r.returncode:
            raise RuntimeError(r.stderr.decode("utf-8", "replace"))
        data = json.loads(r.stdout)
        top = data["top_lines"][0]["frames"] if data["top_lines"] else []
        hit = any(int(f.rsplit(":", 1)[1]) in marked for f in top if "leak_cases.py" in f)
        return case, data["verdict"] == "confirmed", hit, data["kinds"]

    out = {c: {"n": 0, "confirmed": 0, "line_ok": 0, "kinds": []} for c in cases}
    with ThreadPoolExecutor(6) as pool:
        for case, confirmed, hit, kinds in pool.map(one, cases * rounds):
            row = out[case]
            row["n"] += 1
            row["confirmed"] += confirmed
            row["line_ok"] += hit
            row["kinds"] = sorted({*row["kinds"], *kinds})
    return out


def summary(table, key):
    out = {}
    for group in ("leak", "ok", "limit"):
        rows = [v for k, v in table.items() if k.startswith(group + "_")]
        out[group] = f"{sum(r[key] for r in rows)}/{sum(r['n'] for r in rows)}"
    return out


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--rounds", type=int, default=3)
    a.add_argument("--seed", type=int, default=0, help="추세 시험 프로그램의 첫 난수 번호")
    a.add_argument("--only", choices=["trend", "check"])
    args = a.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    for name, job, key in (("trend", trend, "flagged"), ("check", check, "confirmed")):
        if args.only in (None, name):
            table = job(args.rounds, args.seed)
            print(f"== {name}", summary(table, key))
            for case, row in table.items():
                print(f"  {case:<28}", row, flush=True)


if __name__ == "__main__":
    main()

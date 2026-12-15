"""누수 추세 판정과 반복 검사 도구 시험."""
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from resource_guard import leaks, sampler, session
from resource_guard.processes import Proc, start_time
from resource_guard.store import Store
from resource_guard.trend import analyze, block_minimums

ROOT = Path(__file__).resolve().parent.parent
MB = 1024**2


def series(shape, minutes=60, every=30, noise=3.0):
    """30초마다 잰 (시각, 바이트). shape는 진행률(0~1)을 받아 MB를 돌려준다."""
    rnd = random.Random(1)
    n = minutes * 60 // every
    return [(i * every, (200 + shape(i / n) + rnd.uniform(0, noise)) * MB) for i in range(n + 1)]


@pytest.mark.parametrize(
    "shape, expected",
    [
        (lambda t: 300 * t, True),
        (lambda t: 300 * int(t * 8) / 8, True),
        (lambda t: 300 * t + (t * 700 % 60), True),  # 톱니 모양으로 새는 경우
        (lambda t: 0, False),
        (lambda t: t * 700 % 60, False),
        (lambda t: 300 * min(1, t / 0.5), False),  # 절반에서 멈춘 캐시
        (lambda t: 300 * (t > 0.8), False),  # 뒤늦게 데이터를 읽음
        (lambda t: 300 * ((t > 0.3) + (t > 0.7)), False),
        (lambda t: 300 * (1 - t), False),
        (lambda t: 50 * t, False),  # 최소 증가량 100MB 미만
    ],
)
def test_suspect_shapes(shape, expected):
    assert (leaks.suspect(series(shape), 0) is not None) is expected


def test_suspect_needs_time_and_ignores_warmup():
    grow = lambda t: 300 * t  # noqa: E731
    assert leaks.suspect(series(grow, minutes=20), 0) is None
    assert leaks.suspect(series(grow, minutes=30), 0) is not None
    assert leaks.suspect([], 0) is None
    # 시작 5분 안에 다 늘어난 것은 준비 과정으로 본다.
    assert leaks.suspect(series(lambda t: 300 * min(1, t * 12)), 0) is None


def test_slope_and_interval():
    t = analyze([(i, 10.0 * i + (i % 3)) for i in range(30)])
    assert t.low <= 10 <= t.high and abs(t.slope - 10) < 0.2 and t.steady
    assert analyze([(i, i) for i in range(5)]) is None
    assert analyze([(1, i) for i in range(20)]) is None
    assert [y for _, y in block_minimums([(0, 5), (1, 3), (10, 9), (11, 8)], 10)] == [3, 8]


def fill(store, pid, started, now, gpu=False):
    rows = []
    for at, size in series(lambda t: 300 * t):
        main, vram = (100 * MB, int(size)) if gpu else (int(size), 0)
        rows.append((int(now - 3600 + at), pid, started, main, 1.0, vram))
    store.add_samples(rows)


def test_find_scope_and_kind(tmp_path):
    now = time.time()
    began = now - 7200
    procs = {
        pid: Proc(pid, 0, began, name, [], 1, 1.0)
        for pid, name in [(1, "python.exe"), (2, "chrome.exe"), (3, "tool.exe"), (4, "node.exe")]
    }
    with Store(tmp_path) as store:
        for pid in (1, 2, 3):
            fill(store, pid, began, now)
        fill(store, 4, began, now, gpu=True)
        fill(store, 5, began, now)  # 이미 끝난 프로세스
        store.add_processes([(3, began, "tool.exe", 9, 1.0, "s")])
        assert {(x["pid"], x["kind"]) for x in leaks.find(store, procs)} == {
            (1, "leak"), (3, "leak"), (4, "vram_leak"),
        }
        assert 2 in {x["pid"] for x in leaks.find(store, procs, everything=True)}
        procs[1].started += 5  # 같은 번호의 다른 프로세스
        assert 1 not in {x["pid"] for x in leaks.find(store, procs)}


def test_sampler_keeps_suspects_between_checks(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        started = start_time(psutil.Process(p.pid))

        with Store(tmp_path) as store, pytest.MonkeyPatch.context() as mp:
            hit = [{"pid": p.pid, "started": started, "kind": "leak"}]
            mp.setattr(leaks, "find", lambda *a, **k: hit)
            has = lambda: any(f[0] == p.pid and f[2] == "leak" for f in store.findings())  # noqa: E731
            sampler.sample_once(store, [])
            assert not has()
            sampler.sample_once(store, [], check_leaks=True)
            assert has()
            sampler.sample_once(store, [])
            assert has()  # 판정하지 않는 회차에는 유지
            hit.clear()
            sampler.sample_once(store, [], check_leaks=True)
            assert not has()
    finally:
        for q in [*psutil.Process(p.pid).children(recursive=True), p]:
            q.kill()


def test_summary_points_to_leak_command():
    leak = (1, 1.0, "leak", 300 * MB)
    other = (2, 1.0, "leftover", 300 * MB)
    assert "/resource-guard:leak" in session_line([leak])
    assert "/resource-guard:check" in session_line([leak, other])


def session_line(found):
    return session.summarize(found)


def check(target, *extra, cwd=None):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "leakcheck.py"), target, *extra],
        capture_output=True, timeout=120, cwd=cwd, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


@pytest.mark.parametrize("case, verdict", [("leak_dict_new_keys", "confirmed"), ("ok_cache_filling_40", "not_reproduced")])
def test_leakcheck(case, verdict):
    path = ROOT / "tests" / "fixtures" / "leak_cases.py"
    r = json.loads(check(f"{path}:{case}", "--json").stdout)
    assert r["verdict"] == verdict
    if verdict == "confirmed":
        line = int(r["top_lines"][0]["frames"][0].rsplit(":", 1)[1])
        assert "# LEAK" in path.read_text(encoding="utf-8").splitlines()[line - 1]


def test_leakcheck_from_project_folder_and_errors(tmp_path):
    (tmp_path / "한글 모듈.py").write_text("def ok():\n    pass\n\ndef bad():\n    raise ValueError('x')\n", encoding="utf-8")
    r = check("한글 모듈.py:ok", cwd=tmp_path)
    assert r.returncode == 0 and "재현되지 않음" in r.stdout.decode("utf-8")
    assert [p.name for p in tmp_path.iterdir()] == ["한글 모듈.py"]  # 프로젝트에 파일을 남기지 않는다
    assert check("한글 모듈.py:bad", cwd=tmp_path).returncode != 0
    assert check("잘못된형식", cwd=tmp_path).returncode != 0

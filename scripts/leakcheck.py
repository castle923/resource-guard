"""함수를 반복 실행해 메모리가 반복 횟수에 비례해 느는지 확인한다.

사용법: python leakcheck.py <파일.py:함수 | 모듈:함수> [--iterations 30] [--json]

검사할 프로젝트의 Python으로, 프로젝트 폴더에서 실행한다. 추가 설치는 필요 없다.
함수는 인자 없이 호출하며, 누수가 의심되는 작업을 한 번 수행해야 한다.
"""
from __future__ import annotations

import argparse
import array
import ctypes
import gc
import importlib
import importlib.util
import json
import os
import sys
import tracemalloc
from pathlib import Path

sys.dont_write_bytecode = True
_SRC = str(Path(__file__).resolve().parent.parent / "src")
sys.path.insert(0, _SRC)
from resource_guard.trend import analyze  # noqa: E402

sys.path.remove(_SRC)

KB = 1024
MB = 1024**2
WARMUP = 5
MIN_PYTHON = 1 * KB  # 반복당 최소 증가량
MIN_NATIVE = 64 * KB
MIN_VRAM = 64 * KB


def _private_reader():
    """현재 프로세스의 private 메모리를 읽는 함수."""
    if os.name == "nt":
        class Counters(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32)] + [
                (f"f{i}", ctypes.c_size_t) for i in range(9)
            ]

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        query = kernel32.K32GetProcessMemoryInfo
        query.argtypes = [ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_uint32]
        me, counters = kernel32.GetCurrentProcess(), Counters()
        counters.cb = ctypes.sizeof(Counters)

        def read():
            if not query(me, ctypes.byref(counters), counters.cb):
                raise ctypes.WinError()
            return counters.f8  # PrivateUsage

        return read

    def read():
        with open("/proc/self/smaps_rollup") as f:
            return sum(int(line.split()[1]) * KB for line in f if line.startswith("Private_"))

    return read


def _vram():
    """PyTorch가 실제로 쓰는 VRAM. 해제 후 쥐고 있는 캐시는 세지 않는다."""
    torch = sys.modules.get("torch")
    try:
        return torch.cuda.memory_allocated() if torch and torch.cuda.is_initialized() else 0
    except Exception:
        return 0


def load(target: str):
    place, _, name = target.rpartition(":")
    if not place or not name:
        raise SystemExit("대상은 '파일.py:함수' 또는 '모듈:함수' 형식이어야 합니다.")
    sys.path.insert(0, os.getcwd())
    if place.endswith(".py"):
        path = Path(place).resolve()
        sys.path.insert(0, str(path.parent))
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[path.stem] = module
        spec.loader.exec_module(module)
    else:
        module = importlib.import_module(place)
    return getattr(module, name)


def judge(values: dict[str, list[float]]) -> dict:
    """종류별 증가 추세. 초반 반복은 준비 구간으로 보고 제외한다."""
    trends = {}
    for kind, ys in values.items():
        trend = analyze([(i, y) for i, y in enumerate(ys) if i >= WARMUP])
        trends[kind] = trend
    python, private, vram = trends["python"], trends["private"], trends["vram"]
    found = []
    if python and python.steady and python.slope >= MIN_PYTHON:
        found.append("python")
    # tracemalloc에 잡히지 않는 증가만 네이티브로 본다.
    if private and private.steady and private.slope >= MIN_NATIVE:
        if not python or python.slope < 0.2 * private.slope:
            found.append("native")
    if vram and vram.steady and vram.slope >= MIN_VRAM:
        found.append("vram")
    return {"found": found, "trends": trends}


def run(func, iterations: int) -> dict:
    total = iterations * 3
    read = _private_reader()
    # 측정값을 담을 자리를 미리 잡아, 검사 도구의 할당이 결과에 섞이지 않게 한다.
    data = {k: array.array("d", [0.0]) * total for k in ("python", "private", "vram")}
    tracemalloc.start(8)
    first = None
    ignore = (
        tracemalloc.Filter(False, __file__), tracemalloc.Filter(False, tracemalloc.__file__),
        tracemalloc.Filter(False, "<frozen importlib._bootstrap>"),
    )

    def rounds(begin: int, end: int) -> None:
        nonlocal first
        for i in range(begin, end):
            func()
            gc.collect()
            data["python"][i] = tracemalloc.get_traced_memory()[0] - held
            data["private"][i] = read()
            data["vram"][i] = _vram()
            if i == WARMUP:
                first = take()

    held = 0

    def take():
        nonlocal held
        before = tracemalloc.get_traced_memory()[0]
        snap = tracemalloc.take_snapshot().filter_traces(ignore)
        gc.collect()
        held += tracemalloc.get_traced_memory()[0] - before
        return snap

    rounds(0, iterations)
    done = iterations
    result = judge({k: v[:done] for k, v in data.items()})
    if result["found"]:
        # 상한이 있는 캐시가 채워지는 중일 수 있어, 세 배까지 늘려 계속 느는지 본다.
        rounds(iterations, total)
        done = total
        result = judge({k: v[:done] for k, v in data.items()})

    lines = []
    if "python" in result["found"]:
        own = (__file__, analyze.__code__.co_filename)
        grown: dict[tuple, list[int]] = {}
        for stat in take().compare_to(first, "traceback"):
            frames = tuple(f"{f.filename}:{f.lineno}" for f in reversed(stat.traceback) if f.filename not in own)
            if frames:
                total_diff = grown.setdefault(frames, [0, 0])
                total_diff[0] += stat.size_diff
                total_diff[1] += stat.count_diff
        span = done - 1 - WARMUP
        floor = 0.05 * result["trends"]["python"].slope
        for frames, (size, objects) in sorted(grown.items(), key=lambda x: -x[1][0])[:5]:
            if size / span >= floor:
                lines.append({"bytes_per_iteration": round(size / span), "objects": objects, "frames": list(frames)})
    tracemalloc.stop()
    return {
        "verdict": "confirmed" if result["found"] else "not_reproduced",
        "kinds": result["found"], "iterations": done, "python": sys.version.split()[0],
        "per_iteration_bytes": {
            k: None if t is None else [round(t.slope), round(t.low), round(t.high)]
            for k, t in result["trends"].items()
        },
        "top_lines": lines,
    }


NAMES = {"python": "Python 객체", "native": "네이티브 메모리(C/C++ 등)", "vram": "VRAM(PyTorch)"}


def unit(n: float) -> str:
    return f"{n / MB:.2f}MB" if abs(n) >= MB else f"{n / KB:.1f}KB"


def render(r: dict) -> str:
    out = [f"반복 {r['iterations']}회, 앞의 {WARMUP}회는 제외"]
    if r["verdict"] == "confirmed":
        out.append("결과: 확인됨. 반복할 때마다 계속 늘어납니다 (" + ", ".join(NAMES[k] for k in r["kinds"]) + ")")
    else:
        out.append("결과: 재현되지 않음. 이 함수의 반복만으로는 꾸준한 증가가 보이지 않습니다.")
    for key, label in (("python", "Python 객체"), ("private", "프로세스 전체"), ("vram", "VRAM")):
        v = r["per_iteration_bytes"][key]
        if v and (key != "vram" or any(v)):
            out.append(f"  {label}: 반복당 {unit(v[0])} (95% 구간 {unit(v[1])} ~ {unit(v[2])})")
    if r["verdict"] == "confirmed":
        out.append("  (프로세스 전체에는 위치를 기록하는 검사 도구의 메모리도 들어 있어 실제보다 큽니다)")
    if r["top_lines"]:
        out.append("많이 늘어난 위치 (안쪽 호출이 먼저):")
        for line in r["top_lines"]:
            out.append(f"  반복당 {unit(line['bytes_per_iteration'])}, 객체 {line['objects']}개 증가")
            out += [f"    {f}" for f in line["frames"][:4]]
    if r["kinds"] == ["native"]:
        out.append("네이티브 메모리는 코드 줄을 알 수 없습니다. 작업을 나눠 다시 검사해 범위를 좁히세요.")
    if r["verdict"] == "confirmed":
        out.append(f"상한이 반복 {r['iterations']}회보다 큰 캐시도 이렇게 보일 수 있으니 코드를 확인하세요.")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description="함수를 반복 실행해 메모리 누수를 확인한다")
    parser.add_argument("target")
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.iterations < 20:
        parser.error("--iterations는 20 이상이어야 합니다")
    result = run(load(args.target), args.iterations)
    sys.stdout.reconfigure(encoding="utf-8" if args.json else None, errors="replace")
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else render(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

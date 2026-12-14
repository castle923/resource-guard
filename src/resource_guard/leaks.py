"""기록에서 누수가 의심되는 프로세스를 찾는다. 여기서는 '의심'까지만 판정한다."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from .processes import Proc
from .store import Store
from .trend import Trend, analyze, block_minimums

MB = 1024**2
# 개발할 때 쓰는 실행 환경. 브라우저나 게임은 늘어나는 것이 흔해 기본으로는 알리지 않는다.
_RUNTIME = re.compile(r"(?i)^(python[\d.]*w?|node|java|javaw|dotnet|ruby|php|bun|deno|julia|rterm|rscript)(\.exe)?$")


@dataclass(frozen=True)
class Rules:
    warmup: float = 300  # 시작 직후의 준비 구간(초)
    block: float = 120  # 최솟값을 뽑는 구간(초)
    min_span: float = 1200  # 최소 관찰 시간(초)
    windows: tuple[float, ...] = (3 * 3600, 24 * 3600)
    min_gain: float = 100 * MB
    min_ratio: float = 0.10
    max_blocks: int = 90


RULES = Rules()


def suspect(points: list[tuple[float, float]], started: float, rules: Rules = RULES) -> Trend | None:
    """(시각, 바이트) 기록이 누수 의심 조건을 모두 만족하면 추세를 돌려준다."""
    points = [(x, y) for x, y in points if x >= started + rules.warmup]
    for window in rules.windows:
        if not points:
            return None
        recent = [p for p in points if p[0] >= points[-1][0] - window]
        span = recent[-1][0] - recent[0][0]
        if span < rules.min_span:
            continue
        blocks = block_minimums(recent, max(rules.block, span / rules.max_blocks))
        trend = analyze(blocks)
        if trend and trend.steady and trend.gain >= max(rules.min_gain, trend.start * rules.min_ratio):
            return trend
    return None


def is_runtime(name: str) -> bool:
    return bool(_RUNTIME.match(name))


def find(store: Store, procs: dict[int, Proc], everything: bool = False, rules: Rules = RULES) -> list[dict]:
    """살아 있는 프로세스 중 누수가 의심되는 것. 기본은 세션이 띄운 것과 개발용 실행 환경만 본다."""
    ours = {(pid, started) for pid, started, *_ in store.ledger()}
    since = time.time() - max(rules.windows)
    out = []
    for pid, started in store.sampled_processes(since):
        proc = procs.get(pid)
        if proc is None or proc.started != started:
            continue
        if not everything and (pid, started) not in ours and not is_runtime(proc.name):
            continue
        rows = store.usage_points(pid, started, since)
        for kind, column in (("leak", 1), ("vram_leak", 2)):
            trend = suspect([(r[0], r[column]) for r in rows if r[column] is not None], started, rules)
            if trend:
                out.append({"pid": pid, "started": started, "name": proc.name, "kind": kind, "trend": trend})
    return sorted(out, key=lambda x: -x["trend"].slope)

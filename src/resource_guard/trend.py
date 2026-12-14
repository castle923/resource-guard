"""증가 추세 판정. 사용자 환경에서도 돌도록 표준 라이브러리만 쓴다."""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median

MIN_POINTS = 9
# 관찰 구간을 넷으로 나눴을 때 다음 구간으로 갈 때마다 있어야 하는 최소 증가 비율
MIN_SHARE = 0.15


@dataclass
class Trend:
    slope: float  # x 1단위당 증가량
    low: float  # 95% 신뢰구간
    high: float
    gain: float  # 처음과 끝의 차이
    start: float
    shares: tuple[float, float, float]  # 구간 사이의 바닥 증가량

    @property
    def steady(self) -> bool:
        """신뢰구간이 0보다 크고, 처음부터 끝까지 고르게 늘었는가."""
        return self.low > 0 and self.gain > 0 and min(self.shares) >= MIN_SHARE * self.gain


def analyze(points: list[tuple[float, float]]) -> Trend | None:
    """Theil–Sen 기울기와 신뢰구간. 점이 부족하면 None."""
    n = len(points)
    if n < MIN_POINTS:
        return None
    points = sorted(points)
    slopes = sorted(
        (points[j][1] - points[i][1]) / (points[j][0] - points[i][0])
        for i in range(n)
        for j in range(i + 1, n)
        if points[j][0] > points[i][0]
    )
    if not slopes:
        return None
    # Sen(1968)의 신뢰구간. 연속 측정값은 독립이 아니어서 실제보다 좁을 수 있다.
    width = 1.96 * (n * (n - 1) * (2 * n + 5) / 18) ** 0.5
    low = slopes[max(0, int((len(slopes) - width) / 2))]
    high = slopes[min(len(slopes) - 1, int((len(slopes) + width) / 2))]

    def level(i: int) -> float:
        """튀는 값 하나에 흔들리지 않도록 이웃 세 점의 중앙값을 쓴다."""
        i = min(max(i, 1), n - 2)
        return median(y for _, y in points[i - 1 : i + 2])

    # 넷으로 나눈 구간의 바닥끼리 비교해, 오르내리는 모양에 흔들리지 않게 한다.
    floors = [min(y for _, y in points[round(q * n / 4) : round((q + 1) * n / 4)]) for q in range(4)]
    shares = tuple(b - a for a, b in zip(floors, floors[1:]))
    start, end = level(0), level(n - 1)
    return Trend(median(slopes), low, high, end - start, start, shares)


def block_minimums(points: list[tuple[float, float]], size: float) -> list[tuple[float, float]]:
    """구간별 최솟값. 할당과 해제로 생기는 톱니 모양을 걸러 낸다."""
    blocks: dict[int, float] = {}
    for x, y in points:
        key = int(x // size)
        blocks[key] = min(y, blocks.get(key, y))
    return [((key + 0.5) * size, y) for key, y in sorted(blocks.items())]

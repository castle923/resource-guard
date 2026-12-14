"""시간에 따라 메모리 모양이 달라지는 프로그램: trend_load.py <모양> <초> <시드>"""
import random
import sys
import time

MB = 1024**2
shape, total, seed = sys.argv[1], float(sys.argv[2]), int(sys.argv[3])
rnd = random.Random(seed)
size = rnd.uniform(150, 350)  # 전체 증가량(MB)
jitter = rnd.uniform(5, 40)
cycle = rnd.randrange(4, 41)  # 톱니 주기: 0.8~8초
held, temp = [bytearray(b"\x01") * (rnd.randrange(20, 120) * MB)], []
kept = 0.0


def target(t):
    """진행률 t(0~1)에서 붙잡고 있을 양(MB)."""
    if shape in ("leak_steady", "leak_sawtooth", "leak_noisy"):
        return size * t
    if shape == "leak_steps":
        return size * int(t * 8) / 8
    if shape == "limit_slow_40mb":
        return 40 * t
    if shape in ("ok_flat", "ok_sawtooth", "ok_noisy"):
        return 0
    if shape == "ok_load_then_hold":
        return size * min(1, t / 0.15)
    if shape == "ok_cache_half":
        return size * min(1, t / 0.5)
    if shape == "ok_two_loads":
        return size * ((t > 0.3) + (t > 0.7)) / 2
    if shape == "ok_late_load":
        return size * (t > 0.8)
    if shape == "limit_cache_85":
        return size * min(1, t / 0.85)
    raise SystemExit(shape)


begin = time.monotonic()
step = 0
while (t := (time.monotonic() - begin) / total) < 1.3:
    while kept < target(min(t, 1)):
        held.append(bytearray(b"\x01") * (2 * MB))
        kept += 2
    step += 1
    if "sawtooth" in shape:
        temp = temp + [bytearray(b"\x01") * int(jitter * 4 / cycle * MB)] if step % cycle else []
    elif "noisy" in shape:
        temp = [bytearray(b"\x01") * (int(rnd.uniform(0, jitter * 2)) * MB)]
    time.sleep(0.2)

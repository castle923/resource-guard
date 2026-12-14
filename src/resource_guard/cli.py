from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .scan import scan

STATUS = {"normal": "정상", "idle": "유휴", "orphan": "고아", "review": "검토 필요"}
EXECUTION = {
    "idle": "쉬는 중",
    "busy": "계산 중",
    "no_reply": "응답 없음(계산 중이거나 멈춤)",
    "not_checked": "확인 안 함",
}


def size(n: float | None) -> str:
    if n is None:
        return "알 수 없음"
    return f"{n / 1024**3:.1f}GB" if n >= 1024**3 else f"{n / 1024**2:.0f}MB"


def render(r: dict, top: int) -> str:
    s = r["system"]
    cpu = "알 수 없음" if s["cpu_percent"] is None else f"{s['cpu_percent']}%"
    out = [f"CPU {cpu}  |  메모리 {size(s['memory_used_bytes'])} / {size(s['memory_total_bytes'])}"]
    for g in s["gpus"] or []:
        util = "알 수 없음" if g["utilization_percent"] is None else f"{g['utilization_percent']}%"
        out.append(f"{g['name']}: 사용률 {util}  |  VRAM {size(g['used_bytes'])} / {size(g['total_bytes'])}")
    if s["gpus"] is None:
        out.append("GPU: 확인할 수 없음")

    out.append(f"\n[Jupyter 커널 {len(r['kernels'])}개]")
    for k in r["kernels"]:
        mark = "" if k["complete"] else " (일부 값 누락)"
        out.append(
            f"  PID {k['pid']}  {STATUS[k['status']]}  |  {EXECUTION.get(k['execution'], k['execution'])}"
            f"  |  메모리 {size(k['private_bytes'])}{mark}"
        )
        out.append(f"      이유: {', '.join(k['reasons'])}")
    if any(k["status"] in ("orphan", "idle") for k in r["kernels"]):
        out.append("  주의: 커널을 끄면 저장하지 않은 변수는 복구할 수 없습니다.")

    if r["idle_processes"]:
        out.append("\n[오래 쉬고 있는 프로세스] 참고용이며 정리 대상이라는 뜻이 아닙니다.")
        for p in r["idle_processes"][:top]:
            out.append(f"  PID {p['pid']}  {p['name']}  |  메모리 {size(p['private_bytes'])}  |  {p['age_minutes']}분 전 시작")

    out.append(f"\n[메모리 상위 {top}개]")
    for p in r["processes"][:top]:
        cpu = "-" if p["cpu_percent"] is None else f"{p['cpu_percent']:.1f}%"
        out.append(f"  PID {p['pid']:<7} {p['name'][:28]:<28} {size(p['private_bytes']):>8}  CPU {cpu}")
    out.append("\nCPU는 논리 코어 1개를 100%로 계산합니다. 이 명령은 어떤 프로세스도 종료하지 않습니다.")
    return "\n".join(out)


def status(data: Path) -> str:
    from . import sampler
    from .processes import is_alive
    from .session import LABELS
    from .store import Store

    with Store(data) as store:
        sessions = [s for s in store.open_sessions() if is_alive(s[1], s[2])]
        found = [f for f in store.findings() if is_alive(f[0], f[1])]
        count, last = store.sample_stats()
        used = store.used_bytes()
    running = "실행 중" if sampler.is_running(data) else "꺼짐"
    ago = f"{time.time() - last:.0f}초 전" if last else "없음"
    out = [
        f"샘플러: {running}  |  감시 중인 세션 {len(sessions)}개  |  마지막 측정 {ago}",
        f"기록: {count}건, {size(used)}",
        f"발견: {len(found)}건",
    ]
    out += [f"  PID {pid}  {LABELS.get(kind, kind)}  |  메모리 {size(mem)}" for pid, _, kind, mem in found]
    return "\n".join(out)


def history(data: Path, pid: int, minutes: float) -> str:
    from .store import Store

    with Store(data) as store:
        rows = store.history(pid, minutes)
    if not rows:
        return f"PID {pid}의 기록이 없습니다. 메모리 100MB 이상이거나 세션이 띄운 프로세스만 기록합니다."
    step = max(1, (len(rows) - 1) // 15)
    shown = rows[::step]
    if shown[-1] is not rows[-1]:
        shown.append(rows[-1])
    out = [f"PID {pid}  |  측정 {len(rows)}회"]
    for r in shown:
        at = time.strftime("%m-%d %H:%M:%S", time.localtime(r["at"]))
        out.append(f"  {at}  메모리 {size(r['private_bytes']):>8}  VRAM {size(r['vram_bytes']):>8}")
    return "\n".join(out)


def main(argv: list[str] | None = None, script: Path | None = None) -> int:
    parser = argparse.ArgumentParser(prog="resource-guard")
    parser.add_argument(
        "--data", type=Path, default=os.environ.get("RESOURCE_GUARD_DATA"), help="기록을 저장하는 폴더"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("scan", help="사용량과 버려진 커널 조회 (읽기 전용)")
    p.add_argument("--json", action="store_true", help="JSON으로 출력")
    p.add_argument("--interval", type=float, default=1.0, help="CPU를 재는 시간(초)")
    p.add_argument("--top", type=int, default=10, help="표시할 프로세스 수")
    p.add_argument("--no-probe", action="store_true", help="부모 없는 커널에 상태를 묻지 않음")
    sub.add_parser("status", help="샘플러와 기록 상태")
    p = sub.add_parser("history", help="프로세스의 메모리 기록")
    p.add_argument("--pid", type=int, required=True)
    p.add_argument("--minutes", type=float, default=120)
    p = sub.add_parser("sampler", help="(내부용) 샘플러 실행")
    p.add_argument("--interval", type=float, default=30.0)
    p.add_argument("--grace", type=float, default=120.0)
    sub.add_parser("session-start", help="(내부용) 세션 시작 훅")
    args = parser.parse_args(argv)

    if args.command == "scan":
        if args.interval <= 0:
            parser.error("--interval은 0보다 커야 합니다")
        result = scan(args.interval, probe=not args.no_probe)
        if args.json:
            sys.stdout.reconfigure(encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            sys.stdout.reconfigure(errors="replace")
            print(render(result, args.top))
        return 0

    if args.data is None:
        parser.error("--data가 필요합니다")
    if args.command == "sampler":
        from . import sampler

        return sampler.run(args.data, args.interval, args.grace)
    if args.command == "session-start":
        from .session import start

        payload = json.loads(sys.stdin.buffer.read() or b"{}")
        sys.stdout.reconfigure(encoding="utf-8")
        text = start(payload, args.data, script or Path(sys.argv[0]).resolve())
        if text:
            print(text)
        return 0
    sys.stdout.reconfigure(errors="replace")
    print(status(args.data) if args.command == "status" else history(args.data, args.pid, args.minutes))
    return 0

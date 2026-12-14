from __future__ import annotations

import argparse
import json
import sys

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="resource-guard")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("scan", help="사용량과 버려진 커널 조회 (읽기 전용)")
    p.add_argument("--json", action="store_true", help="JSON으로 출력")
    p.add_argument("--interval", type=float, default=1.0, help="CPU를 재는 시간(초)")
    p.add_argument("--top", type=int, default=10, help="표시할 프로세스 수")
    p.add_argument("--no-probe", action="store_true", help="부모 없는 커널에 상태를 묻지 않음")
    args = parser.parse_args(argv)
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

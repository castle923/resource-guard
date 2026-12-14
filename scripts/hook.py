"""훅 진입점: hook.py <start|end> <데이터 폴더>

표준 라이브러리만 쓴다. 어떤 오류도 Claude Code 작업을 막지 않도록 항상 0으로 끝난다.
"""
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent


def emit(message: str, guide: str) -> None:
    """화면에 직접 표시하고 Claude의 문맥에도 넣는다. Claude가 전하지 않아도 사용자가 볼 수 있다."""
    print(json.dumps({
        "systemMessage": message,
        "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": f"{message}\n{guide}"},
    }))


def start(raw: bytes, data: Path) -> None:
    python = data / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not (data / "venv" / "ready").is_file() or not python.is_file():
        emit(
            "[Resource Guard] 아직 준비되지 않아 감시하지 않습니다. /resource-guard:setup 을 한 번 실행하세요.",
            "첫 답변에서 이 내용을 사용자에게 한 줄로 알리세요.",
        )
        return
    done = subprocess.run(
        [str(python), str(HERE / "rg.py"), "--data", str(data), "session-start"],
        input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if done.returncode:
        raise RuntimeError(done.stderr.decode("utf-8", "replace"))
    message = done.stdout.decode("utf-8", "replace").strip()
    if message:
        emit(
            message,
            "첫 답변에서 이 내용을 사용자에게 한 줄로 알리세요. 꺼도 된다고 말하지 말고, 요청 없이 종료하지 마세요.",
        )


def end(raw: bytes, data: Path) -> None:
    if not (data / "resource-guard.db").is_file():
        return
    sys.path.insert(0, str(HERE.parent / "src"))
    from resource_guard.store import Store

    with Store(data, timeout=0.5) as store:
        store.end_session(json.loads(raw)["session_id"])


def main() -> None:
    mode, data = sys.argv[1], Path(sys.argv[2])
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        {"start": start, "end": end}[mode](sys.stdin.buffer.read(), data)
    except Exception:
        try:
            data.mkdir(parents=True, exist_ok=True)
            log = data / "hook.log"
            flag = "w" if log.exists() and log.stat().st_size > 256 * 1024 else "a"
            with open(log, flag, encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S\n") + traceback.format_exc() + "\n")
        except OSError:
            pass


main()

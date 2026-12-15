"""전용 가상환경을 만든다: setup_env.py <데이터 폴더>. 기존 Python 환경은 바꾸지 않는다.

다시 실행해도 된다. 감시가 도는 중이면 가상환경의 python 파일이 잠겨 있으므로,
가상환경이 이미 있으면 새로 만들지 않고 라이브러리만 맞춘다.
준비 완료 표시(ready)는 설치가 성공한 뒤에만 쓴다. 실패해도 지우지 않는다.
"""
import subprocess
import sys
import venv
from pathlib import Path


def env_python(env: Path) -> Path:
    return env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def setup(data: Path, requirements: Path, create=venv.create, run=subprocess.run) -> bool:
    """가상환경이 이미 있었으면 True를 돌려준다."""
    env = data / "venv"
    python = env_python(env)
    existed = python.exists()
    if not existed:
        create(env, with_pip=True)
    run(
        [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", str(requirements)],
        check=True,
    )
    if sys.platform != "win32":  # 스킬의 명령이 Windows 경로를 쓰므로 같은 경로로도 실행되게 한다
        link = env / "Scripts" / "python.exe"
        link.parent.mkdir(exist_ok=True)
        if not link.is_symlink():
            link.symlink_to("../bin/python")
    (env / "ready").write_text("ok")
    return existed


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    if sys.version_info < (3, 10):
        raise SystemExit("Python 3.10 이상이 필요합니다.")
    requirements = Path(__file__).resolve().parent / "requirements.txt"
    try:
        existed = setup(Path(sys.argv[1]), requirements)
    except subprocess.CalledProcessError:
        raise SystemExit(
            "라이브러리 설치에 실패했습니다. 위 오류를 확인해 주세요. "
            "감시 중이라 파일이 잠겼다면 Claude Code 세션을 모두 닫고 2분 뒤 다시 실행하세요."
        )
    if existed:
        print("이미 준비되어 있어 라이브러리만 확인했습니다. 감시는 그대로 동작합니다.")
    else:
        print("준비가 끝났습니다. 다음 세션부터 자동으로 감시합니다.")

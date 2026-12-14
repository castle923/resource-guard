"""전용 가상환경을 만든다: setup_env.py <데이터 폴더>. 기존 Python 환경은 바꾸지 않는다."""
import subprocess
import sys
import venv
from pathlib import Path

sys.stdout.reconfigure(errors="replace")
if sys.version_info < (3, 10):
    raise SystemExit("Python 3.10 이상이 필요합니다.")

env = Path(sys.argv[1]) / "venv"
ready = env / "ready"
ready.unlink(missing_ok=True)
venv.create(env, with_pip=True)
python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
requirements = Path(__file__).resolve().parent / "requirements.txt"
subprocess.run(
    [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", str(requirements)],
    check=True,
)
ready.write_text("ok")
print("준비가 끝났습니다. 다음 세션부터 자동으로 감시합니다.")

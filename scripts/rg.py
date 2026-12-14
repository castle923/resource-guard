"""플러그인 폴더의 코드로 명령을 실행한다. 패키지를 설치하지 않고 경로만 연결한다."""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from resource_guard.cli import main  # noqa: E402

raise SystemExit(main(script=Path(__file__).resolve()))

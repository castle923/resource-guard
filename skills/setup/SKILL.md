---
name: setup
description: Resource Guard가 쓸 전용 Python 환경을 준비한다. 설치 후 한 번만 실행한다.
disable-model-invocation: true
---

# Resource Guard 준비

플러그인 전용 폴더에 가상환경을 만들고 PyPI에서 `psutil`, `nvidia-ml-py`, `jupyter_client`를 설치한다. 기존 Python 환경은 바뀌지 않는다.

```bash
python "${CLAUDE_PLUGIN_ROOT}/scripts/setup_env.py" "${CLAUDE_PLUGIN_DATA}"
```

`python` 명령이 없다는 오류면(Ubuntu, WSL) 같은 명령을 `python3`으로 실행한다. `ensurepip`이 없다는 오류면 `sudo apt install python3-venv`를 직접 실행해 달라고 안내한다.

성공하면 다음 세션부터 자동으로 감시한다고 알린다. 실패하면 오류를 그대로 보여 주고, 다른 방법으로 설치를 시도하지 않는다.

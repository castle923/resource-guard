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

성공하면 다음 세션부터 자동으로 감시한다고 알린다. 실패하면 오류를 그대로 보여 주고, 다른 방법으로 설치를 시도하지 않는다.

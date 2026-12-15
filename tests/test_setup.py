import importlib.util
import subprocess
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "setup_env", Path(__file__).resolve().parents[1] / "scripts" / "setup_env.py")
setup_env = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(setup_env)


def fake_create(env, with_pip):
    python = setup_env.env_python(env)
    python.parent.mkdir(parents=True)
    python.write_text("")


def test_first_run_creates_env_and_marks_ready(tmp_path):
    calls = []
    existed = setup_env.setup(tmp_path, Path("req.txt"), create=fake_create,
                              run=lambda cmd, check: calls.append(cmd))
    assert existed is False and len(calls) == 1
    assert (tmp_path / "venv" / "ready").read_text() == "ok"


def test_rerun_keeps_locked_env(tmp_path):
    fake_create(tmp_path / "venv", True)

    def locked(env, with_pip):
        raise PermissionError("pythonw.exe 사용 중")

    existed = setup_env.setup(tmp_path, Path("req.txt"), create=locked, run=lambda cmd, check: None)
    assert existed is True
    assert (tmp_path / "venv" / "ready").exists()


def test_failed_install_keeps_ready_mark(tmp_path):
    fake_create(tmp_path / "venv", True)
    (tmp_path / "venv" / "ready").write_text("ok")

    def fail(cmd, check):
        raise subprocess.CalledProcessError(1, cmd)

    with pytest.raises(subprocess.CalledProcessError):
        setup_env.setup(tmp_path, Path("req.txt"), run=fail)
    assert (tmp_path / "venv" / "ready").read_text() == "ok"

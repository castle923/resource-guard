import json
import sys
from datetime import datetime, timezone

import pytest

from resource_guard import jupyter
from resource_guard.processes import Proc, link_children, parent_of, redact, total, tree
from resource_guard.scan import classify_kernel


def proc(pid, ppid, started, cmdline=None, name="python.exe"):
    return Proc(pid, ppid, started, name, cmdline, 100, 1.0)


def test_parent_alive_missing_and_reused_pid():
    procs = {1: proc(1, 0, 10), 2: proc(2, 1, 20), 3: proc(3, 99, 20), 4: proc(4, 5, 20), 5: proc(5, 0, 50)}
    assert parent_of(procs[2], procs).pid == 1
    assert parent_of(procs[3], procs) is None
    assert parent_of(procs[4], procs) is None  # 부모 PID가 나중에 재사용됨


def test_tree_survives_cycles():
    procs = {1: proc(1, 2, 10), 2: proc(2, 1, 10)}
    link_children(procs)
    assert sorted(tree(1, procs)) == [1, 2]


def test_total_keeps_unknown_distinct_from_zero():
    assert total([None, None]) == (None, False)
    assert total([1, None]) == (1, False)
    assert total([0, 2]) == (2, True)


@pytest.mark.parametrize(
    "args",
    [
        ["app", "--token", "abc123secret"],
        ["app", "--api-key=abc123secret"],
        ["app", "PASSWORD=abc123secret"],
        ["app", "--IdentityProvider.token=abc123secret"],
        ["app", "https://user:abc123secret@host/x"],
        ["app", "http://localhost:8888/?token=abc123secret"],
        ["app", "ghp_abc123secretabc"],
    ],
)
def test_redact_hides_secrets(args):
    assert "abc123secret" not in redact(args)


def test_redact_keeps_normal_arguments():
    assert redact(["python", "train.py", "--epochs", "3"]) == "python train.py --epochs 3"


@pytest.mark.parametrize(
    "cmdline,name,expected",
    [
        (["python", "-m", "ipykernel_launcher", "-f", "a.json"], "python.exe", True),
        (["python", "-Xfrozen_modules=off", "-m", "ipykernel_launcher", "--f=a.json"], "python.exe", True),
        (["python", r"C:\x\ipykernel_launcher.py", "-f", "a.json"], "pythonw.exe", True),
        (["python", "-c", "print('-m ipykernel_launcher')"], "python.exe", False),
        (["python", "x.py", "-m", "ipykernel_launcher"], "python.exe", False),
        (["pwsh", "-m", "ipykernel_launcher"], "pwsh.exe", False),
        (None, "python.exe", False),
    ],
)
def test_is_kernel(cmdline, name, expected):
    assert jupyter.is_kernel(proc(1, 0, 1, cmdline, name)) is expected


def test_venv_launcher_is_one_kernel_and_worker_is_not_kernel():
    cmd = ["python", "-m", "ipykernel_launcher", "-f", "C:/r/kernel-abc-1.json"]
    procs = {1: proc(1, 99, 10, cmd), 2: proc(2, 1, 10, cmd), 3: proc(3, 2, 11, ["python", "-c", "x"])}
    link_children(procs)
    (k,) = jupyter.find_kernels(procs)
    assert (k.root, sorted(k.pids), k.kernel_id) == (1, [1, 2], "abc-1")


BASE = dict(
    has_parent=False, in_server=False, servers_complete=True,
    external_client=False, idle_min=None, server_state=None,
)


@pytest.mark.parametrize(
    "change,expected",
    [
        ({}, "orphan"),
        ({"has_parent": True}, "normal"),
        ({"external_client": True}, "normal"),
        ({"external_client": None}, "review"),
        ({"servers_complete": False}, "review"),
        ({"in_server": True, "server_state": "idle", "idle_min": 61}, "idle"),
        ({"in_server": True, "server_state": "idle", "idle_min": 59}, "normal"),
        ({"in_server": True, "server_state": "starting", "idle_min": 61}, "idle"),
        ({"in_server": True, "server_state": "busy", "idle_min": 600}, "normal"),
    ],
)
def test_classify(change, expected):
    assert classify_kernel(**{**BASE, **change})[0] == expected


def test_idle_minutes():
    now = datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)
    assert jupyter.idle_minutes("2026-01-01T00:00:00.000000Z", now) == 60
    assert jupyter.idle_minutes("bad", now) is None
    assert jupyter.idle_minutes(None, now) is None


def test_token_is_not_sent_to_remote_server(tmp_path, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("외부로 요청함")

    monkeypatch.setattr(jupyter._OPENER, "open", refuse)
    info = {"pid": 1, "url": "http://example.com:8888/", "token": "t"}
    (tmp_path / "jpserver-1.json").write_text(json.dumps(info))
    assert jupyter.server_kernels({1: proc(1, 0, 1)}, tmp_path) == ({}, False)


def test_dead_server_file_is_ignored(tmp_path):
    (tmp_path / "jpserver-7.json").write_text(json.dumps({"pid": 7, "url": "http://localhost:1/"}))
    assert jupyter.server_kernels({}, tmp_path) == ({}, True)


def test_cli_json(capfd):
    from resource_guard.cli import main

    assert main(["scan", "--json", "--interval", "0.1"]) == 0
    out = json.loads(capfd.readouterr().out)
    assert out["system"]["memory_total_bytes"] > 0
    assert any(p["name"].lower().startswith("python") for p in out["processes"]), sys.executable

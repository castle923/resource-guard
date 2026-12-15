from resource_guard import runtimes
from resource_guard.processes import Proc, link_children

MB = 1024**2
NOW = 100_000.0


def make(*rows):
    procs = {}
    for pid, ppid, name, started, private, cpu_s, cpu_now, *cmd in rows:
        procs[pid] = Proc(pid, ppid, started, name, cmd or [name], private, cpu_s, cpu_now)
    link_children(procs)
    return procs


def kinds(procs, skip=(), history=None):
    return {pid: kind for pid, kind, _ in runtimes.find(procs, set(skip), ["c:/rg"], history, NOW)}


def test_stray_and_idle_from_terminal():
    procs = make(
        (1, 0, "explorer.exe", 0, 50 * MB, 10, 0),
        (2, 1, "powershell.exe", 1000, 50 * MB, 1, 0),
        (3, 1, "claude.exe", 0, 50 * MB, 10, 0),
        (4, 3, "cmd.exe", 1000, 5 * MB, 0, 0, "cmd", "/c", "npx", "server"),
        (10, 2, "node.exe", NOW - 2 * 3600, 150 * MB, 5, 0.0),     # 터미널에서 2시간, 거의 안 씀
        (11, 999, "python.exe", NOW - 3600, 40 * MB, 3, 0.0),      # 부모가 끝남
        (12, 2, "node.exe", NOW - 2 * 3600, 150 * MB, 600, 0.0),   # 평균 CPU가 높음
        (13, 2, "node.exe", NOW - 2 * 3600, 150 * MB, 5, 3.0),     # 지금 계산 중
        (14, 2, "python.exe", NOW - 2 * 3600, 50 * MB, 1, 0.0),    # 100MB 미만
        (15, 999, "python.exe", NOW - 600, 40 * MB, 0, 0.0),       # 시작한 지 10분
        (16, 1, "node.exe", NOW - 2 * 3600, 150 * MB, 1, 0.0),     # 다른 프로그램이 띄움
        (17, 4, "node.exe", NOW - 2 * 3600, 150 * MB, 1, 0.0),     # 앱이 cmd /c로 띄운 MCP 서버
    )
    assert kinds(procs) == {10: "runtime_idle", 11: "runtime_stray"}


def test_child_runtime_is_listed_once_with_its_parent():
    procs = make(
        (1, 0, "WindowsTerminal.exe", 0, 50 * MB, 1, 0),
        (2, 1, "pwsh.exe", 0, 50 * MB, 1, 0),
        (10, 2, "node.exe", NOW - 7200, 80 * MB, 2, 0.0),
        (11, 10, "cmd.exe", NOW - 7200, 5 * MB, 0, 0.0),
        (12, 11, "node.exe", NOW - 7200, 80 * MB, 2, 0.0),
    )
    assert kinds(procs) == {10: "runtime_idle"}


def test_excluded_jupyter_own_and_skipped():
    procs = make(
        (20, 999, "python.exe", NOW - 7200, 200 * MB, 1, 0.0, "python", "-m", "jupyter", "lab"),
        (21, 999, "pythonw.exe", NOW - 7200, 60 * MB, 1, 0.0, "C:\\RG\\venv\\pythonw.exe", "rg.py"),
        (22, 999, "node.exe", NOW - 7200, 60 * MB, 1, 0.0),
        (23, 22, "python.exe", NOW - 7200, 60 * MB, 1, 0.0),
        (24, 999, "python.exe", NOW - 7200, 60 * MB, None, 0.0),   # CPU를 알 수 없음
    )
    assert kinds(procs, skip={23}) == {}


def test_recent_activity_in_history_wins_over_lifetime_average():
    procs = make((1, 0, "Code.exe", 0, 1, 0, 0), (2, 1, "cmd.exe", 0, 1, 0, 0), (10, 2, "node.exe", NOW - 10 * 3600, 150 * MB, 100, 0.0))
    busy = lambda pid, started, since: [(NOW - 3590, 60.0)]  # 최근 1시간에 40초 사용
    quiet = lambda pid, started, since: [(NOW - 3590, 99.9)]
    assert kinds(procs, history=busy) == {}
    assert kinds(procs, history=quiet) == {10: "runtime_idle"}


def test_shell_without_a_terminal_is_not_a_user_terminal():
    procs = make(
        (2, 999, "cmd.exe", NOW - 7200, 5 * MB, 0, 0.0),           # 셸을 띄운 프로그램이 끝남
        (10, 2, "node.exe", NOW - 7200, 150 * MB, 1, 0.0),
    )
    assert kinds(procs) == {}


def test_wsl_terminals_and_reparented_processes():
    old = NOW - 7200
    ide = "/home/u/.vscode-server/bin/x/node"
    procs = make(
        (1, 0, "systemd", 0, MB, 1, 0),
        (2, 1, "Relay(3)", 0, MB, 0, 0, "/init"),
        (3, 2, "bash", 0, MB, 0, 0.0, "-bash"),                         # Windows Terminal에서 연 셸
        (10, 3, "node", old, 150 * MB, 1, 0.0),
        (11, 2, "python3", old, 40 * MB, 1, 0.0),                       # 부모가 끝나 Relay가 넘겨받음
        (12, 1, "uvicorn", old, 40 * MB, 1, 0.0, "/v/bin/python3", "/v/bin/uvicorn"),
        (20, 2, "node", old, 150 * MB, 1, 0.0, ide, "server-main.js"),  # VS Code 서버
        (21, 20, "node", old, 80 * MB, 1, 0.0, ide, "--type=ptyHost"),
        (22, 21, "bash", old, MB, 0, 0.0),
        (23, 22, "python3", old, 150 * MB, 1, 0.0),
        (24, 20, "node", old, 80 * MB, 1, 0.0, ide, "--type=extensionHost"),
        (25, 24, "python3", old, 150 * MB, 1, 0.0),                     # 확장이 띄움
        (30, 2, "bash", old, MB, 0, 0.0, "bash", "-lc", "x"),           # 앱이 wsl.exe로 띄움
        (31, 30, "node", old, 150 * MB, 1, 0.0),
    )
    assert kinds(procs) == {10: "runtime_idle", 11: "runtime_stray", 12: "runtime_stray", 23: "runtime_idle"}

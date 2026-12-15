"""SQLite 저장소. 세션 종료 훅이 빨리 끝나도록 표준 라이브러리만 쓴다."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

KEEP_DAYS = 7
MAX_BYTES = 50 * 1024**2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    claude_pid INTEGER NOT NULL,
    claude_started REAL NOT NULL,
    project TEXT,
    started_at REAL NOT NULL,
    ended_at REAL
);
CREATE TABLE IF NOT EXISTS processes (
    pid INTEGER NOT NULL,
    started REAL NOT NULL,
    name TEXT,
    claude_pid INTEGER NOT NULL,
    claude_started REAL NOT NULL,
    session_id TEXT NOT NULL,
    PRIMARY KEY (pid, started)
);
CREATE TABLE IF NOT EXISTS samples (
    at INTEGER NOT NULL,
    pid INTEGER NOT NULL,
    started REAL NOT NULL,
    private_bytes INTEGER,
    cpu_seconds REAL,
    gpu_bytes INTEGER
);
CREATE INDEX IF NOT EXISTS samples_pid ON samples (pid, started, at);
CREATE INDEX IF NOT EXISTS samples_at ON samples (at);
CREATE TABLE IF NOT EXISTS findings (
    pid INTEGER NOT NULL,
    started REAL NOT NULL,
    type TEXT NOT NULL,
    private_bytes INTEGER,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    PRIMARY KEY (pid, started, type)
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY,
    at REAL NOT NULL,
    pid INTEGER NOT NULL,
    started REAL NOT NULL,
    type TEXT NOT NULL,
    method TEXT,
    result TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    at REAL NOT NULL,
    pid INTEGER NOT NULL,
    started REAL NOT NULL,
    private_bytes INTEGER,
    verdict TEXT,
    UNIQUE (pid, started)
);
"""


class Store:
    def __init__(self, directory: Path | str, timeout: float = 5.0):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "resource-guard.db", timeout=timeout)
        self.db.execute("PRAGMA auto_vacuum = INCREMENTAL")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = NORMAL")
        self.db.executescript(_SCHEMA)

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def start_session(self, session_id: str, pid: int, started: float, project: str | None) -> None:
        # 재개나 압축 때 같은 세션이 다시 등록되므로 여러 번 불러도 결과가 같아야 한다.
        with self.db:
            self.db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, NULL) ON CONFLICT (session_id) DO UPDATE SET"
                " claude_pid = excluded.claude_pid, claude_started = excluded.claude_started,"
                " project = excluded.project, ended_at = NULL",
                (session_id, pid, started, project, time.time()),
            )

    def end_session(self, session_id: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE sessions SET ended_at = ? WHERE session_id = ? AND ended_at IS NULL",
                (time.time(), session_id),
            )

    def open_sessions(self) -> list[tuple[str, int, float]]:
        return self.db.execute(
            "SELECT session_id, claude_pid, claude_started FROM sessions WHERE ended_at IS NULL"
        ).fetchall()

    def all_sessions(self) -> list[tuple[str, int, float]]:
        """끝난 세션도 포함한다."""
        return self.db.execute("SELECT session_id, claude_pid, claude_started FROM sessions").fetchall()

    def add_processes(self, rows) -> None:
        """(pid, started, name, claude_pid, claude_started, session_id). 처음 기록을 유지한다."""
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO processes VALUES (?, ?, ?, ?, ?, ?)", rows)

    def ledger(self) -> list[tuple[int, float, int, float]]:
        """장부의 프로세스와 그것을 띄운 Claude Code 프로세스."""
        return self.db.execute("SELECT pid, started, claude_pid, claude_started FROM processes").fetchall()

    def forget_processes(self, keys) -> None:
        with self.db:
            self.db.executemany("DELETE FROM processes WHERE pid = ? AND started = ?", keys)

    def add_samples(self, rows) -> None:
        with self.db:
            self.db.executemany("INSERT INTO samples VALUES (?, ?, ?, ?, ?, ?)", rows)

    def history(self, pid: int, minutes: float) -> list[dict]:
        """현재 또는 가장 최근에 이 PID를 쓴 프로세스의 기록."""
        rows = self.db.execute(
            "SELECT at, private_bytes, cpu_seconds, gpu_bytes FROM samples WHERE pid = ? AND at >= ?"
            " AND started = (SELECT MAX(started) FROM samples WHERE pid = ?) ORDER BY at",
            (pid, time.time() - minutes * 60, pid),
        )
        names = ("at", "private_bytes", "cpu_seconds", "vram_bytes")
        return [dict(zip(names, row)) for row in rows]

    def sampled_processes(self, since: float) -> list[tuple[int, float]]:
        return self.db.execute("SELECT DISTINCT pid, started FROM samples WHERE at >= ?", (since,)).fetchall()

    def usage_points(self, pid: int, started: float, since: float) -> list[tuple]:
        """(시각, 메모리, VRAM)."""
        return self.db.execute(
            "SELECT at, private_bytes, gpu_bytes FROM samples"
            " WHERE pid = ? AND started = ? AND at >= ? ORDER BY at",
            (pid, started, since),
        ).fetchall()

    def cpu_points(self, pid: int, started: float, since: float) -> list[tuple]:
        """(시각, 누적 CPU 초)."""
        return self.db.execute(
            "SELECT at, cpu_seconds FROM samples WHERE pid = ? AND started = ? AND at >= ? ORDER BY at",
            (pid, started, since),
        ).fetchall()

    def samples_of(self, pid: int, since: float) -> list[dict]:
        rows = self.db.execute(
            "SELECT at, cpu_seconds FROM samples WHERE pid = ? AND at >= ?"
            " AND started = (SELECT MAX(started) FROM samples WHERE pid = ?) ORDER BY at",
            (pid, since, pid),
        )
        return [{"at": at, "cpu_seconds": cpu} for at, cpu in rows]

    def begin_action(self, pid: int, started: float, kind: str) -> int:
        """종료를 시도하기 전에 먼저 적어, 중간에 멈춰도 흔적이 남게 한다."""
        with self.db:
            return self.db.execute(
                "INSERT INTO actions (at, pid, started, type) VALUES (?, ?, ?, ?)",
                (time.time(), pid, started, kind),
            ).lastrowid

    def finish_action(self, action: int, method: str, result: str) -> None:
        with self.db:
            self.db.execute("UPDATE actions SET method = ?, result = ? WHERE id = ?", (method, result, action))

    def is_audited(self, pid: int, started: float) -> bool:
        row = self.db.execute("SELECT 1 FROM audit WHERE pid = ? AND started = ?", (pid, started))
        return row.fetchone() is not None

    def add_audit(self, pid: int, started: float, private: int, at: float) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO audit (at, pid, started, private_bytes) VALUES (?, ?, ?, ?)",
                (at, pid, started, private),
            )

    def mark_audit(self, audit_id: int, verdict: str) -> bool:
        with self.db:
            cur = self.db.execute("UPDATE audit SET verdict = ? WHERE id = ?", (verdict, audit_id))
        return cur.rowcount == 1

    def audits(self) -> list[tuple]:
        return self.db.execute(
            "SELECT id, at, pid, started, private_bytes, verdict FROM audit ORDER BY at"
        ).fetchall()

    def set_findings(self, rows, now: float) -> None:
        """(pid, started, type, private_bytes). 더는 해당하지 않는 항목은 지운다."""
        with self.db:
            self.db.executemany(
                "INSERT INTO findings VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (pid, started, type) DO UPDATE SET"
                " private_bytes = excluded.private_bytes, last_seen = excluded.last_seen",
                [(*row, now, now) for row in rows],
            )
            self.db.execute("DELETE FROM findings WHERE last_seen < ?", (now,))

    def findings(self) -> list[tuple[int, float, str, int | None]]:
        return self.db.execute("SELECT pid, started, type, private_bytes FROM findings").fetchall()

    def sample_stats(self) -> tuple[int, int | None]:
        return self.db.execute("SELECT COUNT(*), MAX(at) FROM samples").fetchone()

    def used_bytes(self) -> int:
        def pragma(name: str) -> int:
            return self.db.execute(f"PRAGMA {name}").fetchone()[0]

        return (pragma("page_count") - pragma("freelist_count")) * pragma("page_size")

    def prune(self, now: float | None = None, max_bytes: int = MAX_BYTES) -> None:
        """보관 기간과 용량을 넘은 기록을 오래된 것부터 지운다."""
        limit = (now or time.time()) - KEEP_DAYS * 86400
        with self.db:
            self.db.execute("DELETE FROM samples WHERE at < ?", (limit,))
            self.db.execute("DELETE FROM sessions WHERE ended_at < ?", (limit,))
        while self.used_bytes() > max_bytes:
            count = self.sample_stats()[0]
            if not count:
                break
            with self.db:
                self.db.execute(
                    "DELETE FROM samples WHERE rowid IN (SELECT rowid FROM samples ORDER BY at LIMIT ?)",
                    (max(1, count // 10),),
                )
        self.db.execute("PRAGMA incremental_vacuum").fetchall()

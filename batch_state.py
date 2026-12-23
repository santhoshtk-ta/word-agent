"""Local, persistent operational state for the batch driver: per-file attempt
history and batch/run summaries, stored in a SQLite file in this folder.

This is deliberately separate from Postgres `processing_status`:
  - Postgres `processing_status` is the BUSINESS source of truth ("is this file
    actually classified and committed?").
  - This SQLite file is the DRIVER's own operational memory ("how many times has
    this file been attempted, across every run, and what happened each time?").

Only the main batch_driver.py process ever writes here - worker processes only
return results, which the main process then persists - so there is a single
writer and no SQLite lock contention to manage.
"""

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "batch_state.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    output_folder TEXT NOT NULL,
    worker_count  INTEGER NOT NULL,
    status        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    run_id          INTEGER NOT NULL,
    batch_number    INTEGER NOT NULL,
    fetched_count   INTEGER NOT NULL,
    succeeded_count INTEGER NOT NULL DEFAULT 0,
    failed_count    INTEGER NOT NULL DEFAULT 0,
    started_at      TEXT NOT NULL,
    completed_at    TEXT,
    PRIMARY KEY (run_id, batch_number)
);

CREATE TABLE IF NOT EXISTS file_attempts (
    file_id      INTEGER NOT NULL,
    run_id       INTEGER NOT NULL,
    attempt_no   INTEGER NOT NULL,
    extension    TEXT NOT NULL,
    status       TEXT NOT NULL,
    error        TEXT,
    completed_at TEXT NOT NULL,
    PRIMARY KEY (file_id, attempt_no)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class BatchState:
    def __init__(self, path: Path = DB_PATH):
        self.connection = sqlite3.connect(path, isolation_level=None)
        self.connection.executescript(SCHEMA)

    def start_run(self, output_folder, worker_count: int) -> int:
        cursor = self.connection.execute(
            "INSERT INTO runs (started_at, output_folder, worker_count, status) VALUES (?, ?, ?, 'running')",
            (_now(), str(output_folder), worker_count),
        )
        return cursor.lastrowid

    def end_run(self, run_id: int, status: str) -> None:
        self.connection.execute(
            "UPDATE runs SET ended_at = ?, status = ? WHERE run_id = ?", (_now(), status, run_id),
        )

    def start_batch(self, run_id: int, batch_number: int, fetched_count: int) -> None:
        self.connection.execute(
            "INSERT INTO batches (run_id, batch_number, fetched_count, started_at) VALUES (?, ?, ?, ?)",
            (run_id, batch_number, fetched_count, _now()),
        )

    def finish_batch(self, run_id: int, batch_number: int, succeeded_count: int, failed_count: int) -> None:
        self.connection.execute(
            "UPDATE batches SET succeeded_count = ?, failed_count = ?, completed_at = ? "
            "WHERE run_id = ? AND batch_number = ?",
            (succeeded_count, failed_count, _now(), run_id, batch_number),
        )

    def attempt_count(self, file_id: int) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) FROM file_attempts WHERE file_id = ?", (file_id,),
        ).fetchone()
        return row[0]

    def record_attempt(self, file_id: int, run_id: int, extension: str, status: str, error: str | None) -> None:
        attempt_no = self.attempt_count(file_id) + 1
        self.connection.execute(
            "INSERT INTO file_attempts (file_id, run_id, attempt_no, extension, status, error, completed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (file_id, run_id, attempt_no, extension, status, error, _now()),
        )

    def close(self) -> None:
        self.connection.close()

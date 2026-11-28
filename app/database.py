"""SQLite 持久化：点稿、机台校准、排版任务。WAL 模式，线程安全封装。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_data_dir = os.environ.get("EMBOSS_DB_DIR")
if _data_dir:
    DB_PATH = Path(_data_dir) / "emboss.db"
else:
    DB_PATH = Path(__file__).resolve().parent.parent / "data" / "emboss.db"

_write_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_conn() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS manuscripts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                sheet_count INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS calibrations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                offsets_x TEXT NOT NULL,
                offsets_y TEXT NOT NULL,
                error_lo_x INTEGER NOT NULL,
                error_hi_x INTEGER NOT NULL,
                error_lo_y INTEGER NOT NULL,
                error_hi_y INTEGER NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                manuscript_id INTEGER NOT NULL REFERENCES manuscripts(id),
                calibration_id INTEGER NOT NULL REFERENCES calibrations(id),
                calibration_version INTEGER NOT NULL,
                min_distance INTEGER NOT NULL,
                compute_delay_ms INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,            -- queued/running/done/failed/stale
                attempts INTEGER NOT NULL DEFAULT 0,
                result_json TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
            """
        )


# ---------------- manuscripts ----------------

def insert_manuscript(name: str, width: int, height: int, payload: dict[str, Any]) -> int:
    with _write_lock, get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO manuscripts(name, width, height, sheet_count, payload_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (name, width, height, len(payload["sheets"]), json.dumps(payload), _now()),
        )
        return int(cur.lastrowid)


def get_manuscript(mid: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM manuscripts WHERE id=?", (mid,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["payload"] = json.loads(d.pop("payload_json"))
        return d


def list_manuscripts() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, name, width, height, sheet_count, created_at "
            "FROM manuscripts ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------- calibrations ----------------

def insert_calibration(data: dict[str, Any]) -> int:
    with _write_lock, get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO calibrations(name, offsets_x, offsets_y, error_lo_x, error_hi_x,"
            " error_lo_y, error_hi_y, version, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (
                data["name"],
                json.dumps(data["offsets_x"]),
                json.dumps(data["offsets_y"]),
                data["error_lo_x"],
                data["error_hi_x"],
                data["error_lo_y"],
                data["error_hi_y"],
                _now(),
                _now(),
            ),
        )
        return int(cur.lastrowid)


def _row_to_calibration(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["offsets_x"] = json.loads(d["offsets_x"])
    d["offsets_y"] = json.loads(d["offsets_y"])
    return d


def get_calibration(cid: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM calibrations WHERE id=?", (cid,)).fetchone()
        return _row_to_calibration(row) if row else None


def list_calibrations() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM calibrations ORDER BY id").fetchall()
        return [_row_to_calibration(r) for r in rows]


def update_calibration(cid: int, data: dict[str, Any]) -> bool:
    """整体替换校准内容并自增 version（乐观并发版本号）。"""
    with _write_lock, get_conn() as conn:
        cur = conn.execute(
            "UPDATE calibrations SET name=?, offsets_x=?, offsets_y=?,"
            " error_lo_x=?, error_hi_x=?, error_lo_y=?, error_hi_y=?,"
            " version=version+1, updated_at=? WHERE id=?",
            (
                data["name"],
                json.dumps(data["offsets_x"]),
                json.dumps(data["offsets_y"]),
                data["error_lo_x"],
                data["error_hi_x"],
                data["error_lo_y"],
                data["error_hi_y"],
                _now(),
                cid,
            ),
        )
        return cur.rowcount > 0


# ---------------- jobs ----------------

def insert_job(manuscript_id: int, calibration_id: int, calibration_version: int,
               min_distance: int, compute_delay_ms: int) -> int:
    with _write_lock, get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO jobs(manuscript_id, calibration_id, calibration_version,"
            " min_distance, compute_delay_ms, status, attempts, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 'queued', 0, ?, ?)",
            (manuscript_id, calibration_id, calibration_version, min_distance,
             compute_delay_ms, _now(), _now()),
        )
        return int(cur.lastrowid)


def get_job(jid: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["result"] = json.loads(d["result_json"]) if d["result_json"] else None
        d.pop("result_json", None)
        return d


def mark_job_running(jid: int) -> None:
    with _write_lock, get_conn() as conn:
        conn.execute(
            "UPDATE jobs SET status='running', attempts=attempts+1, updated_at=? WHERE id=?",
            (_now(), jid),
        )


def finish_job(jid: int, result: dict[str, Any]) -> None:
    with _write_lock, get_conn() as conn:
        conn.execute(
            "UPDATE jobs SET status='done', result_json=?, updated_at=? WHERE id=?",
            (json.dumps(result), _now(), jid),
        )


def fail_job(jid: int, error: str) -> None:
    with _write_lock, get_conn() as conn:
        conn.execute(
            "UPDATE jobs SET status='failed', error=?, updated_at=? WHERE id=?",
            (error, _now(), jid),
        )


def mark_job_stale(jid: int, current_version: int) -> None:
    with _write_lock, get_conn() as conn:
        conn.execute(
            "UPDATE jobs SET status='stale', error=?, updated_at=? WHERE id=?",
            (f"计算期间校准已变更为 version={current_version}，请用同点稿重新提交任务",
             _now(), jid),
        )


def rebase_job_calibration(jid: int, version: int) -> None:
    """把任务锁定的校准版本前移到最新版（用于按新版自动重算）。"""
    with _write_lock, get_conn() as conn:
        conn.execute(
            "UPDATE jobs SET calibration_version=?, updated_at=? WHERE id=?",
            (version, _now(), jid),
        )

"""SQLite 持久化：点稿、机台校准、排版任务。WAL 模式，线程安全封装。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_data_dir = os.environ.get("EMBOSS_DB_DIR")
if _data_dir:
    DB_PATH = Path(_data_dir) / "emboss.db"
else:
    DB_PATH = Path(__file__).resolve().parent.parent / "data" / "emboss.db"

# 进程内写串行化：配合 BEGIN IMMEDIATE，保证“先办成的操作为准”，
# 封箱与报废并发时只有一个事务能进入临界区，后到者看到的是最新状态。
_write_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_conn() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None：关闭驱动自动事务，事务边界由本模块显式控制
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def write_tx():
    """写事务：进程锁 + BEGIN IMMEDIATE 立即拿写锁，整段临界区原子提交。

    进入即获取写锁，其它写操作在锁外/ busy_timeout 上排队，因此冲突操作
    （封箱 vs 报废、并发领箱）严格按先进入临界区者的结果落库。
    """
    with _write_lock:
        conn = get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            # 回滚失败不应掩盖原始异常
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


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

            -- ============ 印后：印量登记 / 箱单 / 报废（区间块，不逐册建账）============
            CREATE TABLE IF NOT EXISTS print_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL REFERENCES jobs(id),
                quantity INTEGER NOT NULL,           -- 本次登记册数（单次 <= 10 万）
                book_lo INTEGER NOT NULL,            -- 连续册号闭区间
                book_hi INTEGER NOT NULL,
                sheet_lo INTEGER NOT NULL,           -- 对应纸张流水闭区间
                sheet_hi INTEGER NOT NULL,
                sheets_per_book INTEGER NOT NULL,    -- 沿用原任务的每册张数
                created_at TEXT NOT NULL
            );
            -- 报废“只查可能受影响的箱单/登记”：区间重叠走索引范围扫描
            CREATE INDEX IF NOT EXISTS idx_runs_sheet
                ON print_runs(sheet_lo, sheet_hi);
            CREATE INDEX IF NOT EXISTS idx_runs_book
                ON print_runs(book_lo, book_hi);

            CREATE TABLE IF NOT EXISTS box_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                box_size INTEGER NOT NULL,           -- 5 / 10 / 20
                book_lo INTEGER NOT NULL,            -- 领取的连续册号闭区间
                book_hi INTEGER NOT NULL,
                sheet_lo INTEGER NOT NULL,           -- 冗余：报废重叠检索用
                sheet_hi INTEGER NOT NULL,
                status TEXT NOT NULL,                -- open（已领未封）/sealed（已封）/void（作废）
                created_at TEXT NOT NULL,
                sealed_at TEXT,
                voided_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_orders_status ON box_orders(status);
            CREATE INDEX IF NOT EXISTS idx_orders_sheet
                ON box_orders(sheet_lo, sheet_hi);

            -- 报废纸张流水并集：每次报废合并为互不相交的区间块，逐块一行
            CREATE TABLE IF NOT EXISTS scrap_ranges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sheet_lo INTEGER NOT NULL,
                sheet_hi INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_scrap_sheet
                ON scrap_ranges(sheet_lo, sheet_hi);

            -- 报废与已封箱的碰撞留痕（封箱保留，须列出受影响箱号）
            CREATE TABLE IF NOT EXISTS scrap_impacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scrap_id INTEGER NOT NULL REFERENCES scrap_ranges(id),
                order_id INTEGER NOT NULL REFERENCES box_orders(id),
                affected_books INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_impacts_order ON scrap_impacts(order_id);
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


# ==================== 印后流程 DAL：印量登记 / 箱单 / 报废 ====================
# 约定：所有写函数在调用方的 write_tx 连接内执行，保证跨表改动原子。

# ---------------- 印量登记 ----------------

def max_book_serial(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(book_hi), 0) AS m FROM print_runs").fetchone()
    return int(row["m"])


def max_sheet_serial(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(sheet_hi), 0) AS m FROM print_runs").fetchone()
    return int(row["m"])


def insert_print_run(conn: sqlite3.Connection, job_id: int, quantity: int,
                     book_lo: int, book_hi: int,
                     sheet_lo: int, sheet_hi: int,
                     sheets_per_book: int) -> int:
    cur = conn.execute(
        "INSERT INTO print_runs(job_id, quantity, book_lo, book_hi, sheet_lo,"
        " sheet_hi, sheets_per_book, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (job_id, quantity, book_lo, book_hi, sheet_lo, sheet_hi,
         sheets_per_book, _now()),
    )
    return int(cur.lastrowid)


def all_print_runs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM print_runs ORDER BY book_lo"
    ).fetchall()
    return [dict(r) for r in rows]


def print_runs_touching_sheets(conn: sqlite3.Connection, lo: int, hi: int) -> list[dict[str, Any]]:
    """只取纸张区间与 [lo,hi] 相交的印量登记（索引范围扫描，非全表逐册）。"""
    rows = conn.execute(
        "SELECT * FROM print_runs WHERE sheet_lo <= ? AND sheet_hi >= ?"
        " ORDER BY book_lo",
        (hi, lo),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------- 报废区间 ----------------

def scrap_union(conn: sqlite3.Connection) -> list[tuple[int, int]]:
    rows = conn.execute(
        "SELECT sheet_lo, sheet_hi FROM scrap_ranges"
        " WHERE sheet_lo <= sheet_hi ORDER BY sheet_lo"
    ).fetchall()
    return [(int(r["sheet_lo"]), int(r["sheet_hi"])) for r in rows]


def insert_scrap_range(conn: sqlite3.Connection, lo: int, hi: int) -> int:
    cur = conn.execute(
        "INSERT INTO scrap_ranges(sheet_lo, sheet_hi, created_at) VALUES (?,?,?)",
        (lo, hi, _now()),
    )
    return int(cur.lastrowid)


def update_scrap_range(conn: sqlite3.Connection, row_id: int,
                       lo: int, hi: int) -> None:
    """合并后改写既有区间块（其碰撞留痕通过 order_id 仍可追溯）。"""
    conn.execute(
        "UPDATE scrap_ranges SET sheet_lo=?, sheet_hi=? WHERE id=?",
        (lo, hi, row_id),
    )


def merge_scrap_into_union(
    conn: sqlite3.Connection, new_lo: int, new_hi: int
) -> tuple[list[tuple[int, int]], dict[tuple[int, int], int]]:
    """把新区间并入报废并集，原地合并相交/相邻的旧块，不删行（保外键留痕）。

    返回 (合并后并集, 区间块 -> 行 id 映射)。被并入的旧行扩展为合并结果，
    多余旧行被“清空”为零宽占位（lo>hi），查询时过滤。
    """
    rows = conn.execute(
        "SELECT id, sheet_lo, sheet_hi FROM scrap_ranges WHERE sheet_lo <= sheet_hi"
        " ORDER BY sheet_lo"
    ).fetchall()
    existing = [(int(r["sheet_lo"]), int(r["sheet_hi"]), int(r["id"])) for r in rows]
    merged: list[list[int]] = []  # [lo, hi, anchor_id]
    for lo, hi, rid in existing + [(new_lo, new_hi, -1)]:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi, rid])

    # 给本次新产生、且未并入任何旧块的段分配真实行 id
    id_map: dict[tuple[int, int], int] = {}
    live_ids = {rid for _, _, rid in merged}
    for lo, hi, anchor in merged:
        if anchor == -1:
            anchor = insert_scrap_range(conn, lo, hi)
        id_map[(lo, hi)] = anchor
    # 把被并入的旧行更新为其所在合并块；多余旧行标记为占位
    anchor_to_span = {anchor: (lo, hi) for lo, hi, anchor in merged}
    for lo, hi, rid in existing:
        if rid in live_ids:
            span_lo, span_hi = anchor_to_span[rid]
            if (span_lo, span_hi) != (lo, hi):
                update_scrap_range(conn, rid, span_lo, span_hi)
        else:
            # 该旧块已并入别的锚块：置零宽占位，scrap_union 查询自动过滤
            conn.execute(
                "UPDATE scrap_ranges SET sheet_lo=1, sheet_hi=0 WHERE id=?", (rid,)
            )
    union = [(lo, hi) for lo, hi, _ in merged]
    return union, id_map


# ---------------- 箱单 ----------------

def insert_box_order(conn: sqlite3.Connection, box_size: int,
                     book_lo: int, book_hi: int,
                     sheet_lo: int, sheet_hi: int) -> int:
    cur = conn.execute(
        "INSERT INTO box_orders(box_size, book_lo, book_hi, sheet_lo, sheet_hi,"
        " status, created_at) VALUES (?,?,?,?,?, 'open', ?)",
        (box_size, book_lo, book_hi, sheet_lo, sheet_hi, _now()),
    )
    return int(cur.lastrowid)


def get_box_order(conn: sqlite3.Connection, order_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM box_orders WHERE id=?", (order_id,)).fetchone()
    return dict(row) if row else None


def list_box_orders(conn: sqlite3.Connection,
                    status: str | None = None) -> list[dict[str, Any]]:
    if status:
        rows = conn.execute(
            "SELECT * FROM box_orders WHERE status=? ORDER BY id", (status,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM box_orders ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def active_box_orders(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """已领未封 + 已封（占册）；作废单不占册。"""
    rows = conn.execute(
        "SELECT * FROM box_orders WHERE status IN ('open','sealed') ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def box_orders_touching_sheets(conn: sqlite3.Connection, lo: int, hi: int) -> list[dict[str, Any]]:
    """报废只查纸张区间可能相交的箱单（索引范围扫描）。"""
    rows = conn.execute(
        "SELECT * FROM box_orders WHERE sheet_lo <= ? AND sheet_hi >= ?"
        " AND status IN ('open','sealed') ORDER BY id",
        (hi, lo),
    ).fetchall()
    return [dict(r) for r in rows]


def occupy_intervals(conn: sqlite3.Connection) -> list[tuple[int, int]]:
    """有效箱单占用的册号区间（open/sealed），供领箱合并为不可用块。"""
    rows = conn.execute(
        "SELECT book_lo, book_hi FROM box_orders"
        " WHERE status IN ('open','sealed') ORDER BY book_lo"
    ).fetchall()
    return [(int(r["book_lo"]), int(r["book_hi"])) for r in rows]


def mark_order_sealed(conn: sqlite3.Connection, order_id: int) -> None:
    conn.execute(
        "UPDATE box_orders SET status='sealed', sealed_at=? WHERE id=?",
        (_now(), order_id),
    )


def mark_order_void(conn: sqlite3.Connection, order_id: int) -> None:
    conn.execute(
        "UPDATE box_orders SET status='void', voided_at=? WHERE id=?",
        (_now(), order_id),
    )


def insert_scrap_impact(conn: sqlite3.Connection, scrap_id: int, order_id: int,
                        affected_books: int) -> None:
    conn.execute(
        "INSERT INTO scrap_impacts(scrap_id, order_id, affected_books, created_at)"
        " VALUES (?,?,?,?)",
        (scrap_id, order_id, affected_books, _now()),
    )


def impacts_for_scrap(conn: sqlite3.Connection, scrap_ids: list[int]) -> list[dict[str, Any]]:
    if not scrap_ids:
        return []
    placeholders = ",".join("?" for _ in scrap_ids)
    rows = conn.execute(
        f"SELECT * FROM scrap_impacts WHERE scrap_id IN ({placeholders}) ORDER BY id",
        scrap_ids,
    ).fetchall()
    return [dict(r) for r in rows]

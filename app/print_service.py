"""印后流程业务服务：印量登记、领箱、报废、封箱。

设计约束（来自需求）
--------------------
1. **不逐册建账、不扫号**：册/纸只以区间块存在
   （``print_runs`` / ``box_orders`` / ``scrap_ranges``），
   一切数量计算都在 :mod:`app.ranges` 的区间运算里完成，与册数无关。
2. **报废只查可能受影响的箱单**：按纸张区间重叠做索引范围扫描
   （``box_orders_touching_sheets``），不翻无关箱单。
3. **领箱不逐段检查装不满的零散号段**：:func:`app.ranges.first_run`
   只在合并后不可用块的空档上按长度做算术判定，空档不足整箱即整体跳过。
4. **先办成的操作为准**：所有写流程走 :func:`database.write_tx`
   （进程锁 + ``BEGIN IMMEDIATE``），封箱与报废互斥串行，
   先提交者落库，后到者基于最新状态判定冲突。
"""
from __future__ import annotations

import json
from typing import Any

from . import database as db
from . import ranges

BOX_SIZES = (5, 10, 20)
MAX_PRINT_QUANTITY = 100_000


class PrintServiceError(ValueError):
    """业务前置条件不满足（对应 HTTP 422）。"""


class ConflictError(RuntimeError):
    """与已落库操作冲突（对应 HTTP 409）：封箱/领箱竞争失败等。"""


def _run_tuple(row: dict[str, Any]) -> ranges.PrintRunRow:
    return (row["book_lo"], row["book_hi"], row["sheet_lo"], row["sheet_hi"])


def _defective_intervals(conn, scraps: list[tuple[int, int]]) -> list[tuple[int, int]]:
    run_rows = db.all_print_runs(conn)
    return ranges.defective_book_intervals(
        [_run_tuple(r) for r in run_rows], scraps
    )


# ---------------- 印量登记 ----------------

def register_print_run(job_id: int, quantity: int) -> dict[str, Any]:
    """凭有可行排版结果的任务号登记印量（单次上限 10 万册）。

    整批纸张从 1 连续编号：册号、纸张号都沿历史登记尾号顺延，
    每册沿用原任务的张序（每册张数 = 任务点稿张数）。
    """
    if isinstance(quantity, bool) or not isinstance(quantity, int) \
            or not 1 <= quantity <= MAX_PRINT_QUANTITY:
        raise PrintServiceError(
            f"印量必须是 1..{MAX_PRINT_QUANTITY} 之间的整数"
        )
    with db.write_tx() as conn:
        job = _get_job_in_tx(conn, job_id)
        if job is None:
            raise PrintServiceError(f"排版任务 {job_id} 不存在")
        if job["status"] != "done" or not job.get("result"):
            raise PrintServiceError(f"任务 {job_id} 尚无可行排版结果，不能登记印量")
        result = job["result"]
        if not result.get("feasible"):
            raise PrintServiceError(f"任务 {job_id} 排版无解，不能登记印量")
        sheets_per_book = len(result["sheets"])
        if sheets_per_book <= 0:
            raise PrintServiceError("任务点稿张数非法，无法登记")

        book_lo = db.max_book_serial(conn) + 1
        book_hi = book_lo + quantity - 1
        sheet_lo = db.max_sheet_serial(conn) + 1
        sheet_hi = sheet_lo + quantity * sheets_per_book - 1

        run_id = db.insert_print_run(
            conn, job_id, quantity, book_lo, book_hi,
            sheet_lo, sheet_hi, sheets_per_book,
        )
        return {
            "print_run_id": run_id,
            "job_id": job_id,
            "quantity": quantity,
            "book_range": [book_lo, book_hi],
            "sheet_range": [sheet_lo, sheet_hi],
            "sheets_per_book": sheets_per_book,
        }


def _get_job_in_tx(conn, jid: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["result"] = json.loads(d["result_json"]) if d["result_json"] else None
    d.pop("result_json", None)
    return d


# ---------------- 领箱 ----------------

def claim_box(box_size: int) -> dict[str, Any]:
    """领取最早一段连续可用册的箱单；无合适号段抛 :class:`ConflictError`。"""
    if box_size not in BOX_SIZES:
        raise PrintServiceError(f"箱型只支持 {BOX_SIZES} 册")
    with db.write_tx() as conn:
        bound = db.max_book_serial(conn)
        if bound <= 0:
            raise ConflictError("尚未登记任何印量，无册可领")

        scraps = db.scrap_union(conn)
        run_rows = db.all_print_runs(conn)
        run_tuples = [_run_tuple(r) for r in run_rows]

        # 不可用 = 废册（由纸张报废区间换算）∪ 有效箱单已占册，全部区间块化
        defective = ranges.defective_book_intervals(run_tuples, scraps)
        occupied = db.occupy_intervals(conn)
        unavailable = ranges.merge(defective + occupied)

        picked = ranges.first_run(unavailable, box_size, bound)
        if picked is None:
            raise ConflictError(
                f"没有能连续装满 {box_size} 册的可用号段（零散空档均不足整箱）"
            )
        book_lo, book_hi = picked
        sheet_lo, sheet_hi = ranges.sheet_range_for_books(
            run_tuples, book_lo, book_hi
        )
        order_id = db.insert_box_order(
            conn, box_size, book_lo, book_hi, sheet_lo, sheet_hi
        )
        return {
            "order_id": order_id,
            "box_size": box_size,
            "status": "open",
            "book_range": [book_lo, book_hi],
            "sheet_range": [sheet_lo, sheet_hi],
        }


# ---------------- 报废 ----------------

def scrap_sheets(sheet_lo: int, sheet_hi: int) -> dict[str, Any]:
    """报废一段纸张流水号（含首尾），返回未封作废单与受影响已封箱号。"""
    ranges.normalize(sheet_lo, sheet_hi, name="纸张流水号")
    with db.write_tx() as conn:
        max_sheet = db.max_sheet_serial(conn)
        if max_sheet <= 0:
            raise PrintServiceError("尚未登记任何印量，无纸张可报废")
        if sheet_hi > max_sheet:
            raise PrintServiceError(
                f"报废上界 {sheet_hi} 超出已印纸张范围（当前最大流水号 {max_sheet}）"
            )

        # 增量并入报废并集（原地合并，不产生逐张行、不破坏外键留痕）
        new_union, id_by_interval = db.merge_scrap_into_union(
            conn, sheet_lo, sheet_hi
        )

        # 全量废册区间（基于报废并集），用于判定箱单内哪些册已废
        defective_all = _defective_intervals(conn, new_union)

        # 只查纸张区间可能受影响的有效箱单（索引范围扫描，不翻全表）
        candidates = db.box_orders_touching_sheets(conn, sheet_lo, sheet_hi)

        voided: list[dict[str, Any]] = []
        sealed_affected: list[dict[str, Any]] = []
        for order in candidates:
            book_span = (order["book_lo"], order["book_hi"])
            hit = ranges.overlap_any(book_span, defective_all)
            if hit is None:
                continue  # 纸张区间相邻但换算后未波及本单册号
            affected_books = hit[1] - hit[0] + 1

            if order["status"] == "open":
                # 未封箱：原单作废；完好册不做逐册处理，自动回到可领池
                db.mark_order_void(conn, order["id"])
                voided.append({
                    "order_id": order["id"],
                    "box_size": order["box_size"],
                    "book_range": [order["book_lo"], order["book_hi"]],
                    "defective_book_range": list(hit),
                    "affected_books": affected_books,
                })
            else:  # sealed：已封箱保留，登记碰撞并列出箱号
                # 定位与本单纸张范围相交的报废并集块，逐块留痕（按订单幂等去重）
                order_sheet_span = (order["sheet_lo"], order["sheet_hi"])
                linked_scrap_ids = [
                    sid for iv, sid in id_by_interval.items()
                    if ranges.overlap(iv, order_sheet_span) is not None
                ]
                prior = {
                    r["scrap_id"]
                    for r in conn.execute(
                        "SELECT scrap_id FROM scrap_impacts WHERE order_id=?",
                        (order["id"],),
                    ).fetchall()
                }
                for sid in linked_scrap_ids:
                    if sid not in prior:
                        db.insert_scrap_impact(conn, sid, order["id"], affected_books)
                sealed_affected.append({
                    "order_id": order["id"],
                    "box_size": order["box_size"],
                    "book_range": [order["book_lo"], order["book_hi"]],
                    "defective_book_range": list(hit),
                    "affected_books": affected_books,
                    "retained": True,
                })

        return {
            "scrap_range": [sheet_lo, sheet_hi],
            "scrap_union": [list(iv) for iv in new_union],
            "voided_orders": voided,
            "sealed_affected_orders": sealed_affected,
        }


# ---------------- 封箱 ----------------

def seal_box(order_id: int) -> dict[str, Any]:
    """凭箱单号封箱；与报废冲突且报废先办成时抛 :class:`ConflictError`。"""
    with db.write_tx() as conn:
        order = db.get_box_order(conn, order_id)
        if order is None:
            raise PrintServiceError(f"箱单 {order_id} 不存在")
        if order["status"] == "sealed":
            raise ConflictError(f"箱单 {order_id} 已封箱，不能重复封箱")
        if order["status"] == "void":
            raise ConflictError(f"箱单 {order_id} 已因报废作废，不能封箱")

        # 基于最新报废并集复检：若报废已先办成并波及本单，封箱失败
        scraps = db.scrap_union(conn)
        defective = _defective_intervals(conn, scraps)
        hit = ranges.overlap_any(
            (order["book_lo"], order["book_hi"]), defective
        )
        if hit is not None:
            raise ConflictError(
                f"箱单 {order_id} 的册 {hit[0]}-{hit[1]} 已在报废范围内，"
                "报废先办成，本单不能封箱"
            )

        db.mark_order_sealed(conn, order_id)
        fresh = db.get_box_order(conn, order_id)
        return _order_out(fresh)


# ---------------- 查询 ----------------

def list_print_runs() -> list[dict[str, Any]]:
    with db.get_conn() as conn:
        rows = db.all_print_runs(conn)
    return [{
        "print_run_id": r["id"],
        "job_id": r["job_id"],
        "quantity": r["quantity"],
        "book_range": [r["book_lo"], r["book_hi"]],
        "sheet_range": [r["sheet_lo"], r["sheet_hi"]],
        "sheets_per_book": r["sheets_per_book"],
        "created_at": r["created_at"],
    } for r in rows]


def list_box_orders(status: str | None = None) -> list[dict[str, Any]]:
    with db.get_conn() as conn:
        rows = db.list_box_orders(conn, status)
    return [_order_out(r) for r in rows]


def get_box_order(order_id: int) -> dict[str, Any] | None:
    with db.get_conn() as conn:
        row = db.get_box_order(conn, order_id)
    return _order_out(row) if row else None


def scrap_overview() -> dict[str, Any]:
    with db.get_conn() as conn:
        union = db.scrap_union(conn)
        live_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM scrap_ranges WHERE sheet_lo <= sheet_hi ORDER BY id"
        ).fetchall()]
        impacts = db.impacts_for_scrap(conn, live_ids)
    return {
        "scrap_union": [list(iv) for iv in union],
        "sealed_impacts": [{
            "scrap_id": i["scrap_id"],
            "order_id": i["order_id"],
            "affected_books": i["affected_books"],
        } for i in impacts],
    }


def _order_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "order_id": row["id"],
        "box_size": row["box_size"],
        "status": row["status"],
        "book_range": [row["book_lo"], row["book_hi"]],
        "sheet_range": [row["sheet_lo"], row["sheet_hi"]],
        "created_at": row["created_at"],
        "sealed_at": row["sealed_at"],
        "voided_at": row["voided_at"],
    }

"""FastAPI 入口：点稿/校准/排版任务 REST API，/docs 提供 Swagger 交互页。"""
from __future__ import annotations

import json
import threading
from typing import Any

from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse

from . import database as db
from .models import (
    BoxClaimCreate,
    CalibrationPayload,
    JobCreate,
    ManuscriptUpload,
    PrintRunCreate,
    ScrapCreate,
    SheetPayload,
)
from . import print_service as ps
from .service import run_job
from .solver import MAX_SHEETS, SolverError
from .ranges import RangeError


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="双面盲文压印排版 API",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "所有长度数值均为 **0.1 毫米整数单位**。上传 1~8 张同尺寸双面点稿，"
        "在给定机台校准（各轴 ≤41 个整数偏移 + 独立连续误差范围）下，"
        "求整批统一的整数平移，保证任意走纸误差下背面点均在纸张内（含边界）"
        "且与同张正面各点直线距离达到下限。"
    ),
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


# ---------------- 点稿 ----------------

@app.post("/manuscripts", status_code=201, tags=["manuscripts"])
def create_manuscript(payload: ManuscriptUpload) -> dict[str, Any]:
    """JSON 方式创建点稿批次（1~8 张同尺寸双面点稿）。"""
    try:
        _validate_manuscript_payload(payload)
    except SolverError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    mid = db.insert_manuscript(
        payload.name, payload.width, payload.height,
        payload.model_dump(),
    )
    return {"id": mid, "sheet_count": len(payload.sheets)}


@app.post("/manuscripts/upload", status_code=201, tags=["manuscripts"])
async def upload_manuscript(
    name: str = Form(..., description="批次名称"),
    width: int = Form(..., description="纸张宽（0.1mm 整数，全批同尺寸）"),
    height: int = Form(..., description="纸张高（0.1mm 整数，全批同尺寸）"),
    files: list[UploadFile] = File(..., description="1~8 个 JSON 文件，每个含 front/back 点列表"),
) -> dict[str, Any]:
    """在 /docs 直接上传：每文件一张双面点稿，格式 {"front": [[x,y]...], "back": [...]}。"""
    if not 1 <= len(files) <= MAX_SHEETS:
        raise HTTPException(status_code=422, detail=f"文件数必须在 1..{MAX_SHEETS} 之间")
    if width <= 0 or height <= 0:
        raise HTTPException(status_code=422, detail="纸张宽高必须为正整数")
    sheets: list[SheetPayload] = []
    for f in files:
        raw = await f.read()
        if len(raw) > 2_000_000:
            raise HTTPException(status_code=422, detail=f"文件 {f.filename} 超过 2MB 限制")
        try:
            data = json.loads(raw.decode("utf-8"))
            sheets.append(SheetPayload(**data))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(
                status_code=422, detail=f"文件 {f.filename} 不是合法 UTF-8 JSON: {exc}"
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=422, detail=f"文件 {f.filename} 结构错误: {exc}"
            ) from exc
    payload = ManuscriptUpload(name=name, width=width, height=height, sheets=sheets)
    try:
        _validate_manuscript_payload(payload)
    except SolverError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    mid = db.insert_manuscript(name, width, height, payload.model_dump())
    return {"id": mid, "sheet_count": len(sheets), "files": [f.filename for f in files]}


def _validate_manuscript_payload(payload: ManuscriptUpload) -> None:
    w, h = payload.width, payload.height
    for i, s in enumerate(payload.sheets):
        for label, pts in (("正面", s.front), ("背面", s.back)):
            for x, y in pts:
                if x > w or y > h:
                    raise SolverError(f"第 {i + 1} 张{label}点 ({x},{y}) 超出纸张 {w}×{h}")


@app.get("/manuscripts", tags=["manuscripts"])
def list_manuscripts() -> list[dict[str, Any]]:
    return db.list_manuscripts()


@app.get("/manuscripts/{mid}", tags=["manuscripts"])
def get_manuscript(mid: int) -> dict[str, Any]:
    m = db.get_manuscript(mid)
    if m is None:
        raise HTTPException(status_code=404, detail=f"点稿 {mid} 不存在")
    return m


# ---------------- 校准 ----------------

@app.post("/calibrations", status_code=201, tags=["calibrations"])
def create_calibration(payload: CalibrationPayload) -> dict[str, Any]:
    """新建机台校准。计算期间也可随时调用（SQLite WAL 支持并发读写）。"""
    try:
        payload.validate_ranges()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    cid = db.insert_calibration(payload.model_dump())
    return {"id": cid, "version": 1}


@app.get("/calibrations", tags=["calibrations"])
def list_calibrations() -> list[dict[str, Any]]:
    return db.list_calibrations()


@app.get("/calibrations/{cid}", tags=["calibrations"])
def get_calibration(cid: int) -> dict[str, Any]:
    c = db.get_calibration(cid)
    if c is None:
        raise HTTPException(status_code=404, detail=f"校准 {cid} 不存在")
    return c


@app.put("/calibrations/{cid}", tags=["calibrations"])
def replace_calibration(cid: int, payload: CalibrationPayload) -> dict[str, Any]:
    """整体更换校准内容并自增 version；进行中的任务发清单前会发现并按新版重算。"""
    try:
        payload.validate_ranges()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not db.update_calibration(cid, payload.model_dump()):
        raise HTTPException(status_code=404, detail=f"校准 {cid} 不存在")
    return db.get_calibration(cid)


# ---------------- 排版任务 ----------------

@app.post("/jobs", status_code=202, tags=["jobs"])
def create_job(payload: JobCreate) -> dict[str, Any]:
    manuscript = db.get_manuscript(payload.manuscript_id)
    if manuscript is None:
        raise HTTPException(status_code=404, detail=f"点稿 {payload.manuscript_id} 不存在")
    calibration = db.get_calibration(payload.calibration_id)
    if calibration is None:
        raise HTTPException(status_code=404, detail=f"校准 {payload.calibration_id} 不存在")
    jid = db.insert_job(
        payload.manuscript_id,
        payload.calibration_id,
        calibration["version"],
        payload.min_distance,
        payload.compute_delay_ms,
    )
    t = threading.Thread(target=run_job, args=(jid,), daemon=True)
    t.start()
    return {"job_id": jid, "status": "queued", "calibration_version": calibration["version"]}


@app.get("/jobs/{jid}", tags=["jobs"])
def get_job(jid: int) -> dict[str, Any]:
    job = db.get_job(jid)
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务 {jid} 不存在")
    return job


@app.post("/jobs/{jid}/rerun", status_code=202, tags=["jobs"])
def rerun_job(jid: int, calibration_id: int | None = None) -> dict[str, Any]:
    """复测：可更换校准；原点稿继续使用。"""
    old = db.get_job(jid)
    if old is None:
        raise HTTPException(status_code=404, detail=f"任务 {jid} 不存在")
    target_cal = calibration_id or old["calibration_id"]
    cal = db.get_calibration(target_cal)
    if cal is None:
        raise HTTPException(status_code=404, detail=f"校准 {target_cal} 不存在")
    new_id = db.insert_job(
        old["manuscript_id"], target_cal, cal["version"],
        old["min_distance"], old["compute_delay_ms"],
    )
    t = threading.Thread(target=run_job, args=(new_id,), daemon=True)
    t.start()
    return {"job_id": new_id, "status": "queued",
            "manuscript_id": old["manuscript_id"], "calibration_id": target_cal}


# ---------------- 印后：印量登记 / 领箱 / 报废 / 封箱 ----------------

@app.post("/print-runs", status_code=201, tags=["print-ops"])
def register_print_run(payload: PrintRunCreate) -> dict[str, Any]:
    """凭有可行排版结果的任务号登记印量（单次 ≤ 10 万册）。

    册号沿历史登记连续顺延；整批纸张从 1 连续编号，每册沿用原任务张序。
    """
    try:
        return ps.register_print_run(payload.job_id, payload.quantity)
    except ps.PrintServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/print-runs", tags=["print-ops"])
def list_print_runs() -> list[dict[str, Any]]:
    return ps.list_print_runs()


@app.post("/box-orders/claim", status_code=201, tags=["print-ops"])
def claim_box(payload: BoxClaimCreate) -> dict[str, Any]:
    """选 5/10/20 册，领取最早一段连续可用册的箱单；无合适号段返回 409。"""
    try:
        return ps.claim_box(payload.box_size)
    except ps.PrintServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ps.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/box-orders", tags=["print-ops"])
def list_box_orders(status: str | None = None) -> list[dict[str, Any]]:
    """查箱单（可按 open/sealed/void 过滤）。重启后仍可查询、封箱。"""
    if status is not None and status not in ("open", "sealed", "void"):
        raise HTTPException(
            status_code=422, detail="status 只支持 open/sealed/void"
        )
    return ps.list_box_orders(status)


@app.get("/box-orders/{order_id}", tags=["print-ops"])
def get_box_order(order_id: int) -> dict[str, Any]:
    order = ps.get_box_order(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"箱单 {order_id} 不存在")
    return order


@app.post("/box-orders/{order_id}/seal", tags=["print-ops"])
def seal_box(order_id: int) -> dict[str, Any]:
    """凭箱单号封箱；与先办成的报废冲突时返回 409。"""
    try:
        return ps.seal_box(order_id)
    except ps.PrintServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ps.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/scrap", status_code=201, tags=["print-ops"])
def scrap_sheets(payload: ScrapCreate) -> dict[str, Any]:
    """质检员报废一段纸张流水号（含首尾）。

    未封箱受波及单作废（完好册可再领）；已封箱保留并在结果中列出受影响箱号。
    """
    try:
        return ps.scrap_sheets(payload.sheet_lo, payload.sheet_hi)
    except (ps.PrintServiceError, RangeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/scrap", tags=["print-ops"])
def scrap_overview() -> dict[str, Any]:
    """报废并集与已封箱碰撞留痕（重启后可追溯）。"""
    return ps.scrap_overview()


@app.exception_handler(SolverError)
def _solver_error_handler(_request, exc: SolverError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})

"""排版任务执行服务：后台线程 + 校准版本复检（stale 重算/提示重试）。"""
from __future__ import annotations

import threading
import time

from . import database as db
from .solver import Calibration, Sheet, solve

MAX_ATTEMPTS = 3

_pool_sem = threading.Semaphore(2)  # 最多并行两个求解，其余排队


def _build_solver_inputs(manuscript: dict, calibration: dict):
    sheets = [
        Sheet(front=[tuple(p) for p in s["front"]], back=[tuple(p) for p in s["back"]])
        for s in manuscript["payload"]["sheets"]
    ]
    cal = Calibration(
        offsets_x=list(calibration["offsets_x"]),
        offsets_y=list(calibration["offsets_y"]),
        error_lo_x=calibration["error_lo_x"],
        error_hi_x=calibration["error_hi_x"],
        error_lo_y=calibration["error_lo_y"],
        error_hi_y=calibration["error_hi_y"],
    )
    return sheets, cal


def run_job(job_id: int) -> None:
    """后台执行入口。发清单前若发现校准已变，按新版重算，最多 3 轮。"""
    with _pool_sem:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            job = db.get_job(job_id)
            if job is None:
                return
            db.mark_job_running(job_id)

            manuscript = db.get_manuscript(job["manuscript_id"])
            calibration = db.get_calibration(job["calibration_id"])
            if manuscript is None or calibration is None:
                db.fail_job(job_id, "关联的点稿或校准已不存在")
                return

            # 测试用延时：制造“计算期间校准被更换”的窗口
            if job["compute_delay_ms"]:
                time.sleep(job["compute_delay_ms"] / 1000.0)

            # ---- 发清单（开始求解）前复检校准版本 ----
            fresh = db.get_calibration(job["calibration_id"])
            if fresh is None:
                db.fail_job(job_id, "校准已被删除")
                return
            if fresh["version"] != job["calibration_version"]:
                if attempt < MAX_ATTEMPTS:
                    # 按新版自动重算：更新任务锁定的版本号后进入下一轮
                    db.rebase_job_calibration(job_id, fresh["version"])
                    continue
                db.mark_job_stale(job_id, fresh["version"])
                return

            try:
                sheets, cal = _build_solver_inputs(manuscript, calibration)
                res = solve(
                    sheets=sheets,
                    cal=cal,
                    width=manuscript["width"],
                    height=manuscript["height"],
                    min_distance=job["min_distance"],
                )
            except Exception as exc:  # noqa: BLE001 - 求解失败需落库可见
                db.fail_job(job_id, f"求解异常: {exc}")
                return

            payload = {
                "feasible": res.feasible,
                "translation": [res.tx, res.ty] if res.feasible else None,
                "calibration_id": job["calibration_id"],
                "calibration_version": calibration["version"],
                "width": manuscript["width"],
                "height": manuscript["height"],
                "min_distance": job["min_distance"],
                "candidate_count": res.candidate_count,
                "inbound_candidate_count": res.inbound_candidate_count,
                "sheets": [
                    {
                        "sheet_index": i,
                        "front": res.front[i],
                        "back_flipped": res.back_flipped[i],
                        "back_nominal": res.back_nominal[i] if res.feasible else None,
                    }
                    for i in range(len(sheets))
                ],
                "reason": res.reason,
                "best_candidate": list(res.best_candidate) if res.best_candidate else None,
                "best_violation_count": res.best_violation_count,
                "sample_violations": [vars(v) for v in res.sample_violations],
            }

            # ---- 出结果前再复检一次，防止求解窗口内校准又被更换 ----
            final = db.get_calibration(job["calibration_id"])
            if final and final["version"] != calibration["version"]:
                if attempt < MAX_ATTEMPTS:
                    db.rebase_job_calibration(job_id, final["version"])
                    continue
                db.mark_job_stale(job_id, final["version"])
                return

            db.finish_job(job_id, payload)
            return

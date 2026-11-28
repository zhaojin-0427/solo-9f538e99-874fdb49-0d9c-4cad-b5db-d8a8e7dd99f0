#!/usr/bin/env python3
"""端到端演示（直接调用 app 层，不依赖 HTTP）：

场景 1：单张可印、整批无解
  - 第一张点稿在给定校准/点距下能排出可行平移；
  - 加入第二张（双面点过近）后，整批共用一个整数平移，无可行解，
    API 返回无解原因、最接近候选与违反点对明细。

场景 2：计算期间更换校准
  - 提交带 compute_delay_ms 的任务，计算窗口内 PUT 同一校准（version+1）；
  - worker 在发清单前复检版本，按新版自动重算，结果锁定新版本号。

运行：python -I scripts/demo.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("EMBOSS_DB_DIR", tempfile.mkdtemp(prefix="emboss-demo-"))

from app import database as db  # noqa: E402
from app.models import CalibrationPayload, ManuscriptUpload, SheetPayload  # noqa: E402
from app.service import run_job  # noqa: E402

db.init_db()


def make_manuscript(name: str, sheets: list[SheetPayload]) -> int:
    payload = ManuscriptUpload(name=name, width=200, height=200, sheets=sheets)
    return db.insert_manuscript(name, 200, 200, payload.model_dump())


def make_calibration(name: str, ox, oy, lx=0, hx=0, ly=0, hy=0) -> int:
    return db.insert_calibration(CalibrationPayload(
        name=name, offsets_x=ox, offsets_y=oy,
        error_lo_x=lx, error_hi_x=hx, error_lo_y=ly, error_hi_y=hy,
    ).model_dump())


def wait_job(jid: int):
    for _ in range(200):
        job = db.get_job(jid)
        if job["status"] in ("done", "failed", "stale"):
            return job
        time.sleep(0.05)
    raise RuntimeError("job timeout")


def main() -> None:
    print("=" * 64)
    print("场景 1：单张可印，整批无解")
    print("=" * 64)
    # 第一张：正面点偏左上，背面翻转后偏右下，天然分开
    s1 = SheetPayload(front=[[20, 20]], back=[[180, 180]])
    # 第二张：正反点翻转后几乎重合，大点距下无解
    s2 = SheetPayload(front=[[100, 100]], back=[[100, 101]])
    cid = make_calibration("标准机台", [-8, 0, 8], [-8, 0, 8], -1, 1, -1, 1)

    mid_single = make_manuscript("仅第一张", [s1])
    j1 = db.insert_job(mid_single, cid, 1, min_distance=30, compute_delay_ms=0)
    run_job(j1)
    r1 = wait_job(j1)
    print(f"[单张] status={r1['status']} feasible={r1['result']['feasible']} "
          f"平移={r1['result']['translation']}")

    mid_batch = make_manuscript("整批两张", [s1, s2])
    j2 = db.insert_job(mid_batch, cid, 1, min_distance=30, compute_delay_ms=0)
    run_job(j2)
    r2 = wait_job(j2)
    res2 = r2["result"]
    print(f"[整批] status={r2['status']} feasible={res2['feasible']}")
    print(f"       无解原因: {res2['reason']}")
    print(f"       最接近候选: {res2['best_candidate']} "
          f"违反点对数={res2['best_violation_count']}")
    print(f"       违反明细(前3): {res2['sample_violations'][:3]}")

    print()
    print("=" * 64)
    print("场景 2：计算期间更换校准 -> 自动按新版重算")
    print("=" * 64)
    cid2 = make_calibration("待更换机台", [0], [0])
    mid3 = make_manuscript("延时任务", [s1])
    j3 = db.insert_job(mid3, cid2, 1, min_distance=10, compute_delay_ms=800)
    import threading
    t = threading.Thread(target=run_job, args=(j3,))
    t.start()
    time.sleep(0.2)
    # 计算期间保存新校准（version 1 -> 2）
    db.update_calibration(cid2, CalibrationPayload(
        name="更换后机台", offsets_x=[-4, 0, 4], offsets_y=[-4, 0, 4],
        error_lo_x=0, error_hi_x=0, error_lo_y=0, error_hi_y=0,
    ).model_dump())
    t.join()
    r3 = wait_job(j3)
    print(f"[结果] status={r3['status']} attempts={r3['attempts']} "
          f"锁定校准版本={r3['calibration_version']}")
    print(f"       feasible={r3['result']['feasible']} "
          f"平移={r3['result']['translation']}")
    assert r3["status"] == "done" and r3["calibration_version"] == 2
    print("\n演示通过。")


if __name__ == "__main__":
    main()

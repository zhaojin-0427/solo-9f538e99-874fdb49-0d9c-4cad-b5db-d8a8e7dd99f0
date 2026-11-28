"""规模与“不逐册建账/不扫号”约束验证：十万册级数据下只产生区间块行。"""
from __future__ import annotations

import os
import tempfile
import time
import uuid

# 独立临时库，避免与其它测试模块共用 DB 路径造成数据污染
_tmp = os.path.join(tempfile.mkdtemp(prefix="print-scale-"), f"db-{uuid.uuid4().hex}")
os.makedirs(_tmp, exist_ok=True)
os.environ["EMBOSS_DB_DIR"] = _tmp

from fastapi.testclient import TestClient  # noqa: E402

from app import database as db  # noqa: E402
from app.main import app  # noqa: E402

db.DB_PATH = os.path.join(_tmp, "scale.db")
db.init_db()


def _make_feasible_job(client) -> int:
    mid = client.post("/manuscripts", json={
        "name": "规模批", "width": 200, "height": 200,
        "sheets": [{"front": [[20, 20]], "back": [[180, 180]]}],
    }).json()["id"]
    cid = client.post("/calibrations", json={
        "name": "c", "offsets_x": [-4, 0, 4], "offsets_y": [-4, 0, 4],
        "error_lo_x": -1, "error_hi_x": 1, "error_lo_y": -1, "error_hi_y": 1,
    }).json()["id"]
    jid = client.post("/jobs", json={
        "manuscript_id": mid, "calibration_id": cid, "min_distance": 10,
    }).json()["job_id"]
    for _ in range(200):
        job = client.get(f"/jobs/{jid}").json()
        if job["status"] in ("done", "failed", "stale"):
            assert job["status"] == "done" and job["result"]["feasible"]
            return jid
        time.sleep(0.05)
    raise AssertionError("job timeout")


def test_100k_books_keep_range_only_storage_and_fast_ops():
    # 全量 pytest 下其它模块会改写全局 db.DB_PATH，这里强制切回本测试专属库；
    # 并删除可能残留的库文件，保证从空库开始
    scale_db = os.path.join(_tmp, "scale.db")
    for suffix in ("", "-wal", "-shm"):
        p = scale_db + suffix
        if os.path.exists(p):
            os.remove(p)
    db.DB_PATH = scale_db
    db.init_db()
    with TestClient(app) as c:
        jid = _make_feasible_job(c)
        # 一次登记满 10 万册（每册 1 张 -> 纸张也是 10 万）
        t0 = time.perf_counter()
        reg = c.post("/print-runs",
                     json={"job_id": jid, "quantity": 100_000}).json()
        assert reg["book_range"] == [1, 100_000]
        assert reg["sheet_range"] == [1, 100_000]

        # 关键断言：不存在任何逐册/逐张台账，表里只有区间块
        with db.get_conn() as conn:
            n_runs = conn.execute("SELECT COUNT(*) c FROM print_runs").fetchone()["c"]
            n_orders = conn.execute("SELECT COUNT(*) c FROM box_orders").fetchone()["c"]
            n_scrap = conn.execute("SELECT COUNT(*) c FROM scrap_ranges").fetchone()["c"]
        assert n_runs == 1 and n_orders == 0 and n_scrap == 0

        # 领 20 册箱：应瞬时拿到 1..20，与十万册总量无关
        t1 = time.perf_counter()
        o1 = c.post("/box-orders/claim", json={"box_size": 20}).json()
        assert o1["book_range"] == [1, 20]
        claim_ms = (time.perf_counter() - t1) * 1000

        # 在中后部报废一张（纸 50000 -> 册 50000），不应逐张扫描
        t2 = time.perf_counter()
        sc = c.post("/scrap", json={"sheet_lo": 50_000, "sheet_hi": 50_000}).json()
        scrap_ms = (time.perf_counter() - t2) * 1000
        assert sc["scrap_union"] == [[50_000, 50_000]]

        # 再领 20 册：最早可用连续段是 21..40（不触碰报废点、不枚举 5 万册）
        o2 = c.post("/box-orders/claim", json={"box_size": 20}).json()
        assert o2["book_range"] == [21, 40]

        # 报废紧邻 50000 的张，验证并集合并仍是 1 个区间块
        c.post("/scrap", json={"sheet_lo": 50_001, "sheet_hi": 50_002})
        assert c.get("/scrap").json()["scrap_union"] == [[50_000, 50_002]]

        # 操作耗时与十万册规模解耦（宽松上界，避免 CI 抖动）
        assert claim_ms < 500, f"领箱耗时 {claim_ms:.1f}ms 疑似随册数膨胀"
        assert scrap_ms < 500, f"报废耗时 {scrap_ms:.1f}ms 疑似随册数膨胀"
        print(f"\n[规模] 登记={(time.perf_counter()-t0)*1000:.1f}ms "
              f"领箱={claim_ms:.1f}ms 报废={scrap_ms:.1f}ms")

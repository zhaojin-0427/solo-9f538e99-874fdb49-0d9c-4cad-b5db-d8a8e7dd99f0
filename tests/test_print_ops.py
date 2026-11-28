"""印后流程 API 端到端测试：登记/领箱/报废/封箱、冲突优先级、重启持久化。"""
from __future__ import annotations

import os
import tempfile
import threading
import time

import pytest

_tmp = tempfile.mkdtemp(prefix="print-test-")
os.environ["EMBOSS_DB_DIR"] = _tmp

from fastapi.testclient import TestClient  # noqa: E402

from app import database as db  # noqa: E402
from app.main import app  # noqa: E402

db.DB_PATH = os.path.join(_tmp, "test.db")
db.init_db()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _sheet(front, back):
    return {"front": front, "back": back}


@pytest.fixture(scope="module")
def feasible_job_id(client):
    """造一个可行排版任务并等待完成，返回 job_id。"""
    mid = client.post("/manuscripts", json={
        "name": "印后测试批", "width": 200, "height": 200,
        # 2 张双面点稿 -> 每册 2 张纸
        "sheets": [_sheet([[20, 20]], [[180, 180]]),
                   _sheet([[30, 30]], [[170, 170]])],
    }).json()["id"]
    cid = client.post("/calibrations", json={
        "name": "c", "offsets_x": [-4, 0, 4], "offsets_y": [-4, 0, 4],
        "error_lo_x": -1, "error_hi_x": 1, "error_lo_y": -1, "error_hi_y": 1,
    }).json()["id"]
    jid = client.post("/jobs", json={
        "manuscript_id": mid, "calibration_id": cid, "min_distance": 10,
    }).json()["job_id"]
    _wait_done(client, jid)
    return jid


@pytest.fixture(scope="module")
def infeasible_job_id(client):
    mid = client.post("/manuscripts", json={
        "name": "无解批", "width": 100, "height": 100,
        "sheets": [_sheet([[50, 50]], [[50, 51]])],
    }).json()["id"]
    cid = client.post("/calibrations", json={
        "name": "c0", "offsets_x": [0], "offsets_y": [0],
        "error_lo_x": 0, "error_hi_x": 0, "error_lo_y": 0, "error_hi_y": 0,
    }).json()["id"]
    jid = client.post("/jobs", json={
        "manuscript_id": mid, "calibration_id": cid, "min_distance": 20,
    }).json()["job_id"]
    _wait_done(client, jid)
    return jid


def _wait_done(client, jid, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/jobs/{jid}").json()
        if job["status"] in ("done", "failed", "stale"):
            return job
        time.sleep(0.05)
    raise AssertionError("任务超时未结束")


# ---------------- 印量登记 ----------------

def test_register_requires_feasible_job(client, infeasible_job_id):
    # 不存在的任务
    r = client.post("/print-runs", json={"job_id": 999999, "quantity": 10})
    assert r.status_code == 422
    # 无解任务不能登记
    r = client.post("/print-runs",
                    json={"job_id": infeasible_job_id, "quantity": 10})
    assert r.status_code == 422
    # 数量越界
    r = client.post("/print-runs",
                    json={"job_id": infeasible_job_id, "quantity": 100_001})
    assert r.status_code == 422


def test_register_print_run_serial_numbers(client, feasible_job_id):
    r = client.post("/print-runs",
                    json={"job_id": feasible_job_id, "quantity": 12})
    assert r.status_code == 201, r.text
    body = r.json()
    # 每册 2 张：册 1..12，纸 1..24
    assert body["book_range"] == [1, 12]
    assert body["sheet_range"] == [1, 24]
    assert body["sheets_per_book"] == 2

    # 第二次登记：册号、纸张号连续顺延
    r2 = client.post("/print-runs",
                     json={"job_id": feasible_job_id, "quantity": 8})
    assert r2.status_code == 201
    b2 = r2.json()
    assert b2["book_range"] == [13, 20]
    assert b2["sheet_range"] == [25, 40]


# ---------------- 领箱 ----------------

def test_claim_box_earliest_contiguous(client):
    # 首次领 5 册 -> 册 1..5
    r = client.post("/box-orders/claim", json={"box_size": 5})
    assert r.status_code == 201, r.text
    o1 = r.json()
    assert o1["book_range"] == [1, 5]
    assert o1["sheet_range"] == [1, 10]   # 每册2张
    assert o1["status"] == "open"

    # 再领 10 册 -> 紧接 6..15（已领未封也不能重复领）
    o2 = client.post("/box-orders/claim", json={"box_size": 10}).json()
    assert o2["book_range"] == [6, 15]

    # 非法箱型
    assert client.post("/box-orders/claim", json={"box_size": 7}).status_code == 422

    # 当前已占 1..15，剩余 16..20。领一个 5 册箱占 16..20
    o3 = client.post("/box-orders/claim", json={"box_size": 5}).json()
    assert o3["book_range"] == [16, 20]
    # 此时全部 20 册占满，再领应 409
    r = client.post("/box-orders/claim", json={"box_size": 5})
    assert r.status_code == 409

    # 报废纸张 7..8（属册4，在箱单 o1=1..5 内，未封）-> o1 作废
    sc = client.post("/scrap", json={"sheet_lo": 7, "sheet_hi": 8}).json()
    voided_ids = [v["order_id"] for v in sc["voided_orders"]]
    assert o1["order_id"] in voided_ids
    # o2(6..15)、o3(16..20) 仍在；o1 完好册 1..3、5 回池，废册4 不可领
    # 领 5 册：1..3 仅3册、5 单册均不足整箱，6..20 被占 -> 409（不凑零散段）
    r = client.post("/box-orders/claim", json={"box_size": 5})
    assert r.status_code == 409

    # 让 o2 也作废（报废纸 11..12 -> 册6），释放 6..15 中完好册 7..15
    client.post("/scrap", json={"sheet_lo": 11, "sheet_hi": 12})
    # 现在可用：1..3(3册)、5(1册)、7..15(9册)。最早够装5册的连续段是 7..11
    o4 = client.post("/box-orders/claim", json={"box_size": 5}).json()
    assert o4["book_range"] == [7, 11]
    # 不会返回包含废册 4 或 6 的号段
    assert 4 not in range(o4["book_range"][0], o4["book_range"][1] + 1)
    assert 6 not in range(o4["book_range"][0], o4["book_range"][1] + 1)


# ---------------- 封箱与报废的冲突优先级 ----------------

def test_seal_first_then_scrap_retains_box(client):
    # o3 = 册16..20 当前仍是 open。先封箱
    orders = {o["order_id"]: o for o in client.get("/box-orders").json()}
    o3 = next(o for o in orders.values() if o["book_range"] == [16, 20])
    assert o3["status"] == "open"
    r = client.post(f"/box-orders/{o3['order_id']}/seal")
    assert r.status_code == 200 and r.json()["status"] == "sealed"

    # 重复封箱 -> 409
    assert client.post(f"/box-orders/{o3['order_id']}/seal").status_code == 409

    # 再报废波及该已封箱（纸 31..32 -> 册16）
    sc = client.post("/scrap", json={"sheet_lo": 31, "sheet_hi": 32}).json()
    sealed = sc["sealed_affected_orders"]
    assert any(x["order_id"] == o3["order_id"] for x in sealed)
    hit = next(x for x in sealed if x["order_id"] == o3["order_id"])
    assert hit["retained"] is True and hit["affected_books"] == 1
    # 已封箱状态保留
    again = client.get(f"/box-orders/{o3['order_id']}").json()
    assert again["status"] == "sealed"


def test_scrap_first_then_seal_conflict(client):
    # 新登记一批，领箱后先报废再封箱：复用已有可行任务
    pr = client.get("/print-runs").json()[0]
    reg = client.post("/print-runs",
                      json={"job_id": pr["job_id"], "quantity": 10}).json()
    o = client.post("/box-orders/claim", json={"box_size": 5}).json()
    # 该箱是最早可用连续段；报废其首册对应的纸张
    first_book = o["book_range"][0]
    # 纸张号 = 登记 sheet_lo + (first_book - book_lo)*2
    base_lo = reg["sheet_range"][0]
    base_book = reg["book_range"][0]
    sheet = base_lo + (first_book - base_book) * 2
    sc = client.post("/scrap", json={"sheet_lo": sheet, "sheet_hi": sheet}).json()
    # 若该单未封，应被作废
    assert o["order_id"] in [v["order_id"] for v in sc["voided_orders"]]
    # 封箱已作废单 -> 409
    r = client.post(f"/box-orders/{o['order_id']}/seal")
    assert r.status_code == 409


def test_scrap_out_of_range_rejected(client):
    # 此刻已有印量登记，超出最大流水号应拒绝
    r = client.post("/scrap", json={"sheet_lo": 1, "sheet_hi": 999_999})
    assert r.status_code == 422
    # 区间倒置（normalize 先拦截，与是否有印量无关）
    r2 = client.post("/scrap", json={"sheet_lo": 10, "sheet_hi": 5})
    assert r2.status_code == 422
    # 非正流水号
    r3 = client.post("/scrap", json={"sheet_lo": 0, "sheet_hi": 5})
    assert r3.status_code == 422


def test_scrap_union_merged(client):
    ov = client.get("/scrap").json()
    # 并集应为互不相交升序区间
    union = [tuple(x) for x in ov["scrap_union"]]
    assert union == sorted(union)
    for (_, h1), (l2, _) in zip(union, union[1:]):
        assert l2 > h1 + 1


# ---------------- 并发：封箱 vs 报废 先办成者为准 ----------------

def test_concurrent_seal_vs_scrap_only_one_wins(client):
    pr = client.get("/print-runs").json()[0]
    reg = client.post("/print-runs",
                      json={"job_id": pr["job_id"], "quantity": 20}).json()
    o = client.post("/box-orders/claim", json={"box_size": 10}).json()
    base_lo = reg["sheet_range"][0]
    base_book = reg["book_range"][0]
    first_book = o["book_range"][0]
    sheet = base_lo + (first_book - base_book) * 2

    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def seal():
        barrier.wait()
        r = client.post(f"/box-orders/{o['order_id']}/seal")
        outcomes.append("seal-ok" if r.status_code == 200 else f"seal-{r.status_code}")

    def scrap():
        barrier.wait()
        r = client.post("/scrap", json={"sheet_lo": sheet, "sheet_hi": sheet})
        outcomes.append("scrap-ok" if r.status_code == 201 else f"scrap-{r.status_code}")

    t1 = threading.Thread(target=seal)
    t2 = threading.Thread(target=scrap)
    t1.start(); t2.start(); t1.join(); t2.join()

    final = client.get(f"/box-orders/{o['order_id']}").json()
    if final["status"] == "sealed":
        # 封箱先办成：箱保留，报废结果须把该箱列入受影响已封箱
        assert "seal-ok" in outcomes
        ov = client.get("/scrap").json()
        assert any(i["order_id"] == o["order_id"] for i in ov["sealed_impacts"])
    else:
        # 报废先办成：单作废，封箱被拒
        assert final["status"] == "void"
        assert any(x.startswith("seal-409") for x in outcomes)


# ---------------- 重启持久化 ----------------

def test_persistence_across_restart(client):
    before = client.get("/box-orders").json()
    scrap_before = client.get("/scrap").json()
    runs_before = client.get("/print-runs").json()
    assert before and runs_before

    # 模拟重启：丢弃连接、重新 init_db（同一 SQLite 文件）
    db.get_conn().close()
    db.init_db()
    with TestClient(app) as c2:
        after = c2.get("/box-orders").json()
        assert after == before
        assert c2.get("/scrap").json() == scrap_before
        assert c2.get("/print-runs").json() == runs_before
        # 重启后仍能封箱：找一个 open 单封掉
        open_order = next((o for o in after if o["status"] == "open"), None)
        if open_order:
            r = c2.post(f"/box-orders/{open_order['order_id']}/seal")
            assert r.status_code == 200

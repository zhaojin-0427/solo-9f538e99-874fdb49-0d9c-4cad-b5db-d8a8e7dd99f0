"""API 端到端测试：上传、求解、校准变更失效重算、复测换校准、无解诊断。"""
from __future__ import annotations

import json
import os
import tempfile
import time

import pytest

# 在导入 app 前把 DB 指到临时文件
_tmp = tempfile.mkdtemp(prefix="emboss-test-")
os.environ["EMBOSS_DB_DIR"] = _tmp

from fastapi.testclient import TestClient  # noqa: E402

from app import database as db  # noqa: E402
from app.main import app  # noqa: E402

# 让 database 模块使用临时目录
db.DB_PATH = os.path.join(_tmp, "test.db")
db.init_db()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _sheet(front, back):
    return {"front": front, "back": back}


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_manuscript_json_and_validation(client):
    payload = {
        "name": "批次A",
        "width": 100,
        "height": 100,
        "sheets": [_sheet([[10, 10]], [[90, 90]])],
    }
    r = client.post("/manuscripts", json=payload)
    assert r.status_code == 201, r.text
    mid = r.json()["id"]
    got = client.get(f"/manuscripts/{mid}").json()
    assert got["width"] == 100 and got["payload"]["sheets"][0]["back"] == [[90, 90]]

    # 张数超限
    bad = {**payload, "sheets": [_sheet([], []) for _ in range(9)]}
    assert client.post("/manuscripts", json=bad).status_code == 422
    # 点超出纸张
    bad2 = {"name": "x", "width": 50, "height": 50,
            "sheets": [_sheet([[60, 0]], [])]}
    assert client.post("/manuscripts", json=bad2).status_code == 422


def test_multipart_upload(client):
    files = [
        ("files", ("s1.json", json.dumps({"front": [[5, 5]], "back": [[95, 95]]}),
                   "application/json")),
        ("files", ("s2.json", json.dumps({"front": [[50, 50]], "back": [[50, 50]]}),
                   "application/json")),
    ]
    r = client.post(
        "/manuscripts/upload",
        data={"name": "上传批", "width": 100, "height": 100},
        files=files,
    )
    assert r.status_code == 201, r.text
    assert r.json()["sheet_count"] == 2


def test_calibration_crud_and_limits(client):
    cal = {
        "name": "cal1", "offsets_x": [-5, 0, 5], "offsets_y": [-5, 0, 5],
        "error_lo_x": -1, "error_hi_x": 1, "error_lo_y": -1, "error_hi_y": 1,
    }
    r = client.post("/calibrations", json=cal)
    assert r.status_code == 201 and r.json()["version"] == 1
    cid = r.json()["id"]
    # 超过 41 个偏移
    bad = {**cal, "offsets_x": list(range(42))}
    assert client.post("/calibrations", json=bad).status_code == 422
    # 误差范围倒置
    bad2 = {**cal, "error_lo_x": 5, "error_hi_x": -5}
    assert client.post("/calibrations", json=bad2).status_code == 422
    # 更新自增版本
    r2 = client.put(f"/calibrations/{cid}", json={**cal, "name": "cal1b"})
    assert r2.status_code == 200 and r2.json()["version"] == 2


def test_feasible_job_and_nominal_points(client):
    mid = client.post("/manuscripts", json={
        "name": "可印批", "width": 200, "height": 200,
        "sheets": [_sheet([[20, 20]], [[180, 180]])],
    }).json()["id"]
    cid = client.post("/calibrations", json={
        "name": "c", "offsets_x": [-4, 0, 4], "offsets_y": [-4, 0, 4],
        "error_lo_x": -1, "error_hi_x": 1, "error_lo_y": -1, "error_hi_y": 1,
    }).json()["id"]
    r = client.post("/jobs", json={
        "manuscript_id": mid, "calibration_id": cid, "min_distance": 10,
    })
    assert r.status_code == 202
    jid = r.json()["job_id"]
    job = _wait_done(client, jid)
    assert job["status"] == "done"
    res = job["result"]
    assert res["feasible"] is True
    assert len(res["translation"]) == 2
    # 名义点 = 翻转点 + 平移
    sh = res["sheets"][0]
    fx, fy = sh["back_flipped"][0]
    nx, ny = sh["back_nominal"][0]
    assert (nx, ny) == (fx + res["translation"][0], fy + res["translation"][1])
    # 翻转几何：back(180,180) W=200 -> (20,180)
    assert sh["back_flipped"][0] == [20, 180]


def test_infeasible_job_explains(client):
    # 正反点翻转后紧邻，任何平移都无法满足大点距
    mid = client.post("/manuscripts", json={
        "name": "无解批", "width": 100, "height": 100,
        "sheets": [_sheet([[50, 50]], [[50, 51]])],
    }).json()["id"]
    cid = client.post("/calibrations", json={
        "name": "c", "offsets_x": [0], "offsets_y": [0],
        "error_lo_x": 0, "error_hi_x": 0, "error_lo_y": 0, "error_hi_y": 0,
    }).json()["id"]
    jid = client.post("/jobs", json={
        "manuscript_id": mid, "calibration_id": cid, "min_distance": 20,
    }).json()["job_id"]
    job = _wait_done(client, jid)
    res = job["result"]
    assert job["status"] == "done" and res["feasible"] is False
    assert res["reason"] and res["best_candidate"] is not None
    assert res["sample_violations"], "无解时必须给出违反明细"


def test_calibration_change_during_computation_recomputes(client):
    # 用延时制造计算窗口，期间更换校准，worker 发清单前发现版本变化并按新版重算
    mid = client.post("/manuscripts", json={
        "name": "延时批", "width": 200, "height": 200,
        "sheets": [_sheet([[20, 20]], [[180, 180]])],
    }).json()["id"]
    cid = client.post("/calibrations", json={
        "name": "orig", "offsets_x": [0], "offsets_y": [0],
        "error_lo_x": 0, "error_hi_x": 0, "error_lo_y": 0, "error_hi_y": 0,
    }).json()["id"]
    jid = client.post("/jobs", json={
        "manuscript_id": mid, "calibration_id": cid,
        "min_distance": 5, "compute_delay_ms": 800,
    }).json()["job_id"]
    time.sleep(0.2)
    # 计算期间保存同一校准的新版本（自增 version）
    client.put(f"/calibrations/{cid}", json={
        "name": "changed", "offsets_x": [-2, 0, 2], "offsets_y": [-2, 0, 2],
        "error_lo_x": 0, "error_hi_x": 0, "error_lo_y": 0, "error_hi_y": 0,
    })
    job = _wait_done(client, jid, timeout=15)
    assert job["status"] == "done", job.get("error")
    # 结果锁定的必须是新版本号
    assert job["result"]["calibration_version"] == 2
    assert job["attempts"] >= 2, "应触发过至少一次按新版重算"


def test_rerun_with_different_calibration_reuses_manuscript(client):
    mid = client.post("/manuscripts", json={
        "name": "复测批", "width": 200, "height": 200,
        "sheets": [_sheet([[30, 30]], [[170, 170]])],
    }).json()["id"]
    c1 = client.post("/calibrations", json={
        "name": "a", "offsets_x": [0], "offsets_y": [0],
        "error_lo_x": 0, "error_hi_x": 0, "error_lo_y": 0, "error_hi_y": 0,
    }).json()["id"]
    c2 = client.post("/calibrations", json={
        "name": "b", "offsets_x": [-8, 0, 8], "offsets_y": [-8, 0, 8],
        "error_lo_x": -1, "error_hi_x": 1, "error_lo_y": -1, "error_hi_y": 1,
    }).json()["id"]
    j1 = client.post("/jobs", json={
        "manuscript_id": mid, "calibration_id": c1, "min_distance": 8,
    }).json()["job_id"]
    _wait_done(client, j1)
    r = client.post(f"/jobs/{j1}/rerun?calibration_id={c2}")
    assert r.status_code == 202
    j2 = r.json()["job_id"]
    job2 = _wait_done(client, j2)
    assert job2["manuscript_id"] == mid          # 原点稿继续用
    assert job2["calibration_id"] == c2          # 校准已更换


def _wait_done(client, jid, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/jobs/{jid}").json()
        if job["status"] in ("done", "failed", "stale"):
            return job
        time.sleep(0.05)
    raise AssertionError("任务超时未结束")

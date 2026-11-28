#!/usr/bin/env python3
"""印后流程真实 HTTP 实测：登记→领箱→报废/封箱两条冲突路径→重启持久化。

用法：python -I scripts/live_demo.py [base_url]
"""
from __future__ import annotations

import json
import sys
import urllib.request
import urllib.error

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8077"


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def line(title):
    print("\n" + "=" * 66)
    print(title)
    print("=" * 66)


def main() -> None:
    # 1) 准备可行排版任务
    line("1. 准备数据：点稿(2张/册) + 校准 + 可行任务")
    mid = call("POST", "/manuscripts", {
        "name": "实测批", "width": 200, "height": 200,
        "sheets": [{"front": [[20, 20]], "back": [[180, 180]]},
                   {"front": [[30, 30]], "back": [[170, 170]]}],
    })[1]["id"]
    cid = call("POST", "/calibrations", {
        "name": "机台A", "offsets_x": [-4, 0, 4], "offsets_y": [-4, 0, 4],
        "error_lo_x": -1, "error_hi_x": 1, "error_lo_y": -1, "error_hi_y": 1,
    })[1]["id"]
    jid = call("POST", "/jobs", {
        "manuscript_id": mid, "calibration_id": cid, "min_distance": 10,
    })[1]["job_id"]
    import time
    for _ in range(100):
        job = call("GET", f"/jobs/{jid}")[1]
        if job["status"] == "done":
            break
        time.sleep(0.1)
    print(f"任务 {jid} feasible={job['result']['feasible']}，每册 "
          f"{len(job['result']['sheets'])} 张")

    # 2) 登记印量 30 册
    line("2. 登记印量 30 册（上限10万；册号、纸张号连续）")
    st, reg = call("POST", "/print-runs", {"job_id": jid, "quantity": 30})
    print(st, reg)
    assert reg["book_range"] == [1, 30] and reg["sheet_range"] == [1, 60]

    # 3) 领两个箱：5 册(1..5) 与 10 册(6..15)
    line("3. 领箱：先 5 册 -> 1..5；再 10 册 -> 6..15")
    st, box_a = call("POST", "/box-orders/claim", {"box_size": 5})
    print("箱A", st, box_a)
    st, box_b = call("POST", "/box-orders/claim", {"box_size": 10})
    print("箱B", st, box_b)
    assert box_a["book_range"] == [1, 5]
    assert box_b["book_range"] == [6, 15]

    # 4) 路径一：先封箱 A，再报废波及它 -> 箱保留、列箱号
    line("4a. 【先封箱】封箱 A，再报废纸 3..4（册2，落在箱A）")
    st, sealed = call("POST", f"/box-orders/{box_a['order_id']}/seal")
    print("封箱A:", st, sealed["status"])
    st, scrap1 = call("POST", "/scrap", {"sheet_lo": 3, "sheet_hi": 4})
    print("报废:", st)
    print("  未封作废单:", [v["order_id"] for v in scrap1["voided_orders"]])
    print("  受影响已封箱:",
          [(x["order_id"], x["affected_books"], "保留" if x["retained"] else "")
           for x in scrap1["sealed_affected_orders"]])
    assert sealed["status"] == "sealed"
    assert any(x["order_id"] == box_a["order_id"]
               for x in scrap1["sealed_affected_orders"])
    assert call("GET", f"/box-orders/{box_a['order_id']}")[1]["status"] == "sealed"

    # 5) 路径二：先报废波及未封箱 B -> B 作废；再封箱 B 被拒
    line("4b. 【先报废】报废纸 11..12（册6，落在未封箱B=6..15），再封箱B")
    st, scrap2 = call("POST", "/scrap", {"sheet_lo": 11, "sheet_hi": 12})
    print("报废:", st, "作废单:",
          [v["order_id"] for v in scrap2["voided_orders"]])
    assert box_b["order_id"] in [v["order_id"] for v in scrap2["voided_orders"]]
    st, seal_b = call("POST", f"/box-orders/{box_b['order_id']}/seal")
    print("再封箱B ->", st, seal_b)
    assert st == 409

    # 6) 完好册回流：B 作废后册7..15完好，最早够装5册的连续段=7..11
    line("5. 作废箱的完好册可再领（废册4、6 被跳过，不凑零散段）")
    st, box_c = call("POST", "/box-orders/claim", {"box_size": 5})
    print("新领箱C:", st, box_c)
    assert box_c["book_range"] == [7, 11]

    # 7) 无合适号段告知
    line("6. 号段不足整箱时返回 409 告知")
    # 把剩余可用连续段切碎后尝试 20 册大箱
    st, err = call("POST", "/box-orders/claim", {"box_size": 20})
    print("领20册 ->", st, err["detail"])
    assert st == 409

    # 8) 报废并集与留痕查询
    line("7. 报废并集与已封箱碰撞留痕")
    ov = call("GET", "/scrap")[1]
    print(json.dumps(ov, ensure_ascii=False, indent=2))

    line("8. 当前全部箱单状态")
    for o in call("GET", "/box-orders")[1]:
        print(f"  单{o['order_id']}: {o['status']:6} "
              f"箱型{o['box_size']:2} 册{o['book_range']} 纸{o['sheet_range']}")

    print("\n全部实测断言通过。")


if __name__ == "__main__":
    main()

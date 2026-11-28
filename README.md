# 双面盲文压印排版 API

FastAPI + SQLite 实现的双面盲文压印整数排版服务。所有长度数值均为
**0.1 毫米整数单位**（例如 25 表示 2.5 mm），全程整数运算，无浮点误差。

## 1. 问题模型

### 1.1 坐标与翻转
- 正面坐标系原点在纸张左上角，x 向右、y 向下。
- 背面点稿按**左右翻转**映射到正面坐标：`(bx, by) -> (W - bx, by)`，W 为纸宽。
- 翻转后，对整批 1~8 张纸的所有背面点施加**同一个整数平移 (tx, ty)**。

### 1.2 机台校准
每条校准对 x / y 两轴分别给出：
- `offsets`：至多 **41 个整数偏移候选**（可选用的调整档）；
- `error_lo / error_hi`：围绕任意一档的**连续残差误差范围**（整数、闭区间），
  两轴残差相互独立。

平移从 `offsets_x × offsets_y`（至多 41×41 = 1681 个格点）中挑选。
**选定某档即锁定该档**，实际走纸残差为 `ex ∈ [error_lo_x, error_hi_x]`、
`ey ∈ [error_lo_y, error_hi_y]`，与候选值无关。

### 1.3 鲁棒约束（对任意残差都成立）
对每张纸的每个背面点，实际落点 = 名义点 + (tx, ty) + (ex, ey)：
1. **纸张范围（含边界）**：`0 ≤ x ≤ W`、`0 ≤ y ≤ H`；
2. **最小点距**：与同张正面每个点的直线距离（最坏残差下）不小于下限 `d`。

### 1.4 点距的精确鲁棒判据
固定候选与点对，相对偏差 (X, Y) 落在一个轴对齐**整数矩形**内。要求矩形内
每个点都满足 `X²+Y² ≥ d²`（等号允许）。原点到轴对齐矩形的最近距离平方为

```
near² = max(0, -X_hi, X_lo)² + max(0, -Y_hi, Y_lo)²
```

`near² < d²` 即该点对在该候选下被禁。纯整数、无浮点，且避免了
“两轴最坏值不在同一误差点取得”的常见错误。

## 2. 算法与“不为每个平移重扫点对”

一次性构建平移格点上的**禁用矩阵**（至多 1681 格）：

1. 正面点建**二维空间网格桶**（x、y 双轴剪枝），每个背面点只取邻近正面点；
2. 候选点对一次性向量化，算出它们各自会禁掉哪些 `(tx, ty)` 格点
   （用上面的矩形最近距离公式）；
3. 选解阶段只对 1681 个格点做布尔查找，**任何候选平移都不再重扫点对**。

无解时给出诊断：边界可行格点中违反点对数最少的候选、违反计数和前 10 条
（张号、背面点号、正面点号、最坏最小距离）明细。

满规模（8 张 × 每面 1200 点、41×41 候选）实测约 0.3 s（可行）/ 1 s（无解）。

## 3. 数据与并发
SQLite（WAL 模式）持久化三类数据：
- `manuscripts`：点稿批次（1~8 张同尺寸双面点稿，每面 ≤1200 点）；
- `calibrations`：机台校准，带乐观并发 `version`，每次 PUT 自增；
- `jobs`：异步排版任务及结果。

**计算期间可保存新校准**：任务在“发清单（开始求解）前”和“出结果前”
各复检一次校准版本，若发现已变更则按新版自动重算（最多 3 轮），
仍冲突则标记 `stale` 并提示用同点稿重新提交。复测可通过 rerun 更换校准，
原点稿继续使用。

## 4. 启动（Docker Compose）

```bash
docker compose up --build
# 打开交互文档
open http://localhost:8000/docs
```

SQLite 数据存于命名卷 `emboss-data`，容器重启不丢数据。

本地无 Docker 时：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

## 5. 在 /docs 的典型操作

1. `POST /manuscripts/upload`：multipart 上传 1~8 个 JSON 文件
   （每个 `{"front": [[x,y]...], "back": [[x,y]...]}`，同尺寸），
   同时填 `width / height`；或用 `POST /manuscripts` 直接提交 JSON。
2. `POST /calibrations`：建机台校准。
3. `POST /jobs`：提交 `manuscript_id / calibration_id / min_distance`
   （可选测试参数 `compute_delay_ms` 制造计算窗口）。
4. `GET /jobs/{id}` 轮询，结果含平移、校准号/版本、正面坐标下的双面名义点位；
   无解时 `feasible=false` 并带 `reason / best_candidate / sample_violations`。
5. `PUT /calibrations/{id}` 更换校准（version+1）；
   `POST /jobs/{id}/rerun?calibration_id=...` 复测换校准、复用原点稿。

示例点稿见 `scripts/sample_dots/`。

## 6. 测试与演示

```bash
pytest -q                      # 求解器几何 + 排版 API + 印后流程 + 十万册规模
python -I scripts/demo.py      # 两个指定排版场景的端到端演示
```

`tests/test_solver.py` 用独立暴力枚举（逐候选、逐残差点校验边界与点距）
与向量化求解器做随机交叉验证，默认 60 组（另有人工 300 组强化验证脚本）。
印后相关测试：`test_ranges.py`（区间算法）、`test_print_ops.py`
（登记/领箱/报废/封箱、冲突优先级、并发、重启持久化）、
`test_scale.py`（十万册仅区间块存储且耗时与册数无关）。

### 演示场景
- **场景 1：单张可印、整批无解**——第一张能排出可行平移；加入双面点过近的
  第二张后整批无共同平移，返回无解原因与违反明细。
- **场景 2：计算中换校准**——任务带 800ms 延时，窗口内 PUT 校准使
  version 1→2，worker 复检后按新版重算，结果锁定新版本（`attempts=2`）。

## 7. 目录结构

```
app/
  solver.py        # 整数求解器（矩形最近距离 + 二维网格桶 + 禁用矩阵）
  ranges.py        # 闭区间运算（合并/相减/空档定位/纸张↔册号换算），不扫号
  database.py      # SQLite/WAL 持久化、版本号、BEGIN IMMEDIATE 写事务
  models.py        # Pydantic 模型与输入校验
  service.py       # 排版异步任务、校准版本复检与重算
  print_service.py # 印后：印量登记/领箱/报废/封箱业务（区间块 + 串行事务）
  main.py          # FastAPI 路由（含 /docs multipart 上传）
tests/             # 暴力交叉验证 + 排版 API + 印后流程 + 规模验证
scripts/demo.py        # 两个排版场景演示
scripts/live_demo.py   # 印后全流程真实 HTTP 实测
scripts/sample_dots/   # 可在 /docs 上传的示例点稿
```

## 8. 印后流程：印量登记 / 领箱 / 报废 / 封箱

排版任务出可行结果后，进入印后管理。所有册号、纸张流水号都**只以区间块
存储，不逐册建账、不扫号**，运算量只与区间块数有关，与册数无关。

### 8.1 业务规则
- **印量登记** `POST /print-runs`：凭**有可行排版结果**的任务号登记，单次
  上限 10 万册。整批纸张从 1 连续编号，册号沿历史登记连续顺延，每册沿用
  原任务的张序（每册张数 = 任务点稿张数）。
- **领箱** `POST /box-orders/claim`：箱型仅 5 / 10 / 20 册，领取**最早一段
  连续可用册**；已领未封（open）与已封（sealed）的册不能重复领，废册不可领；
  没有能装满所选箱型的连续号段时返回 `409` 告知，**不逐段凑零散号段**。
- **报废** `POST /scrap`：质检员报废一段纸张流水号（含首尾）。
  - 波及**未封箱**：原单作废（void），单内完好册自动回到可领池，可再领；
  - 波及**已封箱**：箱单保留，结果 `sealed_affected_orders` 列出受影响箱号、
    废册区间与册数，并在 `scrap_impacts` 留痕。
- **封箱** `POST /box-orders/{id}/seal`：凭箱单号封箱。与报废冲突时
  **以先办成的操作为准**（写事务 `BEGIN IMMEDIATE` 串行化）：
  先封箱则箱保留、报废回报箱号；先报废则单作废、封箱返回 `409`。
- **重启可查可封**：全部落 SQLite（命名卷 `emboss-data`），重启后箱单、
  报废并集、碰撞留痕均可查询，open 单仍可封箱。

### 8.2 “不逐册建账/扫号”如何落地
- 表 `print_runs` / `box_orders` / `scrap_ranges` 各存区间端点，没有任何
  每册或每张的行；十万册登记后 `print_runs` 仍只有 1 行。
- 废册由纸张报废区间经区间端点换算（`app/ranges.py::defective_book_intervals`），
  领箱在“废册 ∪ 已占册”合并块的空档上用算术定位最早整箱
  （`first_run`），空档不足整箱整体跳过。
- 报废只对纸张区间**相交**的箱单做索引范围扫描
  （`box_orders_touching_sheets`），不翻无关箱单。

### 8.3 印后端点
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/print-runs` | 凭可行任务登记印量（≤10 万册） |
| GET | `/print-runs` | 印量登记列表 |
| POST | `/box-orders/claim` | 领 5/10/20 册箱单（无号段 409） |
| GET | `/box-orders` | 查箱单，可按 `status=open/sealed/void` 过滤 |
| GET | `/box-orders/{id}` | 查单个箱单 |
| POST | `/box-orders/{id}/seal` | 封箱（与先办成的报废冲突 409） |
| POST | `/scrap` | 报废纸张流水号闭区间 |
| GET | `/scrap` | 报废并集 + 已封箱碰撞留痕 |

```bash
python -I scripts/live_demo.py http://localhost:8000   # 印后全流程实测
```

## 9. 已知边界 / 缺项
- 任务在进程内线程池执行，未引入外部队列；多副本部署时任务不跨进程调度
  （单容器 Compose 部署满足需求）。
- 印后写操作靠单进程写锁 + SQLite `BEGIN IMMEDIATE` 串行化，定位为单容器
  内网服务；多副本水平扩展需换用带行锁/事务的集中式数据库。
- 未做用户认证/多租户，定位为机台内网服务。
- 点距为欧氏直线距离；若后续需要区分正反面不同点距或非矩形误差域，
  需扩展校准与判据模型。

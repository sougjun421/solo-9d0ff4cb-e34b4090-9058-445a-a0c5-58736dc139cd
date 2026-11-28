# 振动校准联邦结算服务

各厂站用本地振动读数训练校准模型，只回传**样本数**和**权重增量**；总站按样本数加权合并增量，发布新版本参数并开启下一轮。FastAPI + SQLite，Docker Compose 一键启动。

```
站点                          总站（本服务）                       SQLite
 │  POST /api/claim ─────────▶ 发放本轮轮号 + 基础权重          rounds / models
 │  POST /api/reports ───────▶ 只收第一份，返回回执             reports
 │                             （同站同轮重传返回原回执）
 │  POST /api/settle ────────▶ ≥2 站后按样本数加权合并          settlements
 │                             ├─ 计算中继续收件（写事务已提交）
 │                             └─ 发布模型 + 开启下一轮（同一事务）
```

## 参训名额（quota）：给久未参训的厂站留机会

默认情况下任意站点都可直接领权重、交回报。值班员还可以在**某一轮第一次领取权重或回报之前**，为该轮配置一次参训名额，把机会优先让给很久没计入已发布模型的厂站：

- `POST /api/rounds/{round_no}/quota`，请求体含 `slot_count`（名额数，**不得低于结算门槛** `CALIB_MIN_STATIONS`）、`cutoff_at`（带时区的 ISO-8601 优先截止时间，如 `2030-01-01T00:00:00Z`）与 `roster`（候选站点名单，不可重复）。
- **首批选择**：按各站最近一次计入已发布模型的轮号排序——从未计入的排最前（按站号排序），其余按轮号从早到晚、同轮按站号排序；前 `slot_count` 个站进入首批，其余进入候补。配置在同一写事务内落库，每轮最多配置一次。
- **截止前（priority 阶段）**：只有首批站能领权重；领取把名额从 `reserved` 置为 `held`，**领过权重的站才能首次回报**，回报受理后名额转为 `confirmed`。候补站领取得到 409 `quota_priority_phase`，名单外站点得到 403 `not_on_roster`。
- **截止后（waitlist 阶段，以总站受理时间判定）**：首批中没有已受理回报的名额（含从未领取的 `reserved` 与领了未交件的 `held`）统一作废为 `forfeited`，这些站不能再领、再报（403 `quota_cutoff_passed`）；候补站领取时按先到先得占空位（取最小空闲槽号），凭该名额回报；候补站重领沿用原名额，不新发。名额满员时领取得到 409 `no_quota_slot`。
- 全部名额状态变更都在 SQLite `BEGIN IMMEDIATE` 事务内完成，并发领取由数据库串行化，**并发争位、结算失败或进程重启都不会多发名额**；原样重传仍返回原回执。未配置名额的轮次行为与之前完全一致。
- `GET /api/rounds/{round_no}/quota` 查看名额计划与实时槽位（首批/候补、各站状态、`free_slots` 等）。

## 快速开始

```bash
docker compose up --build
```

- Swagger 交互文档：<http://localhost:8000/docs>（Swagger UI 资源随镜像打包，离线可用）
- 可视化演示页：<http://localhost:8000/demo>
- 健康检查：`curl localhost:8000/healthz`

端口可用 `CALIB_PORT=9000 docker compose up` 覆盖。数据保存在命名卷 `hub-data`。

### 在 /docs 演示“结算期间继续收件”

`/docs` 中三个接口都带好了示例值，按顺序执行即可：

1. `POST /api/claim`，body `{"station_id": "plant-a"}`，再执行一次把 `plant-a` 换成 `plant-b`。
2. `POST /api/reports`，示例体为 `{"station_id": "plant-a", "round_no": 1, "sample_count": 120, "delta": [0.2, -0.1, 0.05]}`；
   换成 `plant-b` 再发一次（`delta` 可改）。再重发一次完全相同的 `plant-a` 请求：返回 **200** 且回执与第一次逐字节相同，响应头 `Receipt-Replayed: true`。
3. `POST /api/settle`，示例体 `{"round_no": 1, "simulate_failure": false, "aggregation_delay_seconds": 8}`。
   **在请求还没返回的这 8 秒里**，回到 `POST /api/reports` 用 `plant-c` 提交第三份回报（201）。结算返回中 `included_stations` 为 3、`late_reports_included` 为 1 —— 聚合期间受理的回报全部计入本次发布。
4. 旧轮已关闭：再给轮 1 提交 `plant-d` 得到 **409 round_closed**；`plant-a` 的原样重传仍返回原回执（200）。
5. 失败路径：新开一轮收两份回报后，`POST /api/settle` 带 `"simulate_failure": true` 得到 500；`GET /api/state` 显示在用模型与当前轮完全没变，`GET /api/rounds/2/reports` 回报仍在；再正常调用一次即成功，`GET /api/rounds/2/settlements` 记录 `failed → succeeded`。

`/demo` 页面把上述流程做成了按钮（“结算中追加 3 站回报”会真的在合并进行时并发提交）。

> `simulate_failure` 与 `aggregation_delay_seconds` 是演示用开关，仅在 `CALIB_DEMO_CONTROLS=1`（默认）时生效；生产请设为 `0`。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/claim` | 领取当前（或指定）轮的基础权重；记录领取次数；名额轮同时占/沿用名额槽位 |
| POST | `/api/reports` | 回传 `round_no` / `sample_count` / `delta`；201 新收，200 原样重传 |
| POST | `/api/settle` | 申请结算；body 可省略，或含 `round_no`（缺省为当前轮）与演示开关 |
| POST | `/api/rounds/{round_no}/settle` | 对指定轮结算 |
| POST | `/api/rounds/{round_no}/quota` | 首轮活动前一次性配置参训名单、名额数与优先截止时间（409 重复/已活动，422 名额不足或截止时间非法） |
| GET | `/api/rounds/{round_no}/quota` | 查看名额计划、首批/候补名单与槽位实时状态 |
| GET | `/api/state` | 当前轮 + 在用模型 + 轮/模型历史 |
| GET | `/api/rounds`，`/api/rounds/{n}` | 轮次列表/详情（含已收回报数） |
| GET | `/api/rounds/{n}/reports[/{id}]` | 本轮已受理回报（按到达顺序） |
| GET | `/api/rounds/{n}/settlements` | 结算尝试，含失败原因 |
| GET | `/api/rounds/{n}/preview` | 不发布地试算加权结果 |
| GET | `/api/models` | 模型版本历史 |

错误统一为 `{"detail": {"code", "message", "context"}}`，状态码区分 404（未知轮/未配置名额）、409（轮已关闭/重复回报/回报不足/结算进行中/名额阶段冲突）、403（名单外或截止后名额作废）、422（校验或维度不匹配）、500（结算失败）。

## 语义细节

- **只有第一份**：`(station_id, round_no)` 唯一。完全相同的请求体重传 → 返回首次回执（`receipt_id` 由轮号+回报 id 确定性生成），即使在发布之后也一样，便于丢失响应的站点找回回执；内容不同则 409 `duplicate_report`。
- **结算门槛**：`CALIB_MIN_STATIONS`（默认 2）份回报才可结算。
- **加权合并**：`新权重 = 本轮基础权重 + Σ(增量ᵢ × 样本ᵢ) / Σ样本ᵢ`，逐分量计算，维度必须与基础向量一致。
- **计算期间继续收件**：结算先用一个短写事务取快照并登记尝试，随后**释放事务**做纯计算；发布时的写事务重新读取本轮全部回报，把期间新到的回报按加法并入（与全量重算等价），然后**同一事务**内写入新模型、把本轮置为 published、插入下一轮。因此：发布瞬间之前已受理的回报必在发布结果中；之后到达的回报一律 409。并发写由 SQLite `BEGIN IMMEDIATE` 串行化，无丢失窗口。
- **失败可重试**：失败只写在本条 settlement 记录上，模型与回报都不动；进程在计算中崩溃留下的 `running` 记录超过 `CALIB_STALE_SETTLEMENT_SECONDS`（默认 300s）后可被自动收尸并重试。
- **参训名额**：`quota_configs` 存每轮唯一的名额计划（名额数/截止时间），`quota_members` 存名单内每站的队列（首批/候补）与槽位状态机 `reserved → held → confirmed`（截止后未交件转为 `forfeited`，候补为 `waitlisted → held → confirmed`）。截止判定一律取写事务内的总站时钟 `time.time()`；槽位分配与回报受理在同一 `BEGIN IMMEDIATE` 事务里完成，候补并发争位只会有一个站拿到空槽。读路径（`GET .../quota`）也会先把已过截止的未交件首批名额收掉再渲染，视图不会呈现过期状态。
- **持久化**：WAL 模式，重启后轮次、回报、模型历史、名额计划/槽位状态与回执重放能力均保留。

## 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CALIB_DB_PATH` | `/data/calibration.db`（镜像内） | SQLite 文件 |
| `CALIB_INITIAL_WEIGHTS` | `0.5,0.0,0.0` | 初始参数向量，维度即回报维度 |
| `CALIB_MIN_STATIONS` | `2` | 结算所需最少站点数 |
| `CALIB_DEMO_CONTROLS` | `1` | 是否允许失败注入/聚合放慢 |
| `CALIB_STALE_SETTLEMENT_SECONDS` | `300` | 卡住结算的收尸阈值 |

## 目录

```
app/            FastAPI 应用（main 工厂 / api 路由 / service 编排 / db 持久化 / schemas）
app/static/     离线 Swagger UI 资源与 /demo 演示页
tests/          pytest 单元与并发集成测试
tools/          smoke_test.py：对真实 HTTP 进程的端到端检查（Compose 启动后可直接跑）
Dockerfile, docker-compose.yml
```

## 开发与验证

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest -q                       # 44 项单元/集成测试（含 16 项名额轮测试）
uvicorn app.main:app --reload   # 本地起服务
python tools/smoke_test.py http://127.0.0.1:8000   # 对真实 HTTP 进程的 36 项冒烟检查（含跨截止回报与候补争最后一席）
```

## 已知限制 / 未完成

- **单实例**：SQLite + 单进程。多副本部署需换成 Postgres 或用外部锁；当前语义（写事务串行化）依赖单库。
- **无鉴权/租户隔离**：站点身份（`station_id`）由调用方自报，没有签名、证书或 token；生产需接入 mTLS 或站点凭证，否则可冒名提交。
- **无 TLS**，请在反向代理后暴露。
- **合并是简单样本加权平均**，未做异常值剔除、差分隐私、加密聚合或按站点信誉加权。
- **维度上限**为 64（`app/config.py` 中的 `MAX_DIMENSION`），面向演示用小向量；真实参数规模需要改为分片或二进制上传。
- **没有后台任务队列**：结算在请求内同步完成（演示用的放慢是显式 sleep）；真实大规模聚合应改为异步任务 + 轮询状态。
- **故障注入开关**默认打开以便演示，部署前务必设置 `CALIB_DEMO_CONTROLS=0`。

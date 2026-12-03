> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 城市绿废枝条收运召回

园林收运调度员提交修枝废料上门收运预约，服务返回符合装车规则的绿废清运车次。每条建议带有效版本、检索来源和观测状态。枝条直径、夹杂树根和装斗方式导向不同车次。

## 本地运行

```sh
export PYTHONPATH=src
python3 -m branchhaul demo
python3 -m branchhaul demo --dirty
python3 -m unittest
pytest -q
```

`demo --dirty` 使用独立的临时库，先查询登记册，再签发含错误行的增量、变更限制与观测值，最后展示变化前后的结果与拒绝原因。

## 名册试跑与签发裁定

签发绿废名册前，可用同一批待收运预约同时试跑**线上名册**与**待签草稿**两个目录版本的车次召回。试跑按 `trial_id` 幂等持久化：同一场试跑的并发重试只回读首次判定，`roster_trial_verdicts` 中每个预约只有一条判定。试跑锚定当时的目录世代；名册回滚、恢复或任何换版都会使旧试跑失效，`issue` 引用旧 `trial_id` 一律返回 `409 trial_stale`，必须用新游标重跑。

```sh
# 1) 内置「夜班新车接替旧车 + 别处撤回漏车」完整故事（临时库，含并发/回滚/裁定/回读）
python3 -m branchhaul trial-demo

# 2) 文件驱动：trial 文档含 trial_id、appointments（与 /api/haul 查询同形）、
#    draft 或内联 catalog/changes；返回线上/草稿逐预约判定与变更裁定
python3 -m branchhaul trial trial.json
python3 -m branchhaul adjudicate trial.json
python3 -m branchhaul trial-report night-relief-01
# 3) 签发：mode=adjudicated 只发布系统裁定可一起生效的相容子集；
#    mode=full 仅当所有线上可派预约换版后仍有车时才允许
python3 -m branchhaul issue issue.json
python3 -m branchhaul trial-readback readback.json
# 同样的操作也走通用管理入口：python3 -m branchhaul load trial trial.json
```

`adjudication` 把变更分成单元：显式 `replaces` 或同片区/同类别/同服务标签的「退班旧车 + 接替新车」合并为 `replacement_pair`，判 `accept_together`；对每个单元做反事实试跑，凡会让线上原本有车的预约变得无车可派的撤回/改线判 `hold`（附 `lost_when_alone` 与 `restores_when_removed`）；结构坏行沿用增量隔离判 `reject_invalid`。`issuable_changes` 即安全子集，`issue` 暂存为 `<trial_id>-safe` 草稿并签发。签发后 `trial-readback`（及 `POST /api/admin/trials/<id>/readback`）用原预约重走正式查询与回执回读，逐单核对实际 `haul_slots` 的标识与数量是否与签发快照的预期一致。

HTTP 管理面（需 `SEARCH_OPERATOR_KEY`）在既有 `/api/admin/{stage,publish,restore,...}` 之外新增 `POST /api/admin/trial`、`POST /api/admin/adjudicate`、`POST /api/admin/issue`、`POST /api/admin/trial_read`、`POST /api/admin/trial_readback`，以及 `GET /api/admin/trials/<trial_id>` 与 `POST /api/admin/trials/<trial_id>/readback`。场景样例见 `sample_data/night_shift_trial.json`。

## 查询与发布

```sh
python3 -m branchhaul seed
python3 -m branchhaul haul '树枝上门' --request-id local-example
python3 -m branchhaul versions
python3 -m branchhaul serve --seed
```

`--input` 可以读取由 `working_register.json` 的 `query` 对象另存的请求。`load` 接收登记、签发、恢复、词典、限制和观测 JSON。

## Compose

```sh
docker compose up --build -d
curl -fsS http://127.0.0.1:18204/healthz
curl -fsS http://127.0.0.1:18204/routes
docker compose exec app python3 -m branchhaul demo --dirty
docker compose exec app python3 -m unittest
docker compose down
```

使用 `POST /api/haul` 提交查询，`GET /api/haul/receipt?request_id=…` 回读判断，`POST /api/haul/feedback` 记反馈。变更接口需要 `SEARCH_OPERATOR_KEY`。通过 `SEARCH_READER_KEYS` 配置可读取授权条目的身份。两项均由环境注入。查询与管理的字段字典见 [接口与运行数据](docs/SPEC.md)。

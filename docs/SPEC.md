# 城市绿废枝条收运召回接口约定

## 查询

请求使用 JSON 对象。`request_id` 在同一读者下唯一，完全相同的重试读取已签发回执。`subject` 关联同一次业务，`text` 是原始查询。`district`、`category` 可限制地区与枝条类别，`branch_cm` 描述请求规格。`amount` 与 `limit` 为正整数。`from_request` 关联本读者同一业务的前序回执。

`at` 是 UTC Unix 秒，可省略。目录、词典和观测取当时版本。历史请求仍需通过现在的授权和禁令。目录条目、关闭令和有效期均使用 `[opens, closes)`。

## 目录与限制

一个目录条目由 `identifier`、`title`、`detail`、`source`、`district`、`category`、`tags`、`audience`、`opens`、`closes`、`capacity`、`branch_cm`、`quality`、`fallback`、`flags` 和 `partner` 给出。`sequence` 为来源端单调游标，`upsert` 替换条目，`withdraw` 保留游标并移出当前目录。`fallback` 的单位为 kg，在没有可用观测时使用。枝条直径、夹杂树根和装斗方式导向不同车次。

`POST /api/admin/stage` 使用 `draft, expected_generation, changes` 准备增量，`publish` 使用 `draft, effective_at` 签发，`restore` 使用 `target_generation, expected_generation, effective_at` 恢复旧内容并保留当前游标。相同编号和版本的相同操作可重试，提交到旧世代会得到 409。`restrictions` 用 `rules` 全量替换现行限制，包含 `kind, selector, subject, opens, closes, reason`。授权的 `subject` 为 `principal:role`，角色须出现在条目 `audience`。

## 检索与在线特征

主通道采用超额词频相对背景，只统计可见且通过准入的目录。第二候选来源为 `ordered_titles`。系统以 `weight / (rrf_floor + rank)` 合并两个通道，原始分数不跨通道直接比较。名次和平分按标识稳定打破。

`observations` 用 `rows` 追加 `spare_kg`，包含 `identifier, field, sampled, received, schema, unit, value, origin`。`lexicon` 用 `entries` 提交 `source, target, priority, scope`。两者均带 `expected_generation` 与 `effective_at`。第 2 版使用 kg，第 1 版的 t 按 `legacy_factor` 转换。采样与交付两时刻都不晚于查询时才可用，并受 `feature_ttl` 约束。选择最近截面中的保守分位点，不将单个延迟事件重复计入。

## 签发与反馈

`haul_slots` 是最终列表，`selection` 是给园林收运调度员的业务摘要。`rejected` 给出过滤原因汇总，未授权条目不参与候选统计。`binding` 记录目录、词典、限制和观测版本。上游换版后旧回执返回 `edition_changed`，客户端以新请求编号重新查询。反馈字段为 `request_id, action_id, kind, item_id, note`，同一 `action_id` 可安全重试。

## 名册试跑与签发裁定

试跑是签发前的只读比对编排，入口为 `POST /api/admin/trial`（CLI：`python3 -m branchhaul trial <file>` 或 `load trial`），文档字段：

- `trial_id`：同一场试跑的幂等键；省略时由文档指纹派生。相同 `trial_id` 与相同文档的并发/重复调用返回同一份持久化报告，判定表 `roster_trial_verdicts` 按 `(trial_id, appointment_id)` 只存一条；同 `trial_id` 不同文档返回 `409 trial_conflict`。
- `appointments`：待收运预约数组，每项与 `/api/haul` 请求同形（`request_id` 即预约编号，另接受 `appointment_id`/`id` 别名），可带 `text, subject, at, amount, limit, district, category, branch_cm, actor`。
- 目标草稿三选一：内联 `changes`（可带 `draft, expected_generation`，服务先执行与 `stage` 相同的隔离/合并）、嵌套 `catalog` 文档、或只给已暂存的 `draft` 编号。
- `at`/`actor` 为批次默认时刻与读者，单项可覆盖。

报告逐预约给出 `online`（线上名册在该预约时刻的召回裁决）与 `draft`（待签草稿快照）两侧的 `servable/outcome/slot_ids/quantities/slots/rejected/recall_fallback`，以及 `classification`（`unchanged/quantity_adjusted/rerouted/new_coverage/regression_lost`）与 `regression`。报告的 `anchor` 是试跑开始时的目录头世代，`draft.base_generation` 是草稿基线。

`POST /api/admin/adjudicate` 返回同一报告中的 `adjudication`：`units`（每个变更单元的 `decision`、`paired`、`coupling`、`refs`、`lines`、反事实丢车预约）、`invalid_rows`、`excluded`、`issuable_changes`（可一起生效的原始变更行）、`decision`（`ready/partial_issue/blocked`）与 `coverage`。互补的退班/接替变更通过显式 `replaces/replaced_by` 或同片区同类别同服务标签配对为 `replacement_pair`，按整体反事实判 `accept_together`；单独应用会丢车的单元判 `hold`。

`POST /api/admin/issue`（CLI `issue`/`load issue`）文档为 `{trial_id, mode, effective_at, safe_draft?, issuance_id?}`：

- 签发前校验试跑锚定世代等于当前目录头；名册回滚、恢复或任何换版导致世代推进时返回 `409 trial_stale`，本次签发事务回滚，报告读取的 `state` 派生为 `stale`、`binding_valid=false`，必须重跑试跑。
- `mode=full` 直接发布试跑草稿；若存在 `regression_lost` 预约且未显式 `allow_regressions`，返回 `409 coverage_regression`。
- `mode=adjudicated`（默认）把 `issuable_changes` 暂存为 `<trial_id>-safe` 新草稿并签发；裁定为 `blocked` 或签发后安全子集仍丢车时返回 `409 no_safe_subset`/`coverage_regression`。
- 成功后写 `roster_issuances`，试跑状态置 `issued` 并记录签发世代；重复提交同一已签发试跑回读同一签发记录（`duplicate:true`）。

回读核对：`POST /api/admin/trial_readback`（事务内流水线复算）与 `POST /api/admin/trials/<trial_id>/readback`、CLI `trial-readback`（经正式 `POST /api/haul` 等价查询与 `GET /api/haul/receipt` 回读链路）对每个原预约比较实际 `haul_slots` 的 `(identifier, quantity)` 与签发快照预期，返回 `verified` 与逐单 `expected_slots/actual_slots`。`GET /api/admin/trials/<trial_id>` 回读试跑报告与 `binding_valid`。


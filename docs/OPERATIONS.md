# 值班操作

车队派单员可在终端用 `PYTHONPATH=src python3 -m branchhaul demo --dirty` 复核登记册变更。

1. 查看 `initial` 下的业务结果及其版本。`changes.feed.rejected` 列出应退回的数据行。
2. 使用 `current.binding` 核对新目录、词典、限制和观测世代。`signals.reason` 告知某个建议所用的兜底来源。
3. 使用新的请求编号重试被版本变化拦下的回读。若需要恢复目录内容，先通过 `versions` 取当前世代，再用 `load restore` 提交恢复请求。

`sample_data/working_register.json` 是值班开始时的登记。`sample_data/operational_changes.json` 给出来源重发、冲突条目、过期时段及迟到的观测。运行目录 `state/` 存放 SQLite 持久化数据。启用多进程查询时只共享数据库卷，避免运行中复制 WAL 文件。

## 签发前试跑

绿废名册签发前，可用 `PYTHONPATH=src python3 -m branchhaul trial-demo` 跑一遍完整演练：同一批夜班与日班预约并发试跑线上名册和待签草稿，展示夜班新车接替旧车的成对裁定、北区分线撤回导致的漏车拦截、回滚后旧试跑被 `trial_stale` 拒绝、用新游标重跑并签发安全子集，最后经回执回读用原预约核对实际推荐。真实值班时用 `python3 -m branchhaul trial <trial.json>`、`adjudicate`、`issue`、`trial-readback` 四个文件驱动步骤，字段约定见 [SPEC.md](SPEC.md) 的「名册试跑与签发裁定」。

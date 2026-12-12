# #1662 现场积压安全恢复：阶段 1

本工具只在授权节点的离线 SQLite 快照上对账，绝不修改数据库、游标、业务状态或凭据，也不发送请求。适用宿主 xcmax_sync.db 与原 MODstore 接收库 / 另一宿主接收库。不是生产恢复成功证明。

## 执行

1. 在原授权节点核对部署 SHA、租户/设备身份、真实同步目标与原有鉴权。暂停相关同步调度和业务写入，使用既有备份流程或 SQLite online backup API 取得两端一致的独立备份，记录时间与 SHA256；不可只复制正在写入的 WAL 主库。将备份放入受限目录，不上传公开仓库。保留原件。不要把现场数据库直接作为输入。
2. 同一来源与原目标一次对账；`--peer-host` 是 source outbox 中实际保存的 remote_host 精确值，空字符串也是独立分组，必须从现场配置确认实际路由。多目的地或租户不能混用；工具没有足够字段自动证明租户或原目标。未确认则停止。
3. Python 3.11+，从 xc/ 运行：

```sh
umask 077
python scripts/sync_recovery_audit.py --source /private/source-copy.db \
  --peer /private/peer-copy.db --peer-kind modstore --peer-host '' \
  --paired-snapshots-verified --limit 200 > /private/page-0.json
```

使用输出 next_after_id 作为下一页 --after-id，同时传回两份 SHA256（--expected-source-sha256 / --expected-peer-sha256），以及 scope_sha256（--expected-scope-sha256）。保持同一 peer-kind 和 peer-host；不同分组单独从 0 开始。每页最多 1000，直到 has_more=false。每页结果只含状态、局部行编号与快照摘要，仍属内部数据，不公开。非零退出时不采用该页。

源端 sync_outbox 和 sync_changes 均须以 id 为单列 INTEGER 主键。若发件编号非正整数或目标地址缺失、非文本，整页拒绝出具报告。空字符串仍是有效的独立目标，按原文区分大小写。遇到拒绝请核实原始快照和表结构，保留原编号与目标。

## 证据与恢复动作

- receipt_verified_applied：原投递 UUID、完整指纹、收件行和状态一致。仍须核对权威业务对象；不能以收件状态冒充业务验收。
- receipt_verified_pending / conflict / skipped：原件已持久收件但未证明业务完成。沿原授权入口处理 pending；冲突/跳过按原业务事实逐条核对，不统一 apply/skip。
- receipt_identity_conflict 表示按对端索引查到了候选记录，但记录重复，或原始节点、投递编号、指纹中至少一项不一致。即使其中一条记录完全匹配，也要保留冲突，不能标为已送达。
- 对端索引没有命中候选时才记为 receipt_absent_unknown。源端命名空间键必须逐字匹配，缺少原键时保留 legacy_identity_unknown。
- receipt_absent_unknown / legacy_identity_unknown / peer_ledger_unavailable：缺回执并不证明未发送，可能是旧协议或缺账本。禁止自动重放或生成新 ID。
- 所有 mismatch/invalid/unknown：单独隔离核对，禁止覆写原件和游标。
- other_destination_rows 非零：当前报告未覆盖整个待发库，按真实授权目标继续独立对账。

工具不直接设置 sent、failed 或 applied，不提供批量 SQL 回写。生产恢复只能在现场确认原授权和幂等接收协议后，沿现有同步服务按受控批次执行；若原收件回执存在但本地未核销，先复查原投递身份与业务事实，通过原服务重试同一 ID，不能将整批历史 failed 置 pending。旧节点缺幂等回执时停止。每轮核对真实业务对象及双向增量；记录未决项、重启复验，保留备份。不把 Issue 状态或代码合入当作现场验收。

本阶段不提供自动修复历史冲突或直接生产回写；源表无可信租户字段、旧投递无可靠凭证，因此故意保留人工业务核对边界。

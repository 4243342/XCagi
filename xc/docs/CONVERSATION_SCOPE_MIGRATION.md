# 共享库中的会话归属与升级核对

关联 #192、#175。版本 `2026_12_12_conversation_scope` 在原会话表追加三列。消息继续引用原物理外键。新建会话使用独立的物理编号，接口、任务摘要和恢复指针仍使用原对外编号。

| 字段 | 含义 |
|---|---|
| scope_tenant_id | 经核实的企业编号。无企业的平台账号使用独立的 `account:<用户编号>` 存储键，不授予业务权限 |
| scope_mod_id | 经授权的模块编号，空字符串指宿主 |
| public_session_id | 该企业和模块下的对外会话编号 |

同一企业和模块内，一个普通对外编号只对应一条会话。后续版本 `2026_12_12_pinned_scope` 让六个固定的移动端入口按成员分别保存。若已有多位成员使用同一入口，回退会在移除现有索引前停止。所有者仍由 user_id 锁定，删除保留原会话行和修订号。来源不明的旧行保留 NULL。升级不会推断归属、改写消息或自动恢复旧分库。新版本的普通会话列表和回读不会显示未归类记录。旧编号冲突时停止写入，避免把原历史接到新任务。

## 发布前

1. 在可恢复的副本上核实原版本和备份，确认原分库已单独核对。停止写入，禁止混用新旧写入端。在执行这两项迁移前后，分别对同一份副本运行下列只读查询，逐项比较。会话数包括已删除会话，消息数取自实际消息表。按物理编号关联，避免多个成员的同名入口互相重复计数。

```sql
SELECT COUNT(*) AS sessions,
       COUNT(deleted_at) AS deleted_sessions,
       COUNT(revision) AS recorded_revisions,
       COALESCE(SUM(revision), 0) AS revision_sum,
       (SELECT COUNT(*) FROM ai_conversations) AS messages,
       (SELECT COUNT(*) FROM ai_conversations m
        WHERE NOT EXISTS (
            SELECT 1 FROM ai_conversation_sessions s WHERE s.session_id = m.session_id
        )) AS orphan_messages
FROM ai_conversation_sessions;
```

2. 在副本执行 Alembic 升级后，再核对下列分组。查询只返回计数，不读取正文、标题或账号标识。员工记忆前缀单独计入总数，不能据此前缀确认归属。普通会话的三个新字段均为空值时归入历史记录。仅宿主的模块编号允许为空字符串。

```sql
WITH inventory AS (
    SELECT session_id, deleted_at,
           CASE
               WHEN substr(session_id, 1, length('employee-memory:')) = 'employee-memory:'
                   THEN 'employee_prefix'
               WHEN scope_tenant_id IS NULL AND scope_mod_id IS NULL AND public_session_id IS NULL
                   THEN 'unclassified'
               WHEN user_id IS NULL OR user_id <= 0 OR scope_mod_id IS NULL
                    OR (scope_mod_id <> '' AND trim(scope_mod_id) = '')
                    OR COALESCE(trim(scope_tenant_id), '') = ''
                    OR COALESCE(trim(public_session_id), '') = ''
                   THEN 'incomplete'
               ELSE 'scope_present'
           END AS category
    FROM ai_conversation_sessions
), message_counts AS (
    SELECT session_id, COUNT(*) AS n FROM ai_conversations GROUP BY session_id
)
SELECT category, COUNT(*) AS sessions, COUNT(deleted_at) AS deleted_sessions,
       COALESCE(SUM(n), 0) AS messages
FROM inventory LEFT JOIN message_counts USING (session_id)
GROUP BY category ORDER BY category;
```

空库应返回一行全零总计和空分组。各组会话数、删除数分别相加须等于总计，分组消息数之和加上孤立消息数须等于消息总数。若升级前后总计变化，存在孤立消息或范围字段残缺，暂停切换并核对副本。计数和修订号合计不能替代逐行核验。`scope_present` 仅表示字段齐备，员工记忆仍需按其专用存储规则另行核对。

3. 若存在旧会话，先核对原身份、企业、原模块授权、原任务回执和数据保留要求。当前账号所属企业、会话标题或同名编号均不能单独证明历史归属。需要保留可见性的环境在归属核对、受控迁移和验收完成前暂缓切换。此次升级不包含客户数据归类工具。
4. 在隔离环境用同一账号分别验证宿主、两个已授权模块及切换企业后的读写。核对原生与兼容路由、移动同步、重启恢复、迟到回复和删除后重读。通过后再安排正式切换。

## 回退

尚未写入范围信息时可以回退新增列。存在任一已记录的归属字段时降级会停止。此时保留当前库和新增任务回执，先在独立副本核对备份差异和恢复方案。旧版本无法区分新范围，不能直接连接已产生新会话的共享库。

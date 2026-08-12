---
title: "数据库结构：Bridle"
type: "reference"
status: "current"
source_path: "docs/project/database_schema.md"
source_sha256: "1f83291a85719eab8f0d91229e470f3064138b9c6c24b746ca4d9950d1813aa2"
audience: "human"
tags: ["project-document", "human-readable"]
---
# 数据库结构：Bridle

<!-- SCOPE: 当前应用 SQLite 与每项目 .bridle SQLite store 的数据归属、schema 和生命周期。 -->
<!-- DOC_KIND: reference -->
<!-- DOC_ROLE: canonical -->
<!-- READ_WHEN: 需要确认表、字段、关系、存储位置、恢复或迁移边界时阅读。 -->
<!-- PRIMARY_SOURCES: backend/src/bridle/models, backend/src/bridle/agent/runtime/project_storage.py, backend/src/bridle/agent/runtime/change_outbox.py, backend/src/bridle/features/project_map/store.py -->

> **状态：** 当前源码事实基线
> **最后更新：** 2026-08-02

## 1. 存储总览

Bridle 使用一套 workspace 应用 SQLite 和每项目三套职责隔离的 `.bridle` SQLite：

| 存储 | 事实源 | 职责 |
|---|---|---|
| 应用 SQLite | SQLAlchemy `Base.metadata` | 项目、会话、消息、会话记忆、Runtime、投递结果与恢复降级。 |
| `.bridle/mail.db` | `project_storage.py` / `PersistentMailbox` | Runtime 间至少一次 Mail 投递、lease、ACK/NACK 与重试。 |
| `.bridle/change_outbox.db` | `ChangeOutbox` | 正式文件提交 intent、fencing、重试和 `CodeChanged` 转发。 |
| `.bridle/plan.db` | `ProjectPlanStore` | 项目地图、代码实体/关系、语义状态、执行状态与消息回执。 |

四套数据库不能合并或双写同一业务事实。应用库不复制 Mail lease、Outbox intent 或 Map 内容；`.bridle` store 不保存应用会话模型。

## 2. 应用 SQLite：9 张表

| 表 | 主要字段/约束 | 责任 |
|---|---|---|
| `projects` | `id`, `path` 唯一, `name`, `last_opened_at`, 时间戳 | 稳定项目身份。 |
| `project_sessions` | `project_id` FK, `project_path_snapshot`, `title`, `role`, `status`, 时间戳 | 项目会话。 |
| `project_messages` | `session_id` FK, `role`, `content`, `tool_calls`, `tool_result`, `created_at` | 有序对话消息。 |
| `project_session_memories` | `session_id` PK/FK, `summary`, `anchor_message_id`, `updated_at` | 每个会话一个动态短期记忆检查点。 |
| `agent_runtimes` | `agent_id + generation` 唯一，类型、所有者、项目/会话/父级、状态、摘要 | 父、子与 Map Runtime 事实。 |
| `runtime_input_deliveries` | `message_id` 唯一，session/project/target、状态、attempt、入 Mail 时间 | 应用消息到 Runtime 的稳定投递登记。 |
| `runtime_input_results` | `message_id` 唯一，`assistant_message_id`, `status`, `handled_at` | 输入处理结果与 assistant 消息关联。 |
| `runtime_child_result_receipts` | `message_id` 唯一，project/agent/generation、`delivered_at` | 跨重启的子结果交付幂等。 |
| `project_runtime_recovery` | `project_id` PK/FK, `status`, `reason`, `error_type`, `updated_at` | 每项目当前恢复降级事实。 |

### 2.1 逻辑关系

```mermaid
erDiagram
  projects ||--o{ project_sessions : scopes
  project_sessions ||--o{ project_messages : contains
  project_sessions ||--o| project_session_memories : checkpoints
  projects ||--o{ agent_runtimes : scopes
  projects ||--o| project_runtime_recovery : reports
  project_sessions ||--o{ runtime_input_deliveries : registers
  runtime_input_deliveries ||--o| runtime_input_results : handled_as
  agent_runtimes ||--o{ runtime_child_result_receipts : receives
```

`project_session_memories.session_id` 使用 `ON DELETE CASCADE`。其他级联、索引和列类型以当前 SQLAlchemy 模型为准；修改模型时必须同步本文并增加迁移/兼容验证。

## 3. `.bridle/mail.db`

### 3.1 表

| 表 | 责任 |
|---|---|
| `metadata` | `store_kind=mail` 与 `project_id`。 |
| `mail_messages` | envelope、规范地址、类型、JSON payload、单调序号、状态、重试与 lease。 |

`mail_messages.status` 只允许 `pending`、`leased`、`retry_wait`、`delivered`。当前 schema 为 user version 2，使用唯一序号、投递索引、lease 索引和 insert/update guard 保证地址、JSON、时间戳与状态组合规范。

### 3.2 生命周期

- enqueue 先持久化；claim 使用 lease owner/token/expiry。
- ACK/NACK 与续租必须匹配 lease token，防止旧消费者覆盖新代。
- 失败进入可重试状态，不使用 permanent failure、dead-letter 或伪 ACK。
- 旧 Mail schema 只在通过完整预检后原位迁移；不支持的行保持数据库字节不变并返回 `schema_migration_unsupported`。

## 4. `.bridle/change_outbox.db`

### 4.1 表

| 表 | 主要字段 |
|---|---|
| `metadata` | `store_kind=change_outbox`, `project_id`。 |
| `change_intents` | `message_id` PK、`relative_path`、`old_path`、`change_type`、前后 digest、`staging_path`、`state`、`fence_token`、`superseded_by`、attempt/retry、trace/project/agent/generation 与时间戳。 |

状态为 `RESERVED`、`COMMITTING`、`READY`、`DELIVERED` 或 `REBASE_REQUIRED`。活动路径受唯一索引保护；同一路径不能同时存在多个未 supersede 的写入 intent。

### 4.2 提交边界

- 写文件前先保留 Outbox 容量并持久化 intent。
- 正式单文件提交使用 staging、flush/fsync 与原子 replace；多文件不承诺全局原子性。
- 只有成功的正式提交生成 `CodeChanged`，然后幂等转发到 Mail。
- 重启恢复 `RESERVED/COMMITTING/READY/REBASE_REQUIRED`；fence token 防止旧执行者提交。

仓库不再包含旧的 `change_outbox_entries` 平行 schema；Outbox 的唯一生产事实源是 `ChangeOutbox._SCHEMA`。

## 5. `.bridle/plan.db`

`ProjectPlanStore` 负责创建与迁移 Map schema。核心域包括：

- `metadata` 与扫描/语义运行状态；
- plan nodes、edges、变更序列和 verification evidence；
- code entities、relations、annotations、blind spots 与边界；
- module/interface candidates、只读 interface contracts 与 arbitration；
- `map_applied_messages`、`child_spawn_facts`、`child_result_receipts`；
- 节点执行、候选、验证和持久化 wait/completion outbox 事实。

Map 消息的业务更新和 `message_id` 回执在同一事务提交；重复投递不能重复推进 `change_seq`。

## 6. 创建、迁移与恢复

| 范围 | 当前行为 |
|---|---|
| 应用库 | 启动时 `Base.metadata.create_all`；恢复表和会话记忆表使用 `checkfirst`。 |
| Mail | 专用初始化器负责创建、验证和受限的 legacy 原位迁移。 |
| Outbox | `ChangeOutbox` 构造时创建其唯一 schema 并执行恢复。 |
| Map | `ProjectPlanStore.ensure_schema/initialize` 创建并执行其内部迁移。 |

仓库没有 Alembic 或其他通用版本化迁移工作流。`create_all/checkfirst` 只能新增当前表，不能替代历史列变换、回滚或数据恢复方案。

## 7. 数据与安全边界

- 应用数据库和项目 `.bridle` 均保持 workspace/project-local。
- `.bridle/**` 不进入项目代码索引，也不触发 `CodeChanged`。
- 数据库、文档、日志和 `.ai-dev` 证据不得保存 API key、token 或未脱敏环境值。
- 删除、重建、备份或恢复数据库前必须有单独的可验证方案；当前文档不授权推测性操作。

## 8. 维护与验证

- 应用表数量、模型字段、store schema 或数据归属变化时同步本文。
- 验证应用表：运行模型/数据库定向测试，并核对 `backend/src/bridle/models/__init__.py` 的注册范围。
- 验证 Mail：`python -m pytest backend/tests/agent/runtime/test_persistent_mailbox.py backend/tests/agent/runtime/test_runtime_persistence.py -q`。
- 验证 Outbox：运行 `backend/tests/agent/runtime` 中 ChangeOutbox 相关测试，并确认仓库不存在 `change_outbox_entries`。
- 验证 Map：运行 `python -m pytest backend/tests/features/project_map -q`。

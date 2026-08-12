---
title: "ADR-002：本地 SQLite、SQLAlchemy async 与职责隔离 store"
type: "reference"
status: "current"
source_path: "docs/reference/adrs/adr-002-local-sqlite-sqlalchemy.md"
source_sha256: "0916b87ad4717f0bda629c9e451fd9340cc527a470b7cbafe62e3944a18cd6ad"
audience: "human"
tags: ["project-document", "human-readable"]
---
# ADR-002：本地 SQLite、SQLAlchemy async 与职责隔离 store

<!-- DOC_KIND: decision -->
<!-- DOC_ROLE: canonical -->
<!-- PRIMARY_SOURCES: backend/src/bridle/models, backend/src/bridle/database.py, backend/src/bridle/agent/runtime/project_storage.py, backend/src/bridle/agent/runtime/change_outbox.py, backend/src/bridle/features/project_map/store.py -->

**状态：** Accepted
**最后更新：** 2026-07-19

## Context

Bridle 是 local-first workspace runtime，需要在不依赖远程数据库的情况下保存应用会话和每项目运行事实。同时，Mail lease、文件提交 intent 与项目地图具有不同的一致性、恢复和并发语义，不能用一个通用状态表或平行 schema 混合管理。

## Decision

1. 使用 workspace 应用 SQLite + SQLAlchemy async/aiosqlite 保存 9 张应用表：项目、会话、消息、会话记忆、Runtime、输入投递、输入结果、子结果回执和项目恢复降级。
2. 每项目 `.bridle` 下保持三个职责隔离 SQLite：
   - `mail.db`：`PersistentMailbox` 与专用 Mail schema；
   - `change_outbox.db`：`ChangeOutbox` 的唯一 `change_intents` schema；
   - `plan.db`：`ProjectPlanStore` 的 Map/执行/验证事实。
3. 每个 store 只能由其生产入口创建、迁移和恢复，不保留跨 store 聚合初始化器、双写或平行旧表。
4. 应用启动继续使用 `Base.metadata.create_all/checkfirst`；Mail 和 Map 只执行各自已测试的内部迁移。Alembic 依赖不等于活动迁移链。

## Consequences

### Positive

- 本地部署简单，workspace/project 数据边界明确。
- Mail、Outbox、Map 可分别实现事务、fencing、幂等和恢复。
- 删除旧 `change_outbox_entries` 后，正式提交只有一个 Outbox schema 事实源。

### Negative

- 多个 SQLite 需要明确关闭顺序和跨库最终一致性设计。
- 当前缺少通用 schema version、升级、回滚、备份与恢复流程。
- 未来不兼容列变更不能依赖 `create_all` 自动完成。

## Rejected Alternatives

| 方案 | 原因 |
|---|---|
| 单个通用 SQLite 保存全部状态 | 混淆应用会话、Mail transport、Outbox commit 与 Map 业务事务。 |
| 在 `project_storage.py` 保留第二套 Outbox schema | 会与生产 `ChangeOutbox._SCHEMA` 漂移，违反单一事实源。 |
| 仅因依赖已安装就宣称 Alembic 已启用 | 仓库没有 migration environment、版本脚本或升级/回滚测试。 |
| 当前改用远程数据库 | 增加部署和网络依赖，且没有已确认需求。 |

## Verification

- 表与字段对照 [database_schema.md](../../project/database_schema.md) 和当前模型/store 源码。
- 运行 Runtime/Mail/Outbox/Map 定向测试。
- 文本检查仓库中不存在 `change_outbox_entries`、旧 Outbox schema 或生产调用的聚合初始化器。
- 引入正式迁移链时必须更新本 ADR，并提供升级、回滚和故障恢复测试。

---
title: "参考文档"
type: "reference"
status: "current"
source_path: "docs/reference/README.md"
source_sha256: "5c1509071261e2420614c47cc6ac9b1023ed5439230f65ea49285610e75b694c"
audience: "human"
tags: ["project-document", "human-readable"]
---
# 参考文档

<!-- DOC_KIND: index -->
<!-- DOC_ROLE: canonical -->
<!-- PRIMARY_SOURCES: docs/reference/adrs, docs/reference/guides, backend/pyproject.toml, frontend/package.json, .github/workflows -->

> **最后更新：** 2026-07-19

本目录保存稳定架构决策和跨任务可复用指南。当前事实优先来自源码、配置、测试和真实 `.ai-dev` 证据；缺失的历史 Context Store 不能覆盖当前实现。

## ADR

| 文档 | 决策 |
|---|---|
| [ADR-001](adrs/adr-001-fastapi-backend.md) | FastAPI/Uvicorn 与本地 API 边界。 |
| [ADR-002](adrs/adr-002-local-sqlite-sqlalchemy.md) | 应用 SQLite + 三个职责隔离项目 store。 |
| [ADR-003](adrs/adr-003-react-vite-frontend.md) | React/Vite 前端。 |
| [ADR-004](adrs/adr-004-langfuse-v4-observability.md) | 可选 Langfuse v4 与结构化日志。 |
| [ADR-005](adrs/adr-005-trusted-docker-gate.md) | 受信 Linux/Docker evidence 门禁。 |

## Guides

| 文档 | 用途 |
|---|---|
| [Testing Strategy](guides/testing-strategy.md) | 风险驱动测试、模块合同和证据规则。 |
| [Workspace Runtime Patterns](guides/workspace-runtime-patterns.md) | workspace-local 实现模式。 |
| [Project Pitfalls](guides/project-pitfalls.md) | 已确认的常见偏差与预防检查。 |

## 维护规则

- 架构边界改变时先更新/新增 ADR，再同步项目文档和实现。
- 指南只记录可重复流程，不保存一次性任务状态。
- 源码/配置与文档冲突时先核实实现，再修正文档；不能靠建立空 `.ai-dev` 文件掩盖断链。
- 外部研究、市场或性能结论需要单独来源和日期；当前目录不宣称不存在的调研证据。

---
title: "Bridle — Claude / Cursor 项目规则"
type: "reference"
status: "current"
source_path: "CLAUDE.md"
source_sha256: "1b3eb4c28fe57ca1faaf470f0345cd83051c1f008ffc619a1019be81d86b4d51"
audience: "human"
tags: ["project-document", "human-readable"]
---
# Bridle — Claude / Cursor 项目规则

## Langfuse Observability

Langfuse SDK 锁 v4（`langfuse>=4,<5`）。适配器只用 `start_observation(as_type=..., ...)` + `observation.start_observation(...)` 显式 parent 句柄链；禁止使用 `client.trace(...)`（v2 不存在）和 `start_as_current_observation`（会污染 OTel context）。启动期仅做静态 SDK 方法探测，不调 `auth_check()`。

---
title: "NFR-LOG-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/16"
audience: "machine"
tags: ["project-item", "requirement"]
---
# NFR-LOG-001

## acceptance

[
  "AC-LOG-001"
]

## dependencies

[]

## evidence_strategy

automated

## id

NFR-LOG-001

## kind

requirement

## statement

所有 8 个阶段复用现有结构化日志入口，关联 trace-id、turn-id、attempt-id、request-id 和 batch-id，记录开始、授权决定、重试、状态转换、取消、恢复、失败与结束；禁止记录 API Key、Authorization 和完整环境。

## status

pending

---
title: "REQ-TURN-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/6"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-TURN-001

## acceptance

[
  "AC-TURN-001"
]

## dependencies

[
  "SEC-TOOLS-001"
]

## evidence_strategy

automated

## id

REQ-TURN-001

## kind

requirement

## statement

整改 P0-06、P0-08、P1-12：采用方案 3 持久异步 Turn，提供 POST turns→202、查询、取消、显式新 attempt 与版本化事件；数据库为事实源、SSE 只通知，旧消息不得使用新 context。

## status

pending

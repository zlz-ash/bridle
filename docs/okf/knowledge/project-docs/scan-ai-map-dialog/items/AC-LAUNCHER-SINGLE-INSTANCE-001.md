---
title: "AC-LAUNCHER-SINGLE-INSTANCE-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/scan-ai-map-dialog.json"
source_sha256: "eb589282a0114b1423c1814e483dc195108ac583e711bf5d04c9911ac91ff271"
json_pointer: "/items/9"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-LAUNCHER-SINGLE-INSTANCE-001

## acceptance

[]

## dependencies

[
  "REQ-LAUNCHER-SINGLE-INSTANCE-001"
]

## evidence_strategy

automated

## id

AC-LAUNCHER-SINGLE-INSTANCE-001

## kind

acceptance

## statement

定向启动器测试覆盖活动会话存在、状态文件陈旧、launcher PID 不存在和正常首次启动；活动会话存在时 browser_started、backend_started、frontend_started 均不得再次出现。

## status

pending

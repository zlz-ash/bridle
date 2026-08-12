---
title: "AC-SCAN-AI-PHASE-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/scan-ai-map-dialog.json"
source_sha256: "eb589282a0114b1423c1814e483dc195108ac583e711bf5d04c9911ac91ff271"
json_pointer: "/items/1"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-SCAN-AI-PHASE-001

## acceptance

[]

## dependencies

[
  "REQ-SCAN-AI-PHASE-001"
]

## evidence_strategy

automated

## id

AC-SCAN-AI-PHASE-001

## kind

acceptance

## statement

定向测试覆盖静态扫描、AI 分析、完成的顺序；同一任务只调用一次 AI；provider 失败时任务显式失败且可重试，静态地图继续可读；取消和重试不产生错误的 completed 状态。

## status

pending

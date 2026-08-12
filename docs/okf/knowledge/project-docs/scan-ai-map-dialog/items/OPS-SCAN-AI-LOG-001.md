---
title: "OPS-SCAN-AI-LOG-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/scan-ai-map-dialog.json"
source_sha256: "eb589282a0114b1423c1814e483dc195108ac583e711bf5d04c9911ac91ff271"
json_pointer: "/items/10"
audience: "machine"
tags: ["project-item", "requirement"]
---
# OPS-SCAN-AI-LOG-001

## acceptance

[]

## dependencies

[
  "REQ-SCAN-AI-PHASE-001",
  "REQ-MAP-CANDIDATE-DECISION-001"
]

## evidence_strategy

automated

## id

OPS-SCAN-AI-LOG-001

## kind

requirement

## statement

扫描协调器复用现有 LoggingFacade，以同一 task_id/project_id 记录扫描开始、静态阶段完成、AI 阶段开始、候选结果摘要、完成、失败、重试和取消；不得新增日志框架。

## status

pending

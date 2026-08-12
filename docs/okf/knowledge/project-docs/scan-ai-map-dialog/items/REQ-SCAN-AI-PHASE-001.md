---
title: "REQ-SCAN-AI-PHASE-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/scan-ai-map-dialog.json"
source_sha256: "eb589282a0114b1423c1814e483dc195108ac583e711bf5d04c9911ac91ff271"
json_pointer: "/items/0"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-SCAN-AI-PHASE-001

## acceptance

[
  "AC-SCAN-AI-PHASE-001"
]

## dependencies

[]

## evidence_strategy

automated

## id

REQ-SCAN-AI-PHASE-001

## kind

requirement

## statement

用户启动项目扫描后，任务必须先完成静态代码地图扫描，再调用现有 mapping agent 和真实 provider 进行 AI 语义分析；只有两个阶段都成功后才能标记为 completed，前端必须显示当前阶段，禁止在 AI 分析前显示扫描成功。

## status

pending

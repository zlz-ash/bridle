---
title: "REQ-LAUNCHER-SINGLE-INSTANCE-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/scan-ai-map-dialog.json"
source_sha256: "eb589282a0114b1423c1814e483dc195108ac583e711bf5d04c9911ac91ff271"
json_pointer: "/items/8"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-LAUNCHER-SINGLE-INSTANCE-001

## acceptance

[
  "AC-LAUNCHER-SINGLE-INSTANCE-001"
]

## dependencies

[]

## evidence_strategy

automated

## id

REQ-LAUNCHER-SINGLE-INSTANCE-001

## kind

requirement

## statement

一键启动器必须在启动后端、前端或浏览器前识别同一项目仍在运行的 launcher 会话；重复调用不得再次打开网页或启动第二组服务，并记录可诊断的 duplicate_launch_blocked 事件和明确使用提示。

## status

pending

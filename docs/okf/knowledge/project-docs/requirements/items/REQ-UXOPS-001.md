---
title: "REQ-UXOPS-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/12"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-UXOPS-001

## acceptance

[
  "AC-UXOPS-001"
]

## dependencies

[
  "REQ-REALAPI-001",
  "REQ-TURN-001"
]

## evidence_strategy

automated

## id

REQ-UXOPS-001

## kind

requirement

## statement

整改 P1-10、P1-11：UI 提供明确开始扫描操作，由用户触发持久 MapScanJob，并提供 status/cancel/retry/恢复反馈；容器使用仓库内固定 Dockerfile/build command 与不可变 digest，验证真实 Linux UID/GID、挂载、网络和清理。

## status

pending

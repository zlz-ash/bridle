---
title: "AC-UXOPS-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/13"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-UXOPS-001

## acceptance

[]

## dependencies

[
  "REQ-UXOPS-001"
]

## evidence_strategy

automated

## id

AC-UXOPS-001

## kind

acceptance

## statement

open 不自动扫描，用户可完成 open→scan→chat；空/普通/失败/取消/重启恢复状态在 UI 可见；Linux Docker gate 验证只读/读写挂载、非 root、所有权、网络、超时清理和 digest 一致性。

## status

pending

---
title: "SEC-TOOLS-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/4"
audience: "machine"
tags: ["project-item", "requirement"]
---
# SEC-TOOLS-001

## acceptance

[
  "AC-TOOLS-001"
]

## dependencies

[
  "REQ-HTTP-001"
]

## evidence_strategy

automated

## id

SEC-TOOLS-001

## kind

requirement

## statement

整改 P0-04、P1-02、P1-04、P1-14：由单一 Pydantic 工具目录同时驱动 Provider schema、registry、可见性、参数校验和 Runtime grant 执行授权；删除 strict 半成品与联网搜索占位，连续 3 次相同规范化语义结果直接 blocked/repeated_tool_result。

## status

pending

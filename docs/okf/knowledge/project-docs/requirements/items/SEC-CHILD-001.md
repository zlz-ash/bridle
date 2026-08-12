---
title: "SEC-CHILD-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/8"
audience: "machine"
tags: ["project-item", "requirement"]
---
# SEC-CHILD-001

## acceptance

[
  "AC-CHILD-001"
]

## dependencies

[
  "SEC-TOOLS-001",
  "REQ-TURN-001"
]

## evidence_strategy

automated

## id

SEC-CHILD-001

## kind

requirement

## statement

整改 P0-05、P1-05、P1-06、P2-01：在现有 Host、授权和 Mail 基础上派生窄 grant，启动真实 Child Provider generation，以 durable attempt-id 与 await_child_result 回传；删除 snapshot 冒充执行和旧 receipt 吞重试分支。

## status

pending

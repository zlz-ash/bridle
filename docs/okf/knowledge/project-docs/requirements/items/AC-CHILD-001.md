---
title: "AC-CHILD-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/9"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-CHILD-001

## acceptance

[]

## dependencies

[
  "SEC-CHILD-001"
]

## evidence_strategy

automated

## id

AC-CHILD-001

## kind

acceptance

## statement

端到端证明 Parent generation→dispatch→Child generation→child tool→durable result→Parent generation；active attempt 幂等复用，terminal retry 生成新 generation/supersedes，迟到旧回执不覆盖，跨重启恢复且 child 不越权。

## status

pending

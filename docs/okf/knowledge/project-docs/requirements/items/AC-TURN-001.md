---
title: "AC-TURN-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/7"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-TURN-001

## acceptance

[]

## dependencies

[
  "REQ-TURN-001"
]

## evidence_strategy

automated

## id

AC-TURN-001

## kind

acceptance

## statement

同一 idempotency key 只产生同一 Turn；queued 可恢复，Provider 发出后崩溃只落 interrupted 且不自动重放；覆盖 queued/running-before-send/running-after-send/waiting_child/completed/cancelled、SSE gap、刷新、重启和重复提交，并连续 3 次验证后台任务先于 DB teardown 结束。

## status

pending

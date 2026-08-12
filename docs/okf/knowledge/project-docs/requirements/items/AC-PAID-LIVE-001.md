---
title: "AC-PAID-LIVE-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/19"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-PAID-LIVE-001

## acceptance

[]

## dependencies

[
  "OPS-PAID-LIVE-001"
]

## evidence_strategy

manual-approved

## id

AC-PAID-LIVE-001

## kind

acceptance

## statement

在没有 ash 新授权时，流水线不登记或运行付费 command-id，所有报告将真实付费链标为 Unverified；非付费测试不得伪造 Live 通过。

## status

pending

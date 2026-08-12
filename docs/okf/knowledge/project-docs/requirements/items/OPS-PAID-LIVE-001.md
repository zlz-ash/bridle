---
title: "OPS-PAID-LIVE-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/18"
audience: "machine"
tags: ["project-item", "requirement"]
---
# OPS-PAID-LIVE-001

## acceptance

[
  "AC-PAID-LIVE-001"
]

## dependencies

[
  "OPS-LIVE-001"
]

## evidence_strategy

manual-approved

## id

OPS-PAID-LIVE-001

## kind

requirement

## statement

Codex 只能实现、静态检查和验证不产生费用的 contract/local 测试，不得运行任何付费 DeepSeek 请求；真实付费 live 执行必须等待 ash 单独、明确、绑定 command-id 的未来授权。

## status

pending

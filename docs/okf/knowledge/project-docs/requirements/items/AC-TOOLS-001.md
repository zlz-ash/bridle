---
title: "AC-TOOLS-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/5"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-TOOLS-001

## acceptance

[]

## dependencies

[
  "SEC-TOOLS-001"
]

## evidence_strategy

automated

## id

AC-TOOLS-001

## kind

acceptance

## statement

普通 function-calling schema 与 registry 精确一致，strict 配置被拒绝，未知/越界/过期 grant 同时不可见且不可执行；直接 handler 绕过、成功/失败重复、随机字段和真实进展重置均有测试，且不存在固定模型/工具轮数上限。

## status

pending

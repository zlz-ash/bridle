---
title: "REQ-CHILD-ROLE-ROUTING-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/22"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-CHILD-ROLE-ROUTING-001

## acceptance

[
  "AC-CHILD-ROLE-ROUTING-001"
]

## dependencies

[]

## evidence_strategy

automated

## id

REQ-CHILD-ROLE-ROUTING-001

## kind

requirement

## statement

规划代理派发子代理时必须按子任务最终交付物显式选择 target_role：语义地图、模块关系或盲点证据使用 mapping；为实现修改而进行的代码诊断、代码修改或测试使用 executing；对既有改动或证据的独立只读审查使用 sidecar。不得将 mapping 作为通用研究角色或缺省回退。

## status

pending

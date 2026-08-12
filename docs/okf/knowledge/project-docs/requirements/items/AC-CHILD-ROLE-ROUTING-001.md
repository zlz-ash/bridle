---
title: "AC-CHILD-ROLE-ROUTING-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/21"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-CHILD-ROLE-ROUTING-001

## acceptance

[]

## dependencies

[]

## evidence_strategy

automated

## id

AC-CHILD-ROLE-ROUTING-001

## kind

acceptance

## statement

静态测试证明规划提示词按最终交付物区分 mapping、executing、sidecar，并明确含糊的“分析”任务不能仅凭动词选角色；dispatch_child_agent 的 target_role 在 Provider schema 中为必填，三个合法角色均可通过，缺失或未知角色在 handler 执行前返回 invalid_tool_arguments，且失败不创建 child attempt。

## status

pending

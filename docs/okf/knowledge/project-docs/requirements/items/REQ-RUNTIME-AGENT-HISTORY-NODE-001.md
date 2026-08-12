---
title: "REQ-RUNTIME-AGENT-HISTORY-NODE-001"
type: "requirement"
status: "complete"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/28"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-RUNTIME-AGENT-HISTORY-NODE-001

## acceptance

[
  "AC-RUNTIME-AGENT-HISTORY-NODE-001"
]

## completion_evidence

{
  "batch_id": "BATCH-RUNTIME-MESSAGE-EXECUTION-001",
  "receipt_paths": [
    ".ai-dev/history/run-stage/000ab0ee062d9214d670a466a872d3464edb9de8cf8a35a6f84c05d5b0b0d04c.json",
    ".ai-dev/history/run-stage/3e556cd8834ff3c500dae8ec0dcccab9d51cf767f98471887a729e1842e62105.json",
    ".ai-dev/history/run-stage/fd494e5971b0a98e68c2cfaca0680c8fa8c99bac248e276c60044607cce9d9fe.json"
  ]
}

## dependencies

[]

## evidence_strategy

automated

## id

REQ-RUNTIME-AGENT-HISTORY-NODE-001

## kind

requirement

## statement

Agent 原始消息、工具调用与工具结果必须在项目数据库中按 session_id、agent_id、generation/attempt_id 和单调序号持久化，支持整会话和单 Agent 的有序重建；不得按每个 session 或 Agent 动态创建物理表。计划节点查询必须同时返回当前活跃或最近终态执行摘要，普通调用方不再为了查看节点状态单独查询 execution 模式；完整执行历史和 await 同步保持独立能力。

## status

complete

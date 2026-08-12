---
title: "AC-RUNTIME-AGENT-HISTORY-NODE-001"
type: "acceptance"
status: "complete"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/27"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-RUNTIME-AGENT-HISTORY-NODE-001

## acceptance

[]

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

AC-RUNTIME-AGENT-HISTORY-NODE-001

## kind

acceptance

## statement

迁移与定向测试覆盖同一 session 下主 Agent、executing、mapping、sidecar 的消息和工具链隔离及全会话排序，旧消息继续可读；SQLite 查询计划命中 session+sequence、session+agent+sequence、attempt+sequence、mail target+status 和 child attempt session 复合索引，不出现目标查询全表扫描或临时排序；读取计划节点一次返回 node 与 current_execution 摘要，而完整历史和 await 接口行为保持不变。

## status

complete

---
title: "REQ-RUNTIME-GRANT-MAILBOX-001"
type: "requirement"
status: "complete"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/26"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-RUNTIME-GRANT-MAILBOX-001

## acceptance

[
  "AC-RUNTIME-GRANT-MAILBOX-001"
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

REQ-RUNTIME-GRANT-MAILBOX-001

## kind

requirement

## statement

Turn Grant 的有效期必须绑定 Agent generation 生命周期和显式撤销，不得以固定 300 秒权限超时打断仍有效的长任务；Provider wall-time 预算继续独立生效。主输入处理结果成功持久化后必须使对应 mailbox 消息最终进入 delivered；重投发现相同 message_id 已有 handled 结果时只补确认，不得再次调用 Provider。

## status

complete

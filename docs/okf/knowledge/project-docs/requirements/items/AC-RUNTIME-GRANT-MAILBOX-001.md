---
title: "AC-RUNTIME-GRANT-MAILBOX-001"
type: "acceptance"
status: "complete"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/25"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-RUNTIME-GRANT-MAILBOX-001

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

AC-RUNTIME-GRANT-MAILBOX-001

## kind

acceptance

## statement

静态测试使用可控时钟证明超过 300 秒但 generation 未撤销时仍可消费本代执行结果，撤销或换代后旧 Grant 立即拒绝，max_wall_seconds 仍能终止超预算运行；成功结果提交后的邮箱状态为 delivered，模拟提交后确认中断并重启或重投时能够对账补确认且 Provider 零次重复调用，失败、恢复和最终状态均写结构化日志。

## status

complete

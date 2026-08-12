---
title: "AC-REALAPI-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/1"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-REALAPI-001

## acceptance

[]

## dependencies

[
  "REQ-REALAPI-001"
]

## evidence_strategy

automated

## id

AC-REALAPI-001

## kind

acceptance

## statement

RED/GREEN 覆盖缺 Key、未知 provider、stub 值、空/unknown model、并发 app fixture、Docker 各失败阶段和生产 wheel 内容；backend/src 无测试 Fake/Stub 导入，失败日志脱敏且不返回伪成功。

## status

pending

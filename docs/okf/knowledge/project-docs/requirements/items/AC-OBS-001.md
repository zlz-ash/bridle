---
title: "AC-OBS-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/11"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-OBS-001

## acceptance

[]

## dependencies

[
  "SEC-OBS-001"
]

## evidence_strategy

automated

## id

AC-OBS-001

## kind

acceptance

## statement

公共云 host 只存在于拒绝测试；本地 trace 树与数据库 attempt 一致，flush 后无 pending export，断网恢复不重复，Key/Authorization/完整环境不记录；生产故障 health degraded 且业务结果不变，live profile fail closed。

## status

pending

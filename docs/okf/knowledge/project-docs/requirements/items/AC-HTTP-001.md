---
title: "AC-HTTP-001"
type: "acceptance"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/3"
audience: "machine"
tags: ["project-item", "acceptance"]
---
# AC-HTTP-001

## acceptance

[]

## dependencies

[
  "REQ-HTTP-001"
]

## evidence_strategy

automated

## id

AC-HTTP-001

## kind

acceptance

## statement

本地 wire server 覆盖 Retry-After 秒/HTTP-date、500 后成功、503 超预算、401/400/402/403/422 不重试、取消终止连接和写后断开不重放；request-id、attempt、retryable 可追踪且 Authorization 不入日志。

## status

pending

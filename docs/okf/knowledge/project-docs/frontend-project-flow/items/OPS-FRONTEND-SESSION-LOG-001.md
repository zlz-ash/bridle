---
title: "OPS-FRONTEND-SESSION-LOG-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/frontend-project-flow.json"
source_sha256: "6f35834dd85b2baf100a06b143f467d0ecadcd3e2160a3b0c1529a46f2b48077"
json_pointer: "/items/4"
audience: "machine"
tags: ["project-item", "requirement"]
---
# OPS-FRONTEND-SESSION-LOG-001

## acceptance

[]

## dependencies

[
  "REQ-FRONTEND-LAST-SESSION-001"
]

## evidence_strategy

automated

## id

OPS-FRONTEND-SESSION-LOG-001

## kind

requirement

## statement

最后会话偏好使用前端 localStorage 按项目保存；选择历史会话或创建新会话后立即更新。存储读写失败不得阻断业务，并记录不含项目路径、消息正文或凭据的结构化日志。

## status

pending

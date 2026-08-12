---
title: "REQ-FRONTEND-LAST-SESSION-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/frontend-project-flow.json"
source_sha256: "6f35834dd85b2baf100a06b143f467d0ecadcd3e2160a3b0c1529a46f2b48077"
json_pointer: "/items/3"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-FRONTEND-LAST-SESSION-001

## acceptance

[]

## dependencies

[
  "REQ-FRONTEND-PROJECT-GATES-001"
]

## evidence_strategy

automated

## id

REQ-FRONTEND-LAST-SESSION-001

## kind

requirement

## statement

用户选择项目且会话列表加载完成后，前端按项目恢复最后打开的有效会话；无记录或记录失效时回退到该项目按 updated_at 倒序的第一会话，列表为空时保持空会话，不得跨项目串用会话 ID。

## status

pending

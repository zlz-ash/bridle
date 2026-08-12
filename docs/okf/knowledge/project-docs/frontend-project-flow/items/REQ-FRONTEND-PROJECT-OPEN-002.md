---
title: "REQ-FRONTEND-PROJECT-OPEN-002"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/frontend-project-flow.json"
source_sha256: "6f35834dd85b2baf100a06b143f467d0ecadcd3e2160a3b0c1529a46f2b48077"
json_pointer: "/items/1"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-FRONTEND-PROJECT-OPEN-002

## acceptance

[
  "AC-FRONTEND-PROJECT-OPEN-002"
]

## dependencies

[
  "REQ-FRONTEND-PROJECT-GATES-001"
]

## evidence_strategy

automated

## id

REQ-FRONTEND-PROJECT-OPEN-002

## kind

requirement

## statement

用户从前端选择本地文件夹时，由本机后端弹出系统目录选择器并返回绝对路径；前端显示所选文件夹名称和路径，用户确认后才调用既有项目登记接口。取消选择时恢复可操作状态且不登记项目，选择器不可用或打开失败时显示可执行的错误提示。

## status

pending

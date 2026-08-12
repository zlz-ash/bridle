---
title: "REQ-REALAPI-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/0"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-REALAPI-001

## acceptance

[
  "AC-REALAPI-001"
]

## dependencies

[]

## evidence_strategy

automated

## id

REQ-REALAPI-001

## kind

requirement

## statement

整改 P0-01、P0-02、P1-08、P1-09：生产 composition root 只能装配真实 Provider 与真实容器 runner，删除生产 Fake/Stub、测试依赖注入和容器 dry-run/fallback；缺 provider、Key、base URL、model 或 Docker 时返回稳定 typed error。

## status

pending

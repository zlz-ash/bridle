---
title: "OPS-LIVE-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/14"
audience: "machine"
tags: ["project-item", "requirement"]
---
# OPS-LIVE-001

## acceptance

[
  "AC-LIVE-001"
]

## dependencies

[
  "REQ-REALAPI-001",
  "REQ-HTTP-001",
  "SEC-TOOLS-001",
  "REQ-TURN-001",
  "SEC-CHILD-001",
  "SEC-OBS-001",
  "REQ-UXOPS-001"
]

## evidence_strategy

hybrid

## id

OPS-LIVE-001

## kind

requirement

## statement

整改 P1-13、P2-02、P2-03、P2-04：实现受控 live suite、interface contract 迁移、当前文档与 producer 路径收口；旧 API/配置/文档入口不存在，所有瞬时数据只写 D 盘 .ai-dev-runtime，.ai-dev/history 仅保留证据。

## status

pending

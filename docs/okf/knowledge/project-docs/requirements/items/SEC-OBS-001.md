---
title: "SEC-OBS-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/10"
audience: "machine"
tags: ["project-item", "requirement"]
---
# SEC-OBS-001

## acceptance

[
  "AC-OBS-001"
]

## dependencies

[
  "REQ-TURN-001",
  "SEC-CHILD-001"
]

## evidence_strategy

automated

## id

SEC-OBS-001

## kind

requirement

## statement

整改 P0-07、P1-07：观测配置只允许 off 或 local_langfuse 与本地 allowlist，拒绝公共云 host 和静默 Noop；覆盖 Turn、Provider、tool、child、Mail、container、test，并为生产提供 D 盘 durable outbox。

## status

pending

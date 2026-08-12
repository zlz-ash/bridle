---
title: "REQ-SEMANTIC-MAP-VISIBILITY-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/scan-ai-map-dialog.json"
source_sha256: "eb589282a0114b1423c1814e483dc195108ac583e711bf5d04c9911ac91ff271"
json_pointer: "/items/4"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-SEMANTIC-MAP-VISIBILITY-001

## acceptance

[
  "AC-SEMANTIC-MAP-VISIBILITY-001"
]

## dependencies

[
  "REQ-SCAN-AI-PHASE-001"
]

## evidence_strategy

automated

## id

REQ-SEMANTIC-MAP-VISIBILITY-001

## kind

requirement

## statement

静态扫描生成实体后，语义地图必须可选择、可见且文字和连线可读；扫描完成且计划地图为空时默认展示语义地图；适应画布必须根据实际节点边界计算，不得使用固定 zoom=1、pan=0 冒充适应。

## status

pending

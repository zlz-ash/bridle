---
title: "REQ-PLAN-NODE-CAPABILITY-SEMANTICS-001"
type: "requirement"
status: "complete"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/30"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-PLAN-NODE-CAPABILITY-SEMANTICS-001

## acceptance

[
  "AC-PLAN-NODE-CAPABILITY-SEMANTICS-001"
]

## completion_evidence

{
  "batch_id": "BATCH-PLAN-NODE-SEMANTICS-001",
  "receipt_paths": [
    ".ai-dev/history/run-stage/682981a6e701337a83bd4a55c18d2da7e28d5b3fc3d1057cd7dfc1350aa9e4cb.json",
    ".ai-dev/history/run-stage/f0b56ee8d18100f94af40695915e4a2e2eadffe520c1cfbe84c0478806ecfb33.json",
    ".ai-dev/history/run-stage/4322c4056148855345707236b92dfea2e191dcee8a174b77024f230e10054256.json",
    ".ai-dev/history/BATCH-PLAN-NODE-SEMANTICS-001/reviews/spec-test-review/46d27c83a09430a71abc400c2ac39d700f771fd179d7285f7ebc70710ad2ce16.json",
    ".ai-dev/history/BATCH-PLAN-NODE-SEMANTICS-001/reviews/quality-review/802d920cd455bd18b4bf7b769b9d9d0c73c35404417fbbd7225e6d646812bd93.json"
  ]
}

## dependencies

[]

## evidence_strategy

automated

## id

REQ-PLAN-NODE-CAPABILITY-SEMANTICS-001

## kind

requirement

## statement

规划提示词必须解释编写计划节点的目的：将用户的修改意图转化为项目准备实现的功能或能力，并持久化为可确认、可验收、可追踪的项目地图语义锚点。每个节点的标题应说明准备实现的能力，目标应说明产生该能力的原因、期望行为、影响范围和完成后的可观察结果，依赖只表达项目能力之间真实存在的先后或依赖关系，节点数量和粒度由当前项目需求决定。提示词不得写入具体项目、具体功能或固定节点数量的示例。

## status

complete

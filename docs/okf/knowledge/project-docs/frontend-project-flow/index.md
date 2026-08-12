---
title: "frontend-project-flow.json source"
type: "reference"
status: "current"
source_path: ".ai-dev/project-docs/frontend-project-flow.json"
source_sha256: "6f35834dd85b2baf100a06b143f467d0ecadcd3e2160a3b0c1529a46f2b48077"
json_pointer: ""
audience: "machine"
tags: ["project-document", "json-source"]
---
# frontend-project-flow.json

Exact source: `../../../references/project-docs/frontend-project-flow.json`

```json
{
  "contract_binding": {
    "analysis_hash": "2d69f1c7ad754a787eaf68bd147113e6690bb133d9e8f82eabffdf65c5bce92d",
    "binding_hash": "8be3ca7bdf85ef4e74a263c8e8876e3b037c518b2c455a9d630e3d98accc5649",
    "candidate_hash": "8eba913cfa5590fcd5a49176366be7f16d3ac9fade61af00620c7b87b9cd0699",
    "confirmation_checkpoint": "8a3e3dc4bc46a02e4967a47ea0135c98ba568e082de7e95692d43160e89d29e0",
    "confirmation_ref": "chat:ash-approved-plan-node-semantics-2026-08-12",
    "default_profile_hash": "ef22f6b828c1894a7b90fd07ae9aa4dd742bc01e4e9028ca40b46b07baa5f867",
    "kind": "pipeline-contract-binding",
    "profile_hash": "4248c75e495596cbaed22324a0b6e6148618404a22c0f114c00ac675cb99cf19",
    "profile_receipt_hash": "cc2be01fc0bf23d540419ade2b0b42143b9e87e458cbf482661c31da927ffbe2",
    "requirements_receipt_hash": "4b728fae1951ddc4dca75c2765273db6cb8ac19187b0eb3b1e5736449c57a9c5",
    "schema_version": 1
  },
  "items": [
    {
      "acceptance": [],
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "REQ-FRONTEND-PROJECT-GATES-001",
      "kind": "requirement",
      "statement": "应用启动时不自动选择项目；无活动项目时不得伪装选中列表第一项目，不渲染会话卡片，并禁用历史、缩放、检查器和发送入口且提供原因提示；用户选择项目后仍须手动启动扫描，地图、会话和 Turn 按既有门禁逐级启用。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-FRONTEND-PROJECT-OPEN-002"
      ],
      "dependencies": [
        "REQ-FRONTEND-PROJECT-GATES-001"
      ],
      "evidence_strategy": "automated",
      "id": "REQ-FRONTEND-PROJECT-OPEN-002",
      "kind": "requirement",
      "statement": "用户从前端选择本地文件夹时，由本机后端弹出系统目录选择器并返回绝对路径；前端显示所选文件夹名称和路径，用户确认后才调用既有项目登记接口。取消选择时恢复可操作状态且不登记项目，选择器不可用或打开失败时显示可执行的错误提示。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-FRONTEND-PROJECT-OPEN-002"
      ],
      "evidence_strategy": "automated",
      "id": "AC-FRONTEND-PROJECT-OPEN-002",
      "kind": "acceptance",
      "statement": "自动化测试覆盖选择成功、取消、选择器异常、路径不提前写入项目数据库，以及当前项目顶部显示 name 而非 path；后端为开始、成功、取消和失败记录不含绝对路径的结构化日志。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-FRONTEND-PROJECT-GATES-001"
      ],
      "evidence_strategy": "automated",
      "id": "REQ-FRONTEND-LAST-SESSION-001",
      "kind": "requirement",
      "statement": "用户选择项目且会话列表加载完成后，前端按项目恢复最后打开的有效会话；无记录或记录失效时回退到该项目按 updated_at 倒序的第一会话，列表为空时保持空会话，不得跨项目串用会话 ID。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-FRONTEND-LAST-SESSION-001"
      ],
      "evidence_strategy": "automated",
      "id": "OPS-FRONTEND-SESSION-LOG-001",
      "kind": "requirement",
      "statement": "最后会话偏好使用前端 localStorage 按项目保存；选择历史会话或创建新会话后立即更新。存储读写失败不得阻断业务，并记录不含项目路径、消息正文或凭据的结构化日志。",
      "status": "pending"
    }
  ],
  "project": {
    "boundaries": [
      "项目、会话、消息和 Turn 的权威业务数据继续由后端 SQLite 持久化。",
      "前端只保存每个项目最后打开的会话 ID，不自动恢复最近项目，不自动启动扫描。",
      "浏览器不负责解析本地绝对路径；目录选择由同机后端调用系统选择器完成，前端只在用户确认后登记项目。",
      "不修改目录校验、扫描状态、地图协议、Turn 协议和无关页面样式。"
    ],
    "commands": [
      "npm --prefix frontend test -- --run src/hooks/__tests__/useProjectRuntime.test.tsx src/layout/__tests__/ProjectAppShell.test.tsx src/components/__tests__/WorkspaceSwitcher.test.tsx src/components/__tests__/WorkspaceSwitcher.display.test.tsx src/lib/__tests__/workspaceDirectoryPicker.test.ts",
      ".venv/Scripts/python.exe -m pytest backend/tests/features/projects/test_directory_picker_api.py -q",
      "npm --prefix frontend run typecheck"
    ],
    "definition_of_done": [
      "无项目状态、项目选择后的逐级门禁和提示具有自动化测试证据。",
      "系统目录选择成功、取消、异常、确认后登记和项目名称展示具有自动化测试证据，且结构化日志不包含绝对路径。",
      "最后会话恢复、失效回退、空列表、跨项目隔离和存储失败具有自动化测试证据。",
      "前端总体设计文档与实际代码行为一致。"
    ],
    "name": "Bridle 前端项目选择与最后会话恢复",
    "purpose": "明确应用启动、项目选择、手动扫描、会话恢复和 Turn 输入之间的完整前端业务链路。"
  },
  "requirements_baseline_hash": "7c323b177c05a2599e7dbb61aaa17fecee60a90237182776ffa518be8ec0d807",
  "schema_version": 1
}
```

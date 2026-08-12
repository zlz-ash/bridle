---
title: "scan-ai-map-dialog.json source"
type: "reference"
status: "current"
source_path: ".ai-dev/project-docs/scan-ai-map-dialog.json"
source_sha256: "eb589282a0114b1423c1814e483dc195108ac583e711bf5d04c9911ac91ff271"
json_pointer: ""
audience: "machine"
tags: ["project-document", "json-source"]
---
# scan-ai-map-dialog.json

Exact source: `../../../references/project-docs/scan-ai-map-dialog.json`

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
      "acceptance": [
        "AC-SCAN-AI-PHASE-001"
      ],
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "REQ-SCAN-AI-PHASE-001",
      "kind": "requirement",
      "statement": "用户启动项目扫描后，任务必须先完成静态代码地图扫描，再调用现有 mapping agent 和真实 provider 进行 AI 语义分析；只有两个阶段都成功后才能标记为 completed，前端必须显示当前阶段，禁止在 AI 分析前显示扫描成功。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-SCAN-AI-PHASE-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-SCAN-AI-PHASE-001",
      "kind": "acceptance",
      "statement": "定向测试覆盖静态扫描、AI 分析、完成的顺序；同一任务只调用一次 AI；provider 失败时任务显式失败且可重试，静态地图继续可读；取消和重试不产生错误的 completed 状态。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-MAP-CANDIDATE-DECISION-001"
      ],
      "dependencies": [
        "REQ-SCAN-AI-PHASE-001"
      ],
      "evidence_strategy": "automated",
      "id": "REQ-MAP-CANDIDATE-DECISION-001",
      "kind": "requirement",
      "statement": "AI 分析结果复用现有模块候选、接口候选、语义标注和仲裁协议；前端展示候选名称、解释、置信度和证据，用户可以确认或拒绝模块候选与接口候选，并可以接受、拒绝或转人工处理待仲裁项。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-MAP-CANDIDATE-DECISION-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-MAP-CANDIDATE-DECISION-001",
      "kind": "acceptance",
      "statement": "定向 API 与组件测试证明模块/接口候选可确认和拒绝，仲裁项可解析，操作成功后候选列表、仲裁数量与聊天就绪状态立即刷新；低置信度结果不得自动冒充人工确认。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-SEMANTIC-MAP-VISIBILITY-001"
      ],
      "dependencies": [
        "REQ-SCAN-AI-PHASE-001"
      ],
      "evidence_strategy": "automated",
      "id": "REQ-SEMANTIC-MAP-VISIBILITY-001",
      "kind": "requirement",
      "statement": "静态扫描生成实体后，语义地图必须可选择、可见且文字和连线可读；扫描完成且计划地图为空时默认展示语义地图；适应画布必须根据实际节点边界计算，不得使用固定 zoom=1、pan=0 冒充适应。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-SEMANTIC-MAP-VISIBILITY-001"
      ],
      "evidence_strategy": "hybrid",
      "id": "AC-SEMANTIC-MAP-VISIBILITY-001",
      "kind": "acceptance",
      "statement": "组件测试和浏览器回归证明语义节点存在时地图不为空、节点文字和连线在对话层收起后可读，适应画布使用节点包围盒结果；AI 失败不清除静态地图。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-CONVERSATION-COLLAPSE-001"
      ],
      "dependencies": [
        "REQ-SEMANTIC-MAP-VISIBILITY-001"
      ],
      "evidence_strategy": "automated",
      "id": "REQ-CONVERSATION-COLLAPSE-001",
      "kind": "requirement",
      "statement": "只要已选择项目，对话框就必须可以独立收起或展开；没有会话时不得强制保持展开，收起后只展示地图；历史/收起控件不得被聊天输入的禁用容器连带禁用。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-CONVERSATION-COLLAPSE-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-CONVERSATION-COLLAPSE-001",
      "kind": "acceptance",
      "statement": "组件测试覆盖有项目无会话、扫描中、待仲裁和聊天就绪状态下的收起/展开；顶部和输入区控制不会因 chat disabled 失效，Ctrl+K 与按钮行为一致。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-LAUNCHER-SINGLE-INSTANCE-001"
      ],
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "REQ-LAUNCHER-SINGLE-INSTANCE-001",
      "kind": "requirement",
      "statement": "一键启动器必须在启动后端、前端或浏览器前识别同一项目仍在运行的 launcher 会话；重复调用不得再次打开网页或启动第二组服务，并记录可诊断的 duplicate_launch_blocked 事件和明确使用提示。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-LAUNCHER-SINGLE-INSTANCE-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-LAUNCHER-SINGLE-INSTANCE-001",
      "kind": "acceptance",
      "statement": "定向启动器测试覆盖活动会话存在、状态文件陈旧、launcher PID 不存在和正常首次启动；活动会话存在时 browser_started、backend_started、frontend_started 均不得再次出现。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-SCAN-AI-PHASE-001",
        "REQ-MAP-CANDIDATE-DECISION-001"
      ],
      "evidence_strategy": "automated",
      "id": "OPS-SCAN-AI-LOG-001",
      "kind": "requirement",
      "statement": "扫描协调器复用现有 LoggingFacade，以同一 task_id/project_id 记录扫描开始、静态阶段完成、AI 阶段开始、候选结果摘要、完成、失败、重试和取消；不得新增日志框架。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-SCAN-AI-PHASE-001",
        "REQ-MAP-CANDIDATE-DECISION-001",
        "REQ-CONVERSATION-COLLAPSE-001"
      ],
      "evidence_strategy": "hybrid",
      "id": "AC-SCAN-USAGE-CLARITY-001",
      "kind": "acceptance",
      "statement": "用户无需阅读开发文档即可通过阶段名称、按钮名称、状态提示和错误提示理解如何启动扫描、等待 AI 分析、确认或拒绝候选、重试失败，以及收起或展开对话框查看地图。",
      "status": "pending"
    }
  ],
  "project": {
    "boundaries": [
      "复用现有 mapping agent、provider、MappingProposalSchema、propose_semantic_annotation、候选和仲裁 API，不建立第二套 AI 协议。",
      "AI 失败时保留静态扫描生成的语义地图；不改变无关项目、会话、Turn 或执行代理协议。",
      "安全仅保持开发流水线强制最低线；不增加隐私和无障碍专项工作，但普通界面的使用方法必须明确。",
      "自动启动修复限定在已证实缺少单实例保护的一键启动器，不扩展到操作系统计划任务或部署体系。",
      "保留现有取消、重试、项目切换和已保存候选状态；不回退或覆盖工作区已有未提交改动。",
      "只运行本批次直接相关的测试文件或测试选择器，不运行全量测试、全量 lint 或全量 build。"
    ],
    "commands": [
      ".venv/Scripts/python.exe -m pytest backend/tests/features/projects/test_map_scan_jobs.py backend/tests/features/project_map/test_map_agent_activation.py backend/tests/features/project_map/test_semantic_module_candidates.py backend/tests/architecture/test_one_click_launcher.py -q -p no:cacheprovider --basetemp .ai-dev-runtime/pytest/scan-ai-map-dialog",
      "npm --prefix frontend test -- --run src/hooks/__tests__/useProjectScanJob.test.tsx src/layout/__tests__/ProjectAppShell.test.tsx"
    ],
    "definition_of_done": [
      "扫描状态真实反映静态扫描、AI 分析和完成顺序，失败、取消与重试具有定向自动化证据。",
      "模块/接口候选和仲裁项可由用户操作，状态刷新与聊天门禁具有定向自动化证据。",
      "语义地图可见、可读、可适应画布，对话框在无会话时也可收起，使用提示清晰。",
      "重复启动器调用不会再次打开网页或启动第二组服务，首次启动与陈旧状态仍可恢复。",
      "扫描与启动器日志覆盖开始、阶段、成功、失败、重试、取消和重复启动阻断。",
      "只执行插件选择出的定向测试与浏览器回归，没有全量测试、全量 lint 或全量构建。"
    ],
    "name": "Bridle 项目扫描 AI 分析、语义地图与对话层修复",
    "purpose": "恢复项目扫描从静态地图到 AI 候选分析、人工确认和地图查看的完整业务链，并阻止重复启动器调用反复打开网页。"
  },
  "requirements_baseline_hash": "7c323b177c05a2599e7dbb61aaa17fecee60a90237182776ffa518be8ec0d807",
  "schema_version": 1
}
```

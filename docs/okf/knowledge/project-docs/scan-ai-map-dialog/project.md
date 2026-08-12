---
title: "Bridle 项目扫描 AI 分析、语义地图与对话层修复"
type: "concept"
status: "current"
source_path: ".ai-dev/project-docs/scan-ai-map-dialog.json"
source_sha256: "eb589282a0114b1423c1814e483dc195108ac583e711bf5d04c9911ac91ff271"
json_pointer: "/project"
audience: "machine"
tags: ["project", "project-document"]
---
# Bridle 项目扫描 AI 分析、语义地图与对话层修复

## boundaries

[
  "复用现有 mapping agent、provider、MappingProposalSchema、propose_semantic_annotation、候选和仲裁 API，不建立第二套 AI 协议。",
  "AI 失败时保留静态扫描生成的语义地图；不改变无关项目、会话、Turn 或执行代理协议。",
  "安全仅保持开发流水线强制最低线；不增加隐私和无障碍专项工作，但普通界面的使用方法必须明确。",
  "自动启动修复限定在已证实缺少单实例保护的一键启动器，不扩展到操作系统计划任务或部署体系。",
  "保留现有取消、重试、项目切换和已保存候选状态；不回退或覆盖工作区已有未提交改动。",
  "只运行本批次直接相关的测试文件或测试选择器，不运行全量测试、全量 lint 或全量 build。"
]

## commands

[
  ".venv/Scripts/python.exe -m pytest backend/tests/features/projects/test_map_scan_jobs.py backend/tests/features/project_map/test_map_agent_activation.py backend/tests/features/project_map/test_semantic_module_candidates.py backend/tests/architecture/test_one_click_launcher.py -q -p no:cacheprovider --basetemp .ai-dev-runtime/pytest/scan-ai-map-dialog",
  "npm --prefix frontend test -- --run src/hooks/__tests__/useProjectScanJob.test.tsx src/layout/__tests__/ProjectAppShell.test.tsx"
]

## definition_of_done

[
  "扫描状态真实反映静态扫描、AI 分析和完成顺序，失败、取消与重试具有定向自动化证据。",
  "模块/接口候选和仲裁项可由用户操作，状态刷新与聊天门禁具有定向自动化证据。",
  "语义地图可见、可读、可适应画布，对话框在无会话时也可收起，使用提示清晰。",
  "重复启动器调用不会再次打开网页或启动第二组服务，首次启动与陈旧状态仍可恢复。",
  "扫描与启动器日志覆盖开始、阶段、成功、失败、重试、取消和重复启动阻断。",
  "只执行插件选择出的定向测试与浏览器回归，没有全量测试、全量 lint 或全量构建。"
]

## name

Bridle 项目扫描 AI 分析、语义地图与对话层修复

## purpose

恢复项目扫描从静态地图到 AI 候选分析、人工确认和地图查看的完整业务链，并阻止重复启动器调用反复打开网页。

---
title: "Bridle 前端项目选择与最后会话恢复"
type: "concept"
status: "current"
source_path: ".ai-dev/project-docs/frontend-project-flow.json"
source_sha256: "6f35834dd85b2baf100a06b143f467d0ecadcd3e2160a3b0c1529a46f2b48077"
json_pointer: "/project"
audience: "machine"
tags: ["project", "project-document"]
---
# Bridle 前端项目选择与最后会话恢复

## boundaries

[
  "项目、会话、消息和 Turn 的权威业务数据继续由后端 SQLite 持久化。",
  "前端只保存每个项目最后打开的会话 ID，不自动恢复最近项目，不自动启动扫描。",
  "浏览器不负责解析本地绝对路径；目录选择由同机后端调用系统选择器完成，前端只在用户确认后登记项目。",
  "不修改目录校验、扫描状态、地图协议、Turn 协议和无关页面样式。"
]

## commands

[
  "npm --prefix frontend test -- --run src/hooks/__tests__/useProjectRuntime.test.tsx src/layout/__tests__/ProjectAppShell.test.tsx src/components/__tests__/WorkspaceSwitcher.test.tsx src/components/__tests__/WorkspaceSwitcher.display.test.tsx src/lib/__tests__/workspaceDirectoryPicker.test.ts",
  ".venv/Scripts/python.exe -m pytest backend/tests/features/projects/test_directory_picker_api.py -q",
  "npm --prefix frontend run typecheck"
]

## definition_of_done

[
  "无项目状态、项目选择后的逐级门禁和提示具有自动化测试证据。",
  "系统目录选择成功、取消、异常、确认后登记和项目名称展示具有自动化测试证据，且结构化日志不包含绝对路径。",
  "最后会话恢复、失效回退、空列表、跨项目隔离和存储失败具有自动化测试证据。",
  "前端总体设计文档与实际代码行为一致。"
]

## name

Bridle 前端项目选择与最后会话恢复

## purpose

明确应用启动、项目选择、手动扫描、会话恢复和 Turn 输入之间的完整前端业务链路。

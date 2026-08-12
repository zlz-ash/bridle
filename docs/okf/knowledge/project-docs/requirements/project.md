---
title: "Bridle 真实 API 就绪整改"
type: "concept"
status: "current"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/project"
audience: "machine"
tags: ["project", "project-document"]
---
# Bridle 真实 API 就绪整改

## boundaries

[
  "范围固定为审计的 8 个阶段、8 个 P0、14 个 P1 和 4 个 P2；逐批通过门禁，不顺手扩展审计外能力。",
  "保留通用 OpenAI-compatible Provider 层，但 provider、base URL、model 和认证必须显式配置；缺失、unknown、stub 或隐式 DeepSeek 回落全部 fail closed。",
  "删除生产 Fake/Stub、容器 dry-run、静默 fallback、旧 API、旧 schema、旧配置、旧当前文档和双轨兼容代码；历史目录只保留审计证据。",
  "禁用并删除半成品 DeepSeek strict 实现和配置；本轮只支持普通 function calling，未来 strict 必须作为新需求重新确认。",
  "模型/工具业务循环不设置固定 max_rounds 或 max_tool_calls；允许有限 transport retry、wall-time、资源和真实无进展终止。",
  "Langfuse 只允许显式 off 或 local_langfuse，不连接公共云 host、不静默降级为成功；生产观测失败写 D 盘 durable outbox 并报告 degraded。",
  "新项目扫描由用户在 UI 明确触发，open 本身不自动扫描；扫描任务必须持久、可查询、可取消、可重试和可恢复。",
  "Codex 不运行任何付费 DeepSeek 请求；付费 live 链路保持 Unverified，只有 ash 未来另行授权后才可执行。",
  "所有新增或修改流程复用现有结构化日志入口，关联 trace-id、turn-id、attempt-id 和 request-id，记录开始、状态转换、重试、恢复、失败与结束且不记录凭据。",
  "持久证据写 .ai-dev，瞬时运行数据只写 D 盘 .ai-dev-runtime；保留 ash 的既有工作树改动，不覆盖或清理无关文件。"
]

## commands

[
  ".\\.venv\\Scripts\\python.exe -m pytest backend\\tests\\agent\\providers backend\\tests\\agent\\container -q --basetemp .ai-dev-runtime\\pytest-real-api-b01",
  ".\\.venv\\Scripts\\python.exe -m pytest backend\\tests\\agent\\providers backend\\tests\\features\\sessions -q --basetemp .ai-dev-runtime\\pytest-real-api-b02",
  ".\\.venv\\Scripts\\python.exe -m pytest backend\\tests\\agent\\tools backend\\tests\\agent\\providers backend\\tests\\agent\\runtime -q --basetemp .ai-dev-runtime\\pytest-real-api-b03",
  ".\\.venv\\Scripts\\python.exe -m pytest backend\\tests\\agent\\runtime backend\\tests\\features\\sessions -q --basetemp .ai-dev-runtime\\pytest-real-api-b04",
  ".\\.venv\\Scripts\\python.exe -m pytest backend\\tests\\observability -q --basetemp .ai-dev-runtime\\pytest-real-api-b06",
  "npm test -- --run",
  "npm run build"
]

## definition_of_done

[
  "8 个批次全部具备真实 RED、最小 GREEN、定向回归、独立 Spec/Test Review、Quality Review、CI 审计和合同绑定证据。",
  "生产调用图中不再存在 Fake/Stub/dry-run/silent fallback/旧 API/strict 半成品；缺少真实依赖时返回稳定 typed error。",
  "异步 Turn、真实 Child、本地 Langfuse、用户触发扫描和 Linux 容器链具备幂等、取消、恢复、日志和持久状态证明。",
  "当前代码、配置和文档只描述新契约；.ai-dev 可枚举、可 diff、无密钥且运行测试只改变 .ai-dev-runtime。",
  "受控 live suite 已实现并具备预算/脱敏门禁；在 ash 未另行授权付费请求时，真实付费结果明确标记 Unverified。"
]

## name

Bridle 真实 API 就绪整改

## purpose

按 2026-07-20 真实 API 就绪审计完成全部 26 项整改，使 open→scan→chat→tool→child→result→local trace 主链在失败、取消、重启和恢复场景下都返回真实、持久、可解释的状态。

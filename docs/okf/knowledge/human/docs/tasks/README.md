---
title: "任务与流水线约定"
type: "reference"
status: "current"
source_path: "docs/tasks/README.md"
source_sha256: "dbcdc02b09f5071d5da913c09a6e7aac78e270dbcf81e1b12a5488ab9d300f8d"
audience: "human"
tags: ["project-document", "human-readable"]
---
# 任务与流水线约定

<!-- DOC_KIND: index -->
<!-- DOC_ROLE: canonical -->
<!-- PRIMARY_SOURCES: AGENTS.md, .ai-dev/README.md, docs/reference/guides/testing-strategy.md -->

> **最后更新：** 2026-07-19

Bridle 当前没有配置 Linear、GitHub Project 或其他外部任务系统。任务计划、项目文档、代码、测试和 `.ai-dev` 证据共同构成本地可审计流程。

## 事实归属

| 内容 | 位置 | 规则 |
|---|---|---|
| 活动计划 | 根目录 `plan.md`，仅在确有未完成工作时存在 | 必须写原因、范围、保留语义、完成标准、测试和验证命令。 |
| 当前需求/架构/状态 | `docs/project/` | 记录当前事实；不能把计划描述成已实现。 |
| ADR 与测试指南 | `docs/reference/` | 记录稳定决策和可复用流程。 |
| 结构化事实与证据 | `.ai-dev/` | 长期事实全部纳入 Git；禁止密钥、完整对话和伪造历史，瞬时锁文件除外。 |
| 本机临时流水线 | `.ai-dev-runtime/` | 不进入 Git，不能作为远程可复查事实源。 |

当前 `.ai-dev` 已存在审批、run-stage/impact-gate history、项目合同、traceability、CI 契约/证据与知识索引。它们此前被 ignore 隐藏，现在必须全部出现在 Git 变更中。不存在的旧 `docs/ln-110/context-store.json` 不能视为当前事实。

## 计划规则

- 多步骤任务先写可执行计划，每项包含真实原因、文件/模块、保留边界、完成标准、测试输入/模拟/断言和验证命令。
- 活动计划只保留未完成事项，不兼作历史完成清单。
- 一项完成后从计划删除；全部完成后删除 `plan.md`。
- 完成历史写入实现状态、相关项目文档和真实 `.ai-dev` 证据。
- 不因工作困难、预算紧张或缺少锦上添花的信息把任务标成完成或阻塞。

## 工作流状态

```text
需求/合同确认
  → 影响分析
  → 测试合同与适用的 RED
  → 最小实现
  → 目标测试与相关回归
  → 质量/安全审查
  → CI 合同与 workflow
  → 可复查证据和状态更新
```

任何阶段发现需求覆盖缺口，都返回需求/测试合同阶段；CI 配置不能替代业务测试。探索命令不能产生权威 GREEN。

## 审查与验收

- Spec/Test review：检查测试是否覆盖真实业务语义与失败路径。
- Quality review：检查实现是否最小、单一事实源、日志完整且没有旁路版本。
- Test Contract review：检查稳定 case、命令、required symbol 和证据绑定。
- CI authoring：只修改 workflow、CI 验证脚本和 `.ai-dev/ci`；若发现业务测试不足，返回实现阶段。
- 外部 GitHub/Docker、提交、推送、PR 和发布需要相应授权与实际运行记录。

## `.ai-dev` 提交检查

1. `git check-ignore` 不得匹配 `.ai-dev` 内文件。
2. `git status --short --untracked-files=all .ai-dev` 应显示所有新增/修改事实。
3. 检查运行证据体积与敏感词脱敏。
4. 不提交无意义缓存、密钥或完整对话；若某类产物不应进入版本管理，就不能生成在 `.ai-dev` 下。
5. 不创建缺失历史的占位文件冒充原始审批或验证。

---
title: "实现状态：Bridle"
type: "reference"
status: "current"
source_path: "docs/project/implementation_status.md"
source_sha256: "32d7c36e727e1d2b1582e5090502c775af929e68487e55b0462a1198b77ff915"
audience: "human"
tags: ["project-document", "human-readable"]
---
# 实现状态：Bridle

<!-- DOC_KIND: record -->
<!-- DOC_ROLE: canonical -->
<!-- PRIMARY_SOURCES: current source/configuration, docs/project/requirements.md, pipeline-commands.json, .ai-dev-runtime/local-continuation -->

> **最后更新：** 2026-08-02

## 状态语义

| 状态 | 含义 |
|---|---|
| Contract Verified | 当前源码、接口或配置已经由可复现的本地自动化测试验证；只证明测试合同覆盖的范围，不代表真实外部服务已经运行。 |
| Live Verified | 当前版本已在真实目标环境执行，并保留可复查的运行证据。 |
| Unverified | 尚缺当前版本所需的本地合同证据或真实目标环境证据；源码存在不自动提升状态。 |

当前没有任何能力达到 `Live Verified`。

本次按用户要求不发送付费模型请求、不运行远程 GitHub 流程，并跳过依赖网络的步骤；这些边界不会用模拟结果或历史记录替代。

## 当前能力矩阵

| 范围 | 状态 | 实现入口 | 当前证据与边界 |
|---|---|---|---|
| Provider 显式配置与启动失败关闭 | Contract Verified | `backend/src/bridle/agent/providers`, `backend/src/bridle/config` | B02 本地合同回归通过；兼容层保留，但旧默认启用语义已删除。 |
| 多应用隔离、日志与生命周期 | Contract Verified | `backend/src/bridle/app.py`, `backend/src/bridle/logging` | B02 本地回归覆盖应用隔离、资源关闭和安全配置摘要。 |
| 工具目录、授权与执行边界 | Contract Verified | `backend/src/bridle/agent/tools` | B03 本地合同覆盖工具发现、授权、拒绝与稳定回执。 |
| 持久化异步 Turn、查询与取消 | Contract Verified | `backend/src/bridle/features/sessions`, `backend/src/bridle/agent/runtime` | B04 本地合同覆盖 `202` 接收、持久化状态、重启恢复、取消和失败终态。 |
| Child Agent 真实运行时接线 | Contract Verified | `backend/src/bridle/agent/runtime`, `backend/src/bridle/agent/container` | B05 验证真实进程/容器边界的本地接线与失败合同；未把测试替身结果写成外部环境结论。 |
| 本地可观测性、持久 Outbox 与用户状态 UI | Contract Verified | `backend/src/bridle/observability`, `frontend/src` | B06 后端 164 项、核心可观测性 44 项、前端 25 项及类型检查通过；真实服务仍单列为未验证。 |
| Map 扫描作业、写入栅栏与用户 UI | Contract Verified | `backend/src/bridle/features/project_map`, `frontend/src` | B07 覆盖显式启动、轮询、取消、重试、重启恢复和陈旧 worker 禁写。 |
| Interface Contract 产物与旧数据单向迁移 | Contract Verified | `backend/src/bridle/features/project_map`, `frontend/src` | B08 本地合同覆盖新 API、SQLite 重建迁移、旧表删除、前端查询和展示。 |
| 平台无关容器门禁与活动槽回滚 | Contract Verified | `backend/src/bridle/agent/container`, `scripts/ci` | B07 本地合同覆盖不可变镜像、禁止隐式拉取、容器 ID 清理、UID/GID 对齐和失败回滚。 |
| 当前文档与接口合同同步 | Contract Verified | `README.md`, `docs/project`, `docs/reference` | B08 文档合同只接受持久化异步 Turn、Interface Contract 与本页三档证据语义。 |
| 临时测试数据统一写入 `.ai-dev-runtime` | Contract Verified | `backend/tests/_workspace_lifecycle.py`, `scripts/ci/candidate_worker.py` | 完整存储合同 `10 passed`；167 个旧 ACL 受限目录已在不修改 ACL 的前提下移入项目内隔离区，源位置为 0，Git 枚举无权限警告。 |
| 受控 DeepSeek 真实生成链 | Unverified | `scripts/ci/run_b08_live_api_gate.py` | 本地门禁合同可验证显式开关、预算、代理、脱敏和证据结构；按用户要求未执行付费请求。 |
| 本地 Langfuse 服务实际接收与重放 | Unverified | `deploy/langfuse`, `backend/src/bridle/observability` | 配置、Compose 和 SDK 合同已验证，但未启动真实服务或拉取镜像。 |
| Linux/Docker 真实隔离链 | Unverified | `scripts/ci/run_b07_linux_docker_gate.py` | 本地平台无关合同已验证；没有当前版本的真实 Linux/Docker 运行证据。 |
| GitHub 正式流水线与远程审批 | Unverified | `.github`, `.ai-dev/ci` | 按用户要求跳过；没有刷新或伪造既有 impact、审批与 canonical receipt。 |
| Vite 生产 bundle | Unverified | `frontend` | 定向 Vitest 与 TypeScript 检查通过；当前环境的子进程权限阻止本次 bundle 复验。 |

## 本地完成证据

| 批次 | 覆盖审计项 | 当前结论 |
|---|---|---|
| B02 | P0-03、P1-01、P1-03 | 本地继续开发完成；正式远程门禁未执行。 |
| B03 | P0-04、P1-02、P1-04、P1-14 | 本地继续开发完成；正式远程门禁未执行。 |
| B04 | P0-06、P0-08、P1-12 | 本地继续开发完成；正式远程门禁未执行。 |
| B05 | P0-05、P1-05、P1-06、P2-01 | 本地继续开发完成；正式远程门禁未执行。 |
| B06 | P0-07、P1-07 | 本地继续开发完成；真实 Langfuse 与付费 Provider 未运行。 |
| B07 | P1-10、P1-11 | 本地继续开发完成；真实 Linux/Docker 与远程门禁未运行。 |
| B08 | P1-13、P2-02、P2-03、P2-04 | 本地继续开发完成，独立复核 CLEAN；真实付费 API、Langfuse、Linux/Docker 与 GitHub 正式门禁仍按边界保持 Unverified。 |

## 状态更新规则

- 只能用上述三档状态；不得用“源码看起来存在”代替测试或真实运行证据。
- `Contract Verified` 必须能由 `pipeline-commands.json` 中的稳定命令复现，并记录通过范围和未覆盖边界。
- `Live Verified` 必须绑定当前提交、目标环境和真实运行输出；跳过、模拟、全量 skip 或只有配置检查均不成立。
- 本地、真实服务、Linux/Docker 与 GitHub 的验证范围必须分开表述。
- 已完成计划必须删除；历史结论只保留在本页和真实证据中。

---
title: "基础设施：Bridle"
type: "reference"
status: "current"
source_path: "docs/project/infrastructure.md"
source_sha256: "37579b930f54b8128709628440752d5d6dbe0b74d4f2429c464246eee3a9acb5"
audience: "human"
tags: ["project-document", "human-readable"]
---
# 基础设施：Bridle

<!-- DOC_KIND: explanation -->
<!-- DOC_ROLE: canonical -->
<!-- PRIMARY_SOURCES: .github/workflows, scripts/ci, .ai-dev/ci/contracts/map-container-test-contract.json, backend/src/bridle/cli.py -->

> **状态：** 本地开发与 CI 配置事实基线
> **最后更新：** 2026-08-04

## 运行拓扑

Bridle 当前是 local-first 单 workspace 应用，没有仓库内定义的生产服务器、域名、TLS、反向代理、Docker Compose、制品仓库或部署流水线。

| 端口 | 进程 | 边界 |
|---:|---|---|
| `8900` | FastAPI/Uvicorn | 默认 `127.0.0.1`；承载 `/api/v1`。 |
| `5173` | Vite dev server | 本地前端开发；代理 `/api` 到 8900。 |

API 没有应用级认证/授权，CLI 因此拒绝非 loopback 绑定。公开网络部署必须先增加独立的认证、授权、CORS、TLS 与威胁模型决策。

## 存储

- 应用 SQLite 位于 workspace 配置边界内。
- 每项目运行状态位于项目 `.bridle/mail.db`、`.bridle/change_outbox.db` 和 `.bridle/plan.db`。
- `.ai-dev/` 是受 Git 管理的开发事实/证据目录；`.ai-dev-runtime/` 是被忽略的本机临时目录。
- 当前没有正式备份、恢复或通用数据库迁移流水线。

## 容器资产

| 资产 | 用途 |
|---|---|
| `backend/src/bridle/agent/container/agent.Dockerfile` | Agent 候选容器镜像。 |
| `scripts/ci/protected/agent.Dockerfile` | 受信 CI Agent 镜像。 |
| `scripts/ci/protected/worker.Dockerfile` | 受信 CI worker 镜像。 |

这些 Dockerfile 是执行/验证资产，不代表已部署服务。

## GitHub Actions

| Workflow | 状态 | 责任 |
|---|---|---|
| `agent-runtime-authorization.yml` | 已配置 | Runtime 授权、Gateway 与 project-mapper 相关 pytest，并上传 `.ai-dev-runtime/ci/runs` 运行产物。 |
| `project-map.yml` | 已配置 | 安装后端/前端依赖，验证 CI 契约，然后执行 Map 后端套件与 5 个前端同步文件。 |
| `container-contract.yml` | 已配置 | 执行平台无关的容器合同测试。 |
| `container-docker-linux.yml` | 已配置 | 在 Linux/Docker 环境执行 trusted/candidate 隔离、镜像身份和 evidence 链。 |

“已配置”只证明 workflow 文件和输入存在，不等于本次变更已在 GitHub Actions 运行通过。Map 与容器合同使用 [`.ai-dev/ci/contracts/map-container-test-contract.json`](../../.ai-dev/ci/contracts/map-container-test-contract.json)；验证器会写入阶段、argv、cwd、耗时、退出码、缺失/重复测试符号和有界脱敏诊断。

## 主机与网络要求

| 能力 | 要求 |
|---|---|
| 后端 | Python 3.12+ |
| 前端 | 与 Vite 5 兼容的 Node.js/npm；CI 使用 Node 20 |
| 平台无关门禁 | Windows/Linux 均可运行的 Python/Node 测试环境 |
| trusted Docker 门禁 | Linux runner + Docker daemon |
| GPU | 不需要 |

当前工作区位于 D 盘；下载、缓存、测试临时目录与持久化不得改写到 C 盘。需要网络下载或终端外连时使用 `127.0.0.1:7890` 代理。

## 维护验证

- workflow 增删、重命名或路径过滤变化时同步本页、运行手册和实现状态。
- 用契约测试验证模块门禁：`python -m pytest .ai-dev/ci/tests/test_verify_module_ci_gates.py -q`。
- 真实 Docker 结论只能来自 Linux/Docker workflow；普通 pytest 不能替代。
- 当前没有生产部署、重启、回滚或远程运维命令，文档不得补猜。

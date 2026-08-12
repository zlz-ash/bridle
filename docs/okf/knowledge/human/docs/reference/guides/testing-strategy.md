---
title: "测试策略"
type: "reference"
status: "current"
source_path: "docs/reference/guides/testing-strategy.md"
source_sha256: "1bb9c3c6deffe4b15999c0c1e5f385a661aa5a882c0c26588420a770c1679ddf"
audience: "human"
tags: ["project-document", "human-readable"]
---
# 测试策略

<!-- DOC_KIND: how-to -->
<!-- DOC_ROLE: canonical -->
<!-- PRIMARY_SOURCES: backend/pyproject.toml, frontend/package.json, backend/tests, frontend/src/**/__tests__, .ai-dev/ci/contracts/map-container-test-contract.json, .github/workflows -->

> **最后更新：** 2026-08-04

## 目标

Bridle 使用风险驱动测试。测试不仅要“没有报错”，还要证明最终业务契约、状态、错误码、日志、持久化字段和隔离边界；安全与并发场景必须 fail-closed。

## 测试层次

| 层次 | 位置 | 责任 |
|---|---|---|
| 后端单元/合同 | `backend/tests` | API、CLI、Runtime、Mail、Outbox、Map、容器合同与日志。 |
| 前端行为 | `frontend/src/**/__tests__` | hooks、状态同步、重试、取消、缓存与组件行为。 |
| 平台无关模块门禁 | `.ai-dev/ci/contracts/map-container-test-contract.json` | 冻结 Map 与容器合同命令和必测 symbol。 |
| Linux/Docker trusted gate | `container-docker-linux.yml`, `scripts/ci` | 镜像/daemon/candidate/observer/evidence 的真实绑定。 |

`backend/pyproject.toml` 的 `testpaths` 是 `tests`，因此后端测试位于 `backend/tests`，不是 `backend/src/bridle`。

## 模块门禁合同

当前合同包含：

| Case | 命令范围 | 失败条件 |
|---|---|---|
| `CASE-MAP-BACKEND-SUITE` | `backend/tests/features/project_map` | pytest 非零、超时、必测 symbol 缺失或重复。 |
| `CASE-MAP-FRONTEND-SYNC` | 5 个地图同步 Vitest 文件 | Vitest 非零、超时、必测标题缺失或重复。 |
| `CASE-CONT-CONTRACT-SUITE` | 4 个平台无关容器合同文件 | pytest 非零、超时、必测 symbol 缺失或重复。 |

验证器禁止 shell pipe、重定向、command substitution、`&&/||` 和越界 `cd`，避免合同命令绕过 argv/cwd 审计。每个 case 输出 stage、argv、cwd、时间、duration、exit code、状态、缺失/重复 symbol 和有界脱敏 diagnostics。

## 执行命令

```powershell
python -m pytest .ai-dev/ci/tests/test_verify_module_ci_gates.py -q
python scripts/verify_module_ci_gates.py --contract .ai-dev/ci/contracts/map-container-test-contract.json --gate map
python scripts/verify_module_ci_gates.py --contract .ai-dev/ci/contracts/map-container-test-contract.json --gate container-contract
```

完整后端、前端和 lint：

```powershell
Set-Location backend
python -m pytest
ruff check src tests

Set-Location ../frontend
npm test -- --run
npm run build
```

运行前先说明预估时间。Windows 受限环境把 pytest `--basetemp` 指向 D 盘工作区；命令超过预估时检查发现范围、解释器、依赖、Docker 与子进程，不无限等待。

## RED/GREEN 与回归

- 修改既有行为时，先用测试证明目标缺口，再完成最小 GREEN；原基线应继续通过。
- 新增测试必须对准业务契约，不能只断言“函数被调用”或“未抛异常”。
- 并发、幂等、恢复、超时、安全边界和错误分类不得只测 happy path。
- 不使用立即完成的 fake 掩盖异步、租约、重启或竞态问题。
- 探索命令结果不能改变权威门禁状态；只有冻结合同中的 case 可以产生模块门禁结论。

## Evidence 与状态

- `.ai-dev` 版本管理契约与评审证据；CI 运行产物位于被忽略的 `.ai-dev-runtime/ci/runs/`。
- 证据只保存稳定 ID、哈希、状态、退出码、耗时、脱敏摘要和必要产物引用。
- `token/password/secret/authorization` 值、完整对话和未脱敏环境变量不得进入证据。
- 本地通过只能标记 Local Verified；GitHub workflow 或 Linux/Docker 状态必须由对应外部运行证明。
- 历史链接缺失时标记不可复查，不创建空 JSON 冒充证据。

## 变更检查表

1. 列出真实风险、输入、前置状态和最终断言。
2. 将测试放入正确目录，避免扩大无关模块门禁。
3. 若改变冻结 case，更新 `.ai-dev` 合同、契约测试、workflow path filter 和文档。
4. 运行最小目标测试，再运行相关回归和 lint/build。
5. 审查日志和 `.ai-dev` evidence 的体积与脱敏。
6. 只有可复查证据齐全后才提升实现状态。

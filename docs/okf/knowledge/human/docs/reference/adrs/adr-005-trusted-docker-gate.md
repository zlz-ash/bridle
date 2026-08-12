---
title: "ADR-005：受信 Docker 证据门禁"
type: "reference"
status: "current"
source_path: "docs/reference/adrs/adr-005-trusted-docker-gate.md"
source_sha256: "f946a9e474fd5ccf3a84739e52dcf92426bfd863fe51e5f64862e5ac77b364c4"
audience: "human"
tags: ["project-document", "human-readable"]
---
# ADR-005：受信 Docker 证据门禁

<!-- DOC_KIND: decision -->
<!-- DOC_ROLE: canonical -->
<!-- PRIMARY_SOURCES: .github/workflows/container-docker-linux.yml, .github/workflows/container-contract.yml, scripts/ci, backend/src/bridle/agent/container, .ai-dev/ci/contracts/map-container-test-contract.json -->

**状态：** Accepted
**最后更新：** 2026-08-04

## Context

候选代码是不受信输入，不能控制受信测试、Dockerfile、镜像身份、daemon 身份或最终 evidence 判定。平台无关单元测试能快速检查合同，但不能证明真实 Linux/Docker 隔离。

## Decision

- `container-contract.yml` 先执行受评审的平台无关容器合同用例。
- `container-docker-linux.yml` 在 Linux runner 和真实 Docker daemon 上执行 trusted/candidate 分离、受保护 overlay、镜像 digest、sentinel/observer 与 evidence 验证。
- 受信输入位于 `scripts/ci/protected` 和受控测试/验证代码；候选源码不能修改或替换它们。
- 任一 identity、digest、required test、evidence link、清理结果缺失/重复/不匹配时 fail-closed。
- 证据只保存稳定身份、哈希、状态、退出码、耗时和有界脱敏诊断，不保存密钥或完整对话。

## 与其他 workflow 的关系

仓库当前共有四条 workflow：Runtime 授权、Map 模块、容器合同和 Linux/Docker trusted gate。`project-map.yml` 与本 ADR 并列存在，使用同一个版本化 CI 契约验证器，但不属于 Docker 信任判定。workflow 文件存在只表示已配置，实际 GitHub/Docker 通过状态必须由对应运行记录证明。

## Consequences

### Positive

- 候选代码不能把自报结果冒充受信证据。
- 快速合同测试与真实 Docker 安全测试分层，失败阶段清晰。
- evidence 与具体 contract/candidate/image/daemon/test observation 绑定。

### Negative

- trusted gate 需要 Linux 与 Docker，执行时间和维护成本高于普通 pytest。
- 本地 Windows 通过不能替代真实 Docker 结论。
- Docker/runner 升级可能使旧证据失效，需要重新验证。

## Verification

- 平台无关合同：运行 `.ai-dev` 契约的 `container-contract` gate。
- 真实隔离：只接受 `container-docker-linux.yml` 的实际 Linux/Docker 运行结果。
- 审查 workflow、protected assets、candidate staging 和 evidence validator 的路径边界。
- `.ai-dev-runtime/ci/runs` 中的日志与运行产物必须保持有界并完成敏感信息脱敏。

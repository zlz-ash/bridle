---
title: "运行手册：Bridle"
type: "reference"
status: "current"
source_path: "docs/project/runbook.md"
source_sha256: "0975e69a7af19ea70bd840220bf98170e649443ca69774da7b8b9d007315d7b9"
audience: "human"
tags: ["project-document", "human-readable"]
---
# 运行手册：Bridle

<!-- DOC_KIND: how-to -->
<!-- DOC_ROLE: canonical -->
<!-- PRIMARY_SOURCES: README.md, backend/pyproject.toml, frontend/package.json, backend/src/bridle/cli.py, .github/workflows, .ai-dev/ci -->

> **最后更新：** 2026-08-04

## 1. 前置条件

- Python 3.12+。
- 与 Vite 5 兼容的 Node.js/npm。
- 仅真实容器执行需要 Linux + Docker daemon。
- 工作目录、缓存、临时文件和持久化均放在 D 盘 workspace 内。
- 涉及下载或外部终端连接时使用代理 `http://127.0.0.1:7890`。

PowerShell 联网会话可设置：

```powershell
$env:HTTP_PROXY='http://127.0.0.1:7890'
$env:HTTPS_PROXY='http://127.0.0.1:7890'
```

## 2. 安装

```powershell
python -m pip install -e backend
Set-Location frontend
npm ci
```

`npm ci` 使用已提交的 lockfile 做可重复安装。首次安装会联网；运行前先说明预计时间，并把 npm/pip 缓存与临时目录设置到 D 盘。

## 3. 启动

Windows 首选一键启动：在仓库根目录双击 `启动 Bridle.cmd`。前提是第 2 节的依赖已经安装，并已按第 7 节配置必需的 provider 环境变量。

启动器根据自身位置识别当前仓库，以仓库根目录作为 workspace，依次启动后端和前端；两个健康检查通过后，使用独立配置目录打开 Chrome 应用窗口，找不到 Chrome 时改用 Edge。启动阶段不安装依赖、不调用 provider，也不需要 Docker。

端口 `8900` 或 `5173` 已被占用时，启动器会直接报错并保留原进程。关闭应用窗口后，只停止本次启动的后端和前端。完整会话状态、启动事件及两个服务的标准输出/错误日志保存在 `.ai-dev-runtime/startup/<会话编号>/`。

### 手工启动

以下命令均从仓库根目录执行。

后端：

```powershell
bridle serve --workspace (Get-Location).Path --host 127.0.0.1 --port 8900 --no-reload
```

前端（另一个会话）：

```powershell
Set-Location frontend
npm run dev
```

默认 API 是 `http://127.0.0.1:8900/api/v1`。`bridle serve` 默认自动确保 workspace 是 Git 仓库；高级用户可使用 `--no-auto-git-init`。非 loopback 地址会被拒绝，不能以排障名义改成 `0.0.0.0`。

## 4. 健康检查

```powershell
Invoke-RestMethod 'http://127.0.0.1:8900/api/v1/health'
```

失败时依次检查进程、`127.0.0.1:8900` 监听、workspace 权限、数据库初始化日志和端口占用：

```powershell
Get-NetTCPConnection -LocalPort 8900,5173 -ErrorAction SilentlyContinue
```

不要擅自终止未知进程。

## 5. 测试与构建

| 范围 | 命令 | 典型耗时 |
|---|---|---|
| 后端全量 | `cd backend; python -m pytest` | 数分钟以上，按机器与 Docker skip 情况变化 |
| 后端 lint | `cd backend; ruff check src tests` | 通常 1 分钟内 |
| 前端测试 | `cd frontend; npm test -- --run` | 通常 1–3 分钟 |
| 前端构建 | `cd frontend; npm run build` | 通常 1–3 分钟 |
| CI 契约单测 | `python -m pytest .ai-dev/ci/tests/test_verify_module_ci_gates.py -q` | 通常 30 秒内 |
| Map 门禁 | `python scripts/verify_module_ci_gates.py --contract .ai-dev/ci/contracts/map-container-test-contract.json --gate map` | 通常 2–10 分钟 |
| 容器合同门禁 | `python scripts/verify_module_ci_gates.py --contract .ai-dev/ci/contracts/map-container-test-contract.json --gate container-contract` | 通常 1–5 分钟 |

Windows 受限环境需要把 pytest `--basetemp` 指向 D 盘工作区目录。命令超过预估时先检查测试发现、解释器、依赖和外部进程；无法解决时上报，不无限等待。

## 6. 控制面 CLI

所有控制面命令从 stdin 接收一个 JSON object：

```powershell
'{"query":"gateway","limit":20}' | bridle code search --workspace 'D:\代码仓\Bridle-dev' --json
'{}' | bridle plan --workspace 'D:\代码仓\Bridle-dev' --json
'{}' | bridle agent --workspace 'D:\代码仓\Bridle-dev' --json
'{}' | bridle candidate --workspace 'D:\代码仓\Bridle-dev' --json
'{}' | bridle verify --workspace 'D:\代码仓\Bridle-dev' --json
```

`bridle code inspect/search/graph` 和 `bridle plan/agent/candidate/verify` 复用同一 `ControlService`，不复制业务逻辑。输入不是 JSON object或结果状态不是 `completed` 时返回结构化 `error_code` 并以退出码 `2` 结束。

## 7. 主要环境变量

| 变量 | 用途/默认 |
|---|---|
| `BRIDLE_WORKSPACE` | workspace 路径；reload 子进程也使用。 |
| `BRIDLE_AGENT_PROVIDER` | 必填 provider；只接受 `deepseek` 或 `openai_compatible`，缺失或不受支持时启动失败关闭。 |
| `BRIDLE_AGENT_MODEL` | 模型名。 |
| `BRIDLE_AGENT_API_KEY` | 所选 provider 的必填密钥；缺失时在客户端组装前启动失败关闭。 |
| `BRIDLE_AGENT_BASE_URL` / `BRIDLE_AGENT_BETA_BASE_URL` | provider 地址覆盖。 |
| `BRIDLE_AGENT_TIMEOUT_SECONDS` | 单次 provider 请求超时，默认 120 秒。 |
| `BRIDLE_DEEPSEEK_STRICT_TOOLS` | DeepSeek beta strict tools，默认 false。 |
| `BRIDLE_DEEPSEEK_MAX_WALL_SECONDS` | 每次 generate 整轮墙钟预算，默认 300 秒。 |
| `BRIDLE_CIRCUIT_*` | provider 熔断阈值高级参数。 |
| `BRIDLE_OBSERVABILITY_ENABLED`, `LANGFUSE_*` | 可选 Langfuse v4 观测。 |
| `BRIDLE_CONTAINER_RUNNER` | 选择已配置的真实容器运行器；不可达或缺少不可变镜像时 fail closed。 |

密钥只通过环境注入；不得写进日志、文档、提交或 `.ai-dev`。

## 8. CI 与证据

- Map：`.github/workflows/project-map.yml`。
- 平台无关容器合同：`.github/workflows/container-contract.yml`。
- Linux/Docker trusted evidence：`.github/workflows/container-docker-linux.yml`。
- Runtime 授权：`.github/workflows/agent-runtime-authorization.yml`。

`.ai-dev` 只保存受版本控制的契约与评审证据。门禁运行产物写入被忽略的 `.ai-dev-runtime/ci/runs/`；若需要固化结论，应整理成有界、脱敏的证据文件后再提交到 `.ai-dev`。

## 9. 常见故障

| 现象 | 检查 |
|---|---|
| 后端无法启动 | Python 版本、editable 安装、D 盘 workspace 权限、绑定地址、DB 日志。 |
| 前端启动失败 | 当前目录、`npm ci` 是否完成、Node/npm 版本、7890 代理。 |
| provider 超时 | 请求 timeout、整轮 wall budget、代理、base URL；不要记录 key。 |
| Map/容器合同失败 | 查看 `summary.json` 与 `events.jsonl` 的 case、退出码、缺失/重复 symbol 和脱敏 diagnostics。 |
| Docker evidence 失败 | 区分 daemon、镜像构建/digest、staging、隔离测试与 evidence 验证；普通单测不能替代。 |
| SQLite schema 问题 | 对照 [database_schema.md](database_schema.md)；没有正式迁移/恢复方案时禁止删库重建。 |

当前没有生产服务器、Compose、部署、回滚、备份或 SSH 操作手册。

---
title: "技术栈：Bridle"
type: "reference"
status: "current"
source_path: "docs/project/tech_stack.md"
source_sha256: "b82a9c49eddf25a81bfc1df4a3992ca89e49649870aa436e205286bc5ad9cc8a"
audience: "human"
tags: ["project-document", "human-readable"]
---
# 技术栈：Bridle

<!-- DOC_KIND: reference -->
<!-- DOC_ROLE: canonical -->
<!-- PRIMARY_SOURCES: backend/pyproject.toml, frontend/package.json, backend/src/bridle/cli.py -->

> **最后更新：** 2026-08-02

## 核心技术

| 层 | 技术 | 当前约束 |
|---|---|---|
| 后端运行时 | Python | `>=3.12` |
| API | FastAPI / Uvicorn | `fastapi>=0.115`, `uvicorn>=0.32` |
| Schema | Pydantic | `>=2.10` |
| CLI | Typer / Rich | `typer>=0.15`, `rich>=13.0` |
| 应用数据库 | SQLite / SQLAlchemy async / aiosqlite | `sqlalchemy>=2.0`, `aiosqlite>=0.20` |
| 数据库工具 | Alembic | 依赖 `>=1.14`，但仓库没有活动迁移配置或迁移链 |
| 事件 | sse-starlette | `>=2.1` |
| HTTP | httpx | `>=0.28` |
| 代码索引 | tree-sitter Python/TypeScript | `>=0.23` |
| 观测 | 结构化日志 / Langfuse | `langfuse>=4,<5`，外部发送可选 |
| 前端 | React / React DOM | `18.3.1` |
| 构建 | TypeScript / Vite | `5.7.2` / `5.4.11` |
| 服务端状态 | TanStack React Query | `5.62.7` |
| API 客户端 | Axios | `1.7.9` |
| 前端测试 | Vitest / Testing Library | `2.1.8` / `16.1.0` |
| 后端测试 | pytest / pytest-asyncio | `>=8.0` / `>=0.25` |

前端依赖精确版本来自 `frontend/package.json`；可重复安装使用 `frontend/package-lock.json` 与 `npm ci`。后端使用声明下界，实际解析版本由安装环境决定。

## 开发命令

| 任务 | 命令 |
|---|---|
| 安装后端 | `python -m pip install -e backend` |
| 安装前端 | `cd frontend; npm ci` |
| 启动后端 | `bridle serve --workspace <path>` |
| 后端测试 | `cd backend; python -m pytest` |
| 后端 lint | `cd backend; ruff check src tests` |
| 前端开发 | `cd frontend; npm run dev` |
| 前端构建 | `cd frontend; npm run build` |
| 前端测试 | `cd frontend; npm test -- --run` |

## CLI 命令树

| 命令 | 运行边界 |
|---|---|
| `bridle serve` | 启动 loopback-only FastAPI 服务。 |
| `bridle version` | 输出版本。 |
| `bridle obs check` | 检查 Langfuse SDK/配置与观测适配。 |
| `bridle code inspect` | 有界读取候选代码元数据。 |
| `bridle code search` | 有界搜索候选代码。 |
| `bridle code graph` | 读取有界代码图切片。 |
| `bridle plan` | 通过共享 ControlService 查询计划。 |
| `bridle agent` | 查询 Agent 工作流事件。 |
| `bridle candidate` | 查询候选提交摘要。 |
| `bridle verify` | 查询验证状态。 |

`code/plan/agent/candidate/verify` 都要求 `--workspace/-w`，从 stdin 读取 JSON object；`--json` 输出单行机器 JSON。业务结果不是 `completed` 或输入非法时退出码为 `2`。`serve` 拒绝非 loopback 时退出码为 `3`。

## 配置

| 范围 | 变量 |
|---|---|
| Workspace | `BRIDLE_WORKSPACE` |
| Agent 基础配置 | `BRIDLE_AGENT_PROVIDER`, `BRIDLE_AGENT_MODEL`, `BRIDLE_AGENT_API_KEY`, `BRIDLE_AGENT_BASE_URL`, `BRIDLE_AGENT_BETA_BASE_URL` |
| Agent 超时/工具 | `BRIDLE_AGENT_TIMEOUT_SECONDS`, `BRIDLE_DEEPSEEK_STRICT_TOOLS`, `BRIDLE_DEEPSEEK_MAX_WALL_SECONDS` |
| Provider 熔断高级参数 | `BRIDLE_CIRCUIT_NON_RETRYABLE_MAX`, `BRIDLE_CIRCUIT_RETRYABLE_MAX`, `BRIDLE_CIRCUIT_TIMEOUT_MAX`, `BRIDLE_CIRCUIT_TEST_COMMAND_MAX` |
| Observability | `BRIDLE_OBSERVABILITY_ENABLED`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` |
| Container | `BRIDLE_CONTAINER_RUNNER`；其余 `BRIDLE_*` 容器变量多为受控内部协议，缺真实后端或不可变镜像时 fail closed |
| Network | `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` |

生产 Agent provider 必须显式配置为 `deepseek` 或 `openai_compatible`；缺少 provider、类型不受支持或缺少 API key 时启动失败关闭。默认单次请求 timeout 为 120 秒，DeepSeek 整轮墙钟预算默认 300 秒。配置、日志、文档和 `.ai-dev` 均不得写入密钥值。

联网下载或终端外连使用本机 `http://127.0.0.1:7890` 代理；工作区位于 D 盘时，缓存、临时文件和持久化不能改写到 C 盘。

## 升级规则

- 前端版本升级同时验证 `npm ci`、`npm run build` 和相关 Vitest。
- 后端依赖升级运行目标测试、回归测试与 Ruff；不要把声明下界当作已安装版本。
- 引入实际 Alembic 流程前必须新增迁移配置、版本脚本、升级/回滚测试与 ADR 更新。
- 改变 FastAPI、React、SQLite、Langfuse 或 trusted container 边界时同步对应 ADR。

---
title: "API 契约：Bridle"
type: "reference"
status: "current"
source_path: "docs/project/api_spec.md"
source_sha256: "faaebab94cdc72763573c49a0851f574c700e8542ef5078a36277d0eeadd7b89"
audience: "human"
tags: ["project-document", "human-readable"]
---
# API 契约：Bridle

<!-- SCOPE: 当前 Bridle FastAPI 应用通过 /api/v1 暴露的 REST 与 SSE 契约。 -->
<!-- DOC_KIND: reference -->
<!-- DOC_ROLE: canonical -->
<!-- READ_WHEN: 需要确认 API 方法、路径、参数、状态码、错误结构或网络安全边界时阅读。 -->
<!-- PRIMARY_SOURCES: backend/src/bridle/app.py, backend/src/bridle/features/*/controller.py, backend/src/bridle/features/system/*_controller.py, backend/src/bridle/features/workspace/files_controller.py, backend/src/bridle/schemas/common.py -->

> **状态：** 当前源码事实基线
> **最后更新：** 2026-08-06

## 1. 契约元数据

| 属性 | 当前值 |
|---|---|
| 基础前缀 | `/api/v1` |
| 本地 Base URL | `http://127.0.0.1:8900/api/v1` |
| 普通传输 | HTTP + JSON |
| 事件传输 | Server-Sent Events（SSE） |
| 应用认证/授权 | 未实现 |
| 默认网络边界 | `bridle serve` 只允许 loopback 地址 |

没有应用认证不代表可以公开 API。当前安全前提是 `127.0.0.1`、`::1` 或 `localhost`；非回环绑定会被 CLI 拒绝。

## 2. 路径清单

### 2.1 Health、Workspace 与 Events

| Method | Path | 主要参数 | 用途 |
|---|---|---|---|
| `GET` | `/api/v1/health` | — | 查询数据库、运行时间等健康状态。 |
| `GET` | `/api/v1/workspace/files` | query: `path` | 读取 workspace 内一个文本文件。 |
| `GET` | `/api/v1/workspace/overview` | — | 查询工作区概要。 |
| `GET` | `/api/v1/events` | query: `types`；header: `Last-Event-ID` | 建立 SSE 订阅；keepalive 为 15 秒。 |

SSE 事件使用递增 `id`、事件 `type` 和 JSON `data`。`types` 是逗号分隔的事件类型过滤器；无法解析的 `Last-Event-ID` 会按无游标处理。

### 2.2 Projects

| Method | Path | 请求 | 用途 |
|---|---|---|---|
| `GET` | `/api/v1/projects` | — | 列举已登记项目。 |
| `POST` | `/api/v1/projects/pick-directory` | 空 JSON 对象 | 在后端所在机器打开系统目录选择框；返回 `picked + name + path` 或 `cancelled`，不登记项目。 |
| `POST` | `/api/v1/projects/open` | `ProjectOpenSchema` | 打开或登记项目。 |
| `POST` | `/api/v1/projects/{project_id}/rescan` | — | 重新扫描指定项目。 |

`POST /api/v1/projects/pick-directory` 是用户控制时长的本机系统交互。前端调用该接口时不得沿用普通请求的 15 秒超时，必须等待用户选中目录、主动取消，或后端明确返回失败；该例外不改变其他 API 的默认超时。

### 2.3 Sessions

| Method | Path | 请求 | 成功状态 | 用途 |
|---|---|---|---:|---|
| `POST` | `/api/v1/sessions` | `ProjectSessionCreateSchema` | `201` | 创建项目会话。 |
| `GET` | `/api/v1/sessions` | query: `project_id` 可选 | `200` | 查询全部或指定项目的会话。 |
| `POST` | `/api/v1/sessions/{session_id}/role` | `SessionRoleChangeSchema` | `200` | 更新会话角色。 |
| `POST` | `/api/v1/sessions/{session_id}/messages` | `ProjectMessageCreateSchema` | `201` | 写入会话消息。 |
| `POST` | `/api/v1/sessions/{session_id}/turns` | `ProjectTurnCreateSchema` | `202` | 将用户消息与持久 Turn 原子入队，由后台 Runtime 执行。 |
| `POST` | `/api/v1/sessions/{session_id}/close` | — | `200` | 关闭会话、销毁其 Runtime，并保留历史。 |
| `GET` | `/api/v1/sessions/{session_id}/messages` | — | `200` | 查询按时间排序的消息历史。 |
| `GET` | `/api/v1/sessions/{session_id}/capabilities` | — | `200` | 查询当前角色与 fail-closed 工具 manifest。 |
| `GET` | `/api/v1/sessions/{session_id}/turns` | — | `200` | 查询会话的持久 Turn 历史。 |
| `GET` | `/api/v1/turns/{turn_id}` | — | `200` | 查询一个 Turn 的权威状态、错误与结果引用。 |
| `POST` | `/api/v1/turns/{turn_id}/cancel` | — | `200` | 幂等请求取消，并返回持久化后的权威状态。 |

### 2.4 Project Map

以下路径均位于 `/api/v1/projects/{project_id}/map`：

| Method | Suffix | 主要参数或请求 | 用途 |
|---|---|---|---|
| `PATCH` | 根路径 | `PlanPatchSchema` | 修改当前计划地图。 |
| `GET` | `/overview` | — | 查询根节点、计数、扫描状态与水位。 |
| `GET` | `/children` | `parent_id`, `cursor`, `limit=1..200` | 分页读取一个层级。 |
| `GET` | `/nodes/{node_id}` | — | 读取指定节点。 |
| `GET` | `/search` | `query`, `cursor`, `limit=1..200` | 搜索节点。 |
| `GET` | `/subgraph/{node_id}` | `depth=0..5`, `limit=1..200` | 读取有界子图。 |
| `GET` | `/changes` | `after_seq>=0`, `limit=1..200` | 读取增量事件。 |
| `GET` | `/path-slice` | `path` | 读取一个文件路径的实体、关系与盲点。 |
| `GET` | `/code-relations` | `cursor`, `limit=1..200`, `kind` | 分页读取代码关系。 |
| `GET` | `/semantic-annotations` | `cursor`, `limit=1..200` | 分页读取语义标注。 |
| `GET` | `/code-entities` | `cursor`, `limit=1..200`, `kind` | 分页读取代码实体。 |
| `GET` | `/blind-spots` | `status`, `limit=1..200` | 查询地图盲点。 |
| `GET` | `/boundaries` | `limit=1..50` | 查询目录边界冲突。 |
| `POST` | `/semantic-map/refresh` | — | 从结构证据刷新语义候选。 |
| `GET` | `/module-candidates` | `status`, `include_files` | 查询模块候选。 |
| `POST` | `/module-candidates/{candidate_id}/status` | `ModuleCandidateStatusSchema` | 确认或拒绝模块候选。 |
| `GET` | `/module-interface-candidates` | `status` | 查询接口候选和 contract 元数据。 |
| `POST` | `/module-interface-candidates/{candidate_id}/status` | `InterfaceCandidateStatusSchema` | 确认或拒绝接口候选。 |
| `GET` | `/interface-contracts` | `status` | 查询生成的只读 interface contract 产物。 |
| `GET` | `/arbitration` | — | 查询待人工处理的语义异议。 |
| `POST` | `/arbitration/{objection_id}/resolve` | `ArbitrationResolveSchema` | 处理一条异议并重算地图 readiness。 |
| `POST` | `/execution-refresh` | `ExecutionRefreshSchema` | 根据执行结果增量刷新地图。 |

Agent 内部工具 `read_project_map` 复用上述项目内 SQLite 数据，但不是 HTTP 路由。它的请求必须包含：

- `layer`: 必填枚举，且只能是 `plan`、`semantic`、`code`。
- `mode`: `overview`、`node`、`search`；`plan` 额外允许 `children`、`subgraph`、`execution`。
- `node_id`: `node` 和 `subgraph` 必填；`query`: `search` 必填；`wait_id`: `execution` 必填；空白值在执行前拒绝。
- `cursor`、`limit`、`depth`: 按 `mode` 使用并保持服务端边界；单页最多 200 项。

`search` 只搜索所选层：`plan` 搜索计划节点；`semantic` 搜索 `module_candidates`、`semantic_module_members`、`module_edges` 及补充 `semantic_annotations`；`code` 搜索代码实体。semantic 的 `overview/search` 以 `module → edge → annotation` 复合游标统一分页，`limit` 约束三类结果总数；semantic 的模块 `node` 以 `member → file → incident edge` 详情游标分页，同样由 `limit` 约束总数。三层响应不得混入其他层计数或实体。缺失或非法 `layer`、模式必填参数、不支持的层级与模式组合必须在执行前拒绝，不能自动查询其他层。

## 3. 统一错误结构

业务错误、请求校验错误和未处理异常都返回 JSON：

```json
{
  "code": "validation_error",
  "message": "Request validation failed",
  "details": {},
  "resource": "optional-resource"
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `code` | string | 稳定错误码。 |
| `message` | string | 有界、可理解的错误消息。 |
| `details` | object，可选 | 结构化诊断；请求校验错误包含 `loc/msg/type`。 |
| `resource` | string，可选 | 出错资源。 |

当前异常映射包括 `400`、`403`、`404`、`409`、`413`、`415`、`422`、`502`、`504`；未处理异常返回 `500/internal_error`。调用方应以 HTTP 状态和 `code` 为契约，不依赖 Python 异常类型。

## 4. 维护规则

- 增删路由、状态码、query/path 参数、Pydantic schema 或错误映射时同步本文。
- 路由事实以控制器和 `create_app()` 注册结果为准，不能使用缺失的历史 Context Store 覆盖当前源码。
- 文档不得记录 `.env` 值、API key、完整对话或未脱敏错误内容。
- 可用 `create_app().openapi()` 和 API 测试验证普通 HTTP 契约；SSE keepalive 与重连语义还需对照 `events_controller.py`。

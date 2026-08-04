# Bridle 真实 API 接入可达性审计

> 审计日期：2026-07-20
> 审计分支（历史基线）：`master`
> 审计基线：`35fc24d23482a9cf6de3662a9cfb01f7340d9009`
> 审计结论：**当前不具备端到端真实 API 测试的放行条件。** 代码中仍存在会假成功、重复计费、无法启动真实 Child Agent、云端观测误上传、重启后上下文错配等路径。

## 1. 范围、原则与已确认决策

本次审计覆盖：真实模型 Provider、HTTP 传输、工具循环、Runtime/Child Agent、持久化 Turn、权限、容器、项目首次扫描、前端错误呈现、Langfuse、自测与项目文档。没有使用真实 API Key，也没有发起会产生费用的模型请求；因此“真实网络链路”仍需在修复后用受控 live suite 验证。

以下约束视为已经确认，不再作为待选设计：

1. Fake、Stub、Mock、dry-run 行为只能存在于测试代码；生产路径缺配置、依赖或服务时必须明确失败，不能假成功。
2. 模型/工具循环不设置固定最大轮数。阻断依据是连续多轮得到相同的语义结果，不能用轮数上限削减模型能力。
3. Child Agent 复用现有 Runtime Host、授权与 Mail 能力，真正启动 Provider；不能继续用本地 `subgraph()` 或 snapshot 冒充 Agent 执行。
4. Langfuse 只能连接本地自托管实例；任何云端 Langfuse 默认值、示例、成功测试和静默回退设计都必须从有效代码与当前设计文档删除。
5. 采用“方案 3”：会话提交改为可恢复、可查询、可取消的持久化异步 Turn；HTTP 请求只负责入队，SSE 只负责通知，数据库状态是事实源。
6. `.ai-dev/` 内所有长期事实都必须版本管理；瞬时测试、pip、数据库、Langfuse 数据只能进入被忽略的 `.ai-dev-runtime/`。
7. 旧方案应从当前生效的设计、配置和生产代码中直接删除，而不是保留两套并行说法。`.ai-dev/history/` 只作为历史证据，不得被当前文档引用为有效设计。

## 2. 结论摘要

共识别 **26 个问题：8 个 P0、14 个 P1、4 个 P2**。

| 优先级 | 数量 | 含义 |
|---|---:|---|
| P0 | 8 | 会直接导致真实测试假成功、真实链路不可达、重复/错配执行、观测外发或发布门禁失真；接入真实 Key 前必须解决。 |
| P1 | 14 | 真实测试中会造成错误不可见、权限越界、流程卡死、无法恢复或关键功能不可用；首轮端到端测试前应解决。 |
| P2 | 4 | 不一定立即阻断请求，但会持续误导模型、开发者或文档读者，并使回归审计不可靠。 |

当前最短阻断链如下：

```text
真实配置
  -> Provider 仍可能降级 Fake/Stub
  -> HTTP 无安全重试且取消不了底层阻塞请求
  -> 模型看不到 dispatch_child_agent，strict schema 也不满足官方契约
  -> 即使本地代码发起 child，也只执行 snapshot，不调用模型
  -> 同步 /converse 无幂等和持久化执行状态
  -> Langfuse 默认可指向云端且初始化/flush 失败会静默变 Noop
  -> 前端丢弃 Promise，最终只表现为“没有回复”
```

## 3. 已执行验证与可信边界

### 3.1 结构与代码审计

- CodeGraph 索引健康：394 个文件、6877 个节点、13866 条边。
- 审计了 Provider、工具 schema/registry、Runtime Host、Parent/Child 协调器、持久化 Mail、容器 runner、Langfuse adapter、项目扫描、前端发送链路和当前项目文档。
- 官方行为核对来源：
  - [DeepSeek 错误码](https://api-docs.deepseek.com/quick_start/error_codes)：500/503 建议短暂等待后重试；429 要降低请求速率。
  - [DeepSeek Function Calling](https://api-docs.deepseek.com/guides/function_calling)：strict 模式仍使用 `/beta`，对象属性必须全部进入 `required` 且递归关闭额外属性。
  - [DeepSeek 更新记录](https://api-docs.deepseek.com/updates/)与[模型/价格页](https://api-docs.deepseek.com/quick_start/pricing)：2026-07-20 的当前模型是 `deepseek-v4-flash` / `deepseek-v4-pro`；`deepseek-chat` 与 `deepseek-reasoner` 将于 2026-07-24 15:59 UTC 停止服务。
  - [Langfuse 自托管文档](https://langfuse.com/self-hosting)与[官方 Docker Compose 指南](https://langfuse.com/self-hosting/deployment/docker-compose)：当前自托管服务端文档为 v3 架构；Python SDK v4 是 SDK 版本，不能据此虚构 `langfuse:4` 服务镜像。

### 3.2 实际测试结果

1. 后端真实 API 相关聚焦套件：

   ```powershell
   .\.venv\Scripts\python.exe -m pytest backend\tests\agent\providers backend\tests\agent\runtime backend\tests\features\sessions backend\tests\observability -q --basetemp .ai-dev-runtime\audit-real-api-review-20260720-01
   ```

   结果：`17 failed, 280 passed, 5 errors`，耗时 `679.09s`。预计时间被一个已过时的 300 秒 wall watchdog 测试显著拉长。失败中既有测试契约漂移，也有 Runtime 后台任务与 SQLite 生命周期的真实缺陷，不能把 17 个失败全部等同为 17 个产品故障；但发布门禁当前确实不可用。

2. DeepSeek 工具 schema 单测：

   ```powershell
   .\.venv\Scripts\python.exe -m pytest backend\tests\agent\tools\test_deepseek_tools_schema.py -q --basetemp .ai-dev-runtime\audit-schema-20260720-02
   ```

   结果：`3 passed in 0.53s`。这些测试只检查 `additionalProperties=false` 和 `strict=true` 标志，没有验证官方 strict 递归契约、beta endpoint 或 registry/schema 集合一致性，属于“测试通过但契约仍错误”。

3. 前端：`npm test -- --run` 为 `20 files / 80 tests` 全通过；`npm run build` 在允许 esbuild 创建子进程后成功，169 个模块完成生产构建。现有测试没有覆盖发送失败呈现、异步 Turn、首次扫描和 SSE 重连。

## 4. P0：接入真实 Key 前必须解决

### P0-01 生产 Provider 会静默降级为 Fake/Stub

**原因与证据**

- [`AgentProviderFactory`](../../backend/src/bridle/agent/providers/agent_provider.py#L182) 默认模型为 `unknown`；缺 API Key、缺 context、未知 provider 等多条分支返回 [`FakeAgentProvider`](../../backend/src/bridle/agent/providers/agent_provider.py#L46)。
- [`ConfiguredStubProvider`](../../backend/src/bridle/agent/providers/agent_provider.py#L124) 位于生产包并能返回看似完整的 completed proposal；memory optimizer 也会退回 Fake。
- 这会让真实配置错误表现成“模型正常完成”，正好违反“真实使用要么成功、要么暴露问题”的约束。

**解决方案**

- 选项 A（推荐）：生产包只保留真实 Provider 和 Protocol。把 Fake/Stub 移至 `backend/tests/helpers/providers.py`；`BRIDLE_AGENT_PROVIDER`、API Key、model、base URL 任一无效时启动失败并返回稳定错误码 `provider_configuration_invalid`。
- 选项 B：保留 `offline_demo` profile，但构建为独立入口/独立包，生产入口无法选择。该方案仍增加维护面，不适合本轮真实 API 收口。

**完成标准与测试**

- `backend/src` 不再定义或导入 Fake/Stub Provider；测试只能从 `backend/tests/helpers` 引入。
- 缺 Key、未知 provider、stub 值、缺 model 均 fail closed；日志只记录配置字段名，不记录凭据。
- 新增 production profile 契约测试，并用打包内容检查证明测试 helper 未进入 wheel。

### P0-02 模型名、base URL 与代理默认值不能形成可靠真实配置

**原因与证据**

- [`AgentProviderFactory.DEFAULT_MODEL`](../../backend/src/bridle/agent/providers/agent_provider.py#L197) 是 `unknown`，真实请求会把配置错误推迟到上游 4xx。
- `openai_compatible` 在没有显式 base URL 时仍落到 DeepSeek 默认地址，provider 语义与实际目的地不一致。
- 测试仍大量使用即将停服的 `deepseek-chat`；虽然目前生产代码没有把它写成默认值，但 live suite 会在 2026-07-24 后直接失效。
- 本机真实测试需要代理 `http://127.0.0.1:7890`；把它作为跨环境的隐式生产默认值同样会在其他机器上失败。

**解决方案**

- 模型：选项 A（推荐）要求 `BRIDLE_AGENT_MODEL` 显式配置为当前可用模型；选项 B 固定发布默认 `deepseek-v4-flash`，但每次模型更新都要发版。
- Provider：若产品只支持 DeepSeek，删除 `openai_compatible`；若保留通用兼容层，则其 base URL 必须显式配置，不能回落到 DeepSeek。
- 代理：真实测试 profile 显式设置 `BRIDLE_AGENT_PROXY=http://127.0.0.1:7890`；生产 profile 不提供隐式本机代理。

**完成标准与测试**

- 启动 readiness 输出脱敏后的 provider/model/base-host/proxy-mode；空 model 或含 `unknown` 立即失败。
- live smoke 使用 v4 模型；旧模型名只允许存在于专门的迁移/拒绝测试。

### P0-03 HTTP 客户端没有安全的有限退避、限流与真实取消

**原因与证据**

- [`OpenAICompatibleClient`](../../backend/src/bridle/agent/providers/openai_client.py#L42) 每次请求新建 `urllib` opener，再通过 `asyncio.to_thread()` 包装；没有连接池、没有 429/500/503 重试、没有全局限速。
- `HTTPError` 只保留 status/body，丢弃 `Retry-After` 和 request-id 等响应头。
- asyncio 超时或取消只能停止等待，不能终止已经在线程中执行的 socket；若随后重试，可能产生仍计费的孤儿请求和重复调用。

**解决方案**

- 选项 A（推荐）：改用生命周期由 App 管理的 `httpx.AsyncClient`，配置 connect/read/write/pool timeout 和连接池；应用关闭时显式 `aclose()`。
- 选项 B：使用 `aiohttp.ClientSession`。能满足需求，但项目其余 FastAPI/Pydantic 代码与 httpx 测试生态更匹配，收益不明显。
- 重试策略：仅对明确的 429/500/503 和“尚未收到响应且可证明未写出请求”的连接类错误重试；读取 `Retry-After`（秒或 HTTP-date），否则使用带 full jitter 的指数退避。设置有限 `attempt_count` 和总重试时长，这是**传输安全边界**，不是模型/工具轮数上限。
- 429 还必须经过进程级 provider rate limiter；400/401/402/403/422 不重试。请求写出后连接断开但是否被上游处理不明时，状态必须是 `interrupted_unknown`，不得自动重放计费请求。

**完成标准与测试**

- 本地 wire-server 测试覆盖：429+Retry-After、500 后成功、503 超预算、401 不重试、取消后服务端连接终止、模糊写后断开不重放。
- 日志/Turn 状态包含 attempt、backoff、上游 status、request-id、retryable；不得包含 Authorization。

### P0-04 工具目录分裂，当前 strict schema 不满足 DeepSeek 契约

**原因与证据**

- [`build_deepseek_tools`](../../backend/src/bridle/agent/tools/deepseek_schema.py#L34) 只定义 6 个工具，默认 [`V1_TOOL_NAMES`](../../backend/src/bridle/agent/tools/deepseek_schema.py#L4) 只有 `run_command/report_blocked/web_search`。
- Registry 已注册 [`dispatch_child_agent`](../../backend/src/bridle/agent/tools/registry.py#L160) 和语义标注工具，但 schema 中没有它们；真实模型永远无法发起 child。
- strict 模式中 optional 属性没有全部进入 `required`，`patch_plan_nodes` 的 `required=[]`，嵌套 object 没有递归关闭，nullable 使用 `type: ["string", "null"]`。这不符合 DeepSeek 当前 strict 规则；同时 strict 仍要求 `/beta`。
- [`test_deepseek_tools_schema.py`](../../backend/tests/agent/tools/test_deepseek_tools_schema.py#L8) 的 3 个测试没有检查上述契约。

**解决方案**

- 公共基础（两种选项都要做）：以每个工具的 Pydantic 参数模型作为唯一目录，自动生成 provider schema、registry validator 和 UI 描述；增加“已授权 registry 工具集合 == 模型可见工具集合”的精确测试。
- 选项 A（推荐用于首轮真实 API）：删除/禁用半成品 strict 配置，使用官方普通 function calling endpoint，先打通工具链。
- 选项 B：完整实现递归 strict schema，并在启动时强制 beta base URL；用官方示例兼容性测试覆盖 object、array、nullable 和所有 required。完成前 `strict=true` 必须 fail fast。

**完成标准与测试**

- `dispatch_child_agent`、`await_child_result` 等实际可执行工具能按角色授权出现在真实请求中；未授权工具既不可见也不可执行。
- schema snapshot、registry parity、官方 strict/loose contract 测试全部通过。

### P0-05 Child Agent 复用了 Runtime 外壳，但没有启动真实模型

**原因与证据**

- [`_execute_child_work`](../../backend/src/bridle/agent/runtime/gateway.py#L1034) 只调用 `store.subgraph()` 或 `store.module_execution_snapshot()`，没有创建 Provider，也没有角色提示词和模型回合。
- 已可复用的部分包括 `AgentRuntimeHost` 的父子生命周期、[`AgentAuthorizationService`](../../backend/src/bridle/agent/runtime/authorization.py#L207)、Persistent Mail 和 [`ParentChildRuntimeCoordinator`](../../backend/src/bridle/agent/runtime/parent_child_runtime.py#L28)。问题不是 Runtime “没做”，而是 child 启动路径没有把这些能力接到真实 Provider。

**解决方案**

- 选项 A（推荐）：在现有 Host 中创建 child handle，派生窄权限 grant，构建角色专用 `AgentContext`，使用与父级相同的真实 Provider 工厂启动 child，并通过 Mail 回传结构化结果。
- 选项 B：把 child 做成独立进程/服务。隔离更强，但会重复实现 Host、授权、持久化和追踪，不适合当前收口。

**完成标准与测试**

- 删除 snapshot 冒充执行的分支；mapping/execution/review child 都能产生独立 Provider generation。
- 端到端断言 `Parent generation -> dispatch tool -> Child generation -> child tool -> durable result -> Parent generation`，并验证 child 无法越过父级授权范围。

### P0-06 同步 `/converse` 无幂等、无可恢复执行状态，重启会错配上下文

**原因与证据**

- [`converse`](../../backend/src/bridle/features/sessions/controller.py#L59) 在一个 HTTP 请求内等待完整 Agent 结果；前端超时/用户重试可能创建重复模型调用。
- [`RuntimeInputDeliveryRecord`](../../backend/src/bridle/models/agent_runtime.py#L35) 只保存 message/session/target/status/attempt，没有 node、role、candidate、Map revision、context version、idempotency key、取消和 provider request 状态。
- [`RuntimeInputResultRecord`](../../backend/src/bridle/models/agent_runtime.py#L52) 只有 assistant message/status/handled_at。启动时能重投旧输入，但 worker 的执行闭包可能由下一次新请求的 context 构建，造成旧消息使用新 node/candidate。
- 进程在 Provider 已发出请求后崩溃时，系统无法判断上游是否已计费/完成；自动恢复会重复调用。

**解决方案（方案 3）**

- 选项 A（推荐，改动最小）：演进现有 `runtime_input_deliveries/results`，以 `message_id` 兼作 `turn_id`，拆分 delivery/execution status，并增加 `idempotency_key`、完整 execution snapshot/hash、node/role/candidate/map revision、trace-id、provider request-id、错误、取消、重试和各阶段时间。
- 选项 B：新建 `agent_turns` 表。语义更干净，但会形成 delivery/result/turn 三个事实源并增加迁移复杂度；只有在现有表迁移成本被实测证明更高时才选。
- API 改为 `POST /sessions/{id}/turns -> 202`、`GET /turns/{turn_id}`、`POST /turns/{turn_id}/cancel`。状态至少包含 `queued/running/retrying/waiting_child/completed/blocked/failed/interrupted/cancelled`。
- queued 可以重启恢复；崩溃时已经开始的 Provider 请求必须落为 `interrupted`，只能由用户显式重试并产生新 attempt，不能自动重放。

**完成标准与测试**

- 同一 idempotency key 只能得到同一 turn；HTTP 超时重发不产生第二个模型调用。
- 重启测试覆盖 queued、running-before-send、running-after-send、waiting_child、completed；每个状态都断言 execution snapshot 没有跨消息错配。

### P0-07 Langfuse 没有限制为本地，当前默认可能上传云端

**原因与证据**

- [`ObservabilityConfig`](../../backend/src/bridle/observability/config.py#L18) 默认 host 是 `https://cloud.langfuse.com`，只要发现 Key 就自动启用。
- 这与“只能本地 Langfuse”直接冲突；当前 generation 还会记录完整 messages、tools 和 response，误连云端的影响不是只有额度消耗，还包括代码与对话外发。
- 仓库没有受版本管理的本地 Langfuse Compose 和真正的网络 readiness。

**解决方案**

- 选项 A（推荐）：改为显式 `BRIDLE_OBSERVABILITY_MODE=off|local_langfuse`；Key 永远不能隐式启用。`local_langfuse` 必须提供显式 host allowlist，默认只允许 loopback 和版本化 Compose 的服务名，启动前拒绝所有公共/云端 host。
- 选项 B：只允许 `127.0.0.1`。实现简单，但会错误阻断 Docker Compose 服务名或局域网自托管，不建议。
- 新增版本化 `deploy/langfuse/` Compose；持久数据挂载到 D 盘工作区下的 `.ai-dev-runtime/langfuse/`，绝不进入 `.ai-dev/` 或 Git。使用官方自托管版本定义，区分“服务端 v3”和“Python SDK v4”。

**完成标准与测试**

- 生产源码、当前文档、示例配置中不存在可成功连接 `cloud.langfuse.com` 的路径；该字符串最多出现在“必须拒绝”的负向测试。
- 本地服务不可达时 readiness 明确失败/降级；本地可达时能写入、flush 并通过 API 查询到测试 trace。

### P0-08 后端真实链路回归门禁当前为红，且含后台 DB 生命周期错误

**原因与证据**

- 聚焦套件为 `17 failed, 280 passed, 5 errors`。
- 一部分是契约漂移：memory 测试仍读取旧的 `accessible_context["memory"]`，当前结构是 top-level `short_term_memory`；旧 circuit-breaker 测试仍期待 rounds budget，导致重复工具一直跑到 300 秒 wall watchdog。
- 另一部分是真实生命周期问题：多 child 测试中 `runtime_host.destroy()` 遇到 SQLite `no such table: agent_runtimes`，teardown 又出现 `no active connection` 和 `ProjectRuntimeShutdownError`。后台 Runtime 仍使用已经被 fixture 回收的 DB/session。

**解决方案**

- 先按新业务契约重写过时测试：删掉“最大轮数停止”的断言，改为“相同语义结果阻断”；memory 断言对准当前 schema。
- Runtime 后台任务不得持有请求级/fixture 的共享 `AsyncSession`；只持有 session factory，每个事务自行打开，并在 App/测试 teardown 前等待 worker、mailbox、coordinator 明确关闭。
- 测试数据库的 schema 创建、worker 启动、销毁顺序要由 test app factory 统一负责。

**完成标准与测试**

- 上述聚焦套件无 fail/error，且不再存在单测依赖 300 秒 watchdog 才退出。
- 连续运行 runtime suite 至少 3 次，均无遗留任务、SQLite close-after-use 或临时目录 ACL 错误。

## 5. P1：首轮端到端真实测试前应解决

### P1-01 Provider 错误被压成通用 500，前端又吞掉发送失败

**原因与证据**

- `DeepSeekProviderError` 不是统一的 `BridleError`；controller 直接等待 Provider，最终由 App 通用异常处理器返回 `500 internal_error`，429/401/503/timeout 等语义丢失。
- 前端 [`parseApiError`](../../frontend/src/api/client.ts#L30) 没有接入发送链路；[`ProjectAppShell`](../../frontend/src/layout/ProjectAppShell.tsx#L170) 用 `void runtime.sendMessage(...)` 丢弃 Promise，mutation rollback 后没有用户可见错误。

**解决方案**

- 定义统一 `UpstreamProviderError`，包含 provider、upstream status/code、retryable、attempts、request-id 和安全摘要。
- 在异步 Turn 中把失败持久化为 `failed/interrupted`，HTTP API 返回稳定错误结构；前端展示可重试性和 attempt，而不是只回滚消息。

**完成标准与测试**

- 401、429 超预算、503 超预算、timeout、invalid schema、取消均能从后端状态一直传到 UI；不得显示 API Key 或完整上游 body。

### P1-02 当前 circuit breaker 只记同参数失败，开路后仍继续调用模型

**原因与证据**

- [`ToolCallTracker`](../../backend/src/bridle/agent/providers/deepseek_agent_provider.py#L29) 以 tool-name+arguments 为 key，只累计失败；成功会清零。
- 开路后代码把 `tool_circuit_open` 当普通 tool result 继续追加给模型，模型可以继续重复相同调用直到 wall deadline。
- 这既漏掉“多次成功但没有进展”，也没有真正终止回合。

**解决方案**

- 以“工具名 + 规范化语义结果”形成 progress fingerprint，去掉 duration、timestamp、attempt-id 等波动字段；连续 3 次结果相同即直接终止为 `blocked/repeated_tool_result`。参数可以记录为证据，但不能让模型仅修改无意义参数绕过无进展检测。
- 结果变化、工具变化或出现可验证状态进展时重置连续计数；成功和失败都纳入。
- 不增加 `max_rounds/max_tool_calls`。`rounds_used` 只保留为指标。全 Turn wall SLA 可选：A 保留可配置的应急 SLA；B 在持久化 Turn 下禁用整回合 cap，只保留每次 I/O timeout 与显式取消。推荐 B，另保留运维级熔断开关。

**完成标准与测试**

- 测试连续相同成功、相同失败、改变无关参数、真实进展后重置、结果含随机时间戳；断言阻断后不再发起下一次模型请求。

### P1-03 `insufficient_system_resource` 被当作空/非法回复修复，污染对话

**原因与证据**

- Provider 只读取通用 `finish_reason`，没有专门处理 DeepSeek 的 `insufficient_system_resource`；空 content 会追加“return valid JSON”的修复消息并再次请求。
- 临时上游资源故障被误判为模型格式错误，既污染 prompt，又绕开应有的退避策略。

**解决方案**

- 在解析 content/tool-calls 前按 finish reason 分类；`insufficient_system_resource` 进入与 503 相同的有限退避。`length`、内容过滤、未知 finish reason 分别持久化明确错误，不发送伪修复提示。

**完成标准与测试**

- 上游资源不足只产生 retry span，不向 messages 追加 schema repair；重试耗尽后 Turn 为可解释的 retryable failure。

### P1-04 Runtime Grant 已实现，但 Provider 工具链没有强制执行且默认放行

**原因与证据**

- [`AgentToolRegistry._is_allowed`](../../backend/src/bridle/agent/tools/registry.py#L236) 对缺少规则的能力默认返回允许。
- Provider 直接接收 runtime handlers；模型可见工具和执行授权主要来自 context role capabilities，没有以 `RuntimeHandle.capabilities` 和 `AgentAuthorizationService.authorize()` 作为最终边界。

**解决方案**

- 改为 fail closed：缺规则、未知工具、过期 grant、资源不在 scope 均拒绝。
- Provider schema 从 handle 的有效 grant 生成；每次执行前再进行一次授权，防止 schema 生成后 grant 被撤销或工具参数越界。

**完成标准与测试**

- 父/子/不同角色的矩阵测试同时断言“不可见”和“不可执行”；绕过模型直接调用 handler 也必须被授权层拒绝。

### P1-05 Child 结果在父回合结束后才附加，父模型无法同回合消费

**原因与证据**

- Provider 支持从 `context.tool_capabilities["child_agent_results"]` 构建消息，但 gateway 没有在当前父回合填充。
- child 启动还受 `child_result_start` gate 影响，实际工作等父 Provider 完成后才开始；结果只更新 Map/持久化，父模型本轮拿不到。

**解决方案**

- 选项 A（推荐）：`dispatch_child_agent` 返回 durable attempt-id，再提供 `await_child_result(attempt_id)` 工具；父 Runtime 等待 Mail receipt 后把结果作为 tool result 送回同一模型回合。
- 选项 B：让 dispatch 本身同步等待 child。代码更少，但长 child 会占用工具调用，不利于取消、多个 child 和恢复。

**完成标准与测试**

- 父模型能在同一 Turn 根据 child 结果继续决策；重连或重启后 await 仍读到同一 durable result，不靠轮询重复 dispatch。

### P1-06 Child attempt-id/generation 复用会让旧回执吞掉重试

**原因与证据**

- [`ProjectPlanStore.dispatch_child_agent`](../../backend/src/bridle/features/project_map/store.py#L4379) 以 node-id 查找并永久复用 `child_spawn_facts.message_id`，generation 固定路径也没有形成新 attempt。
- terminal child 失败后再次 dispatch 可能命中旧 receipt，被系统当成已处理成功或重复消息。

**解决方案**

- active attempt 可幂等复用；terminal attempt 的显式重试必须创建新 `attempt_id` 和递增 generation，同时保留 `supersedes_attempt_id`。
- receipt、result、destroy 都以 attempt-id 为键，node-id 只用于业务关联。

**完成标准与测试**

- 覆盖 active 重复 dispatch、失败后重试、完成后重新执行、旧回执迟到、跨重启；旧回执不能改变新 attempt 状态。

### P1-07 Langfuse 还没有做到“本地、全流程、可证明完整”

**原因与证据**

- [`LoggingFacade`](../../backend/src/bridle/observability/facade.py#L19) 初始化失败会返回 Noop；trace/span/generation/tool/flush 异常均被吞掉。adapter probe 只检查 SDK 方法形状，不联网；CLI flush 失败也不会让检查命令失败；App shutdown 没有统一 flush。
- generation 会记录完整 prompt/tools/response，但 runtime handler、child、Mail、容器、测试并未全部形成 Langfuse spans/tool-calls。

**解决方案**

- 异步 Turn 持有根 trace，trace-id 写入 Turn；每次 Provider attempt/retry、工具、child、Mail delivery、container、test、terminal transition 都建立有父子关系的 observation。
- 可用性有两种策略：A 在 live-test profile fail closed，缺 trace/flush 即测试失败；B 生产业务继续但写入 D 盘本地 durable trace outbox，健康状态显示 degraded，恢复后补传本地 Langfuse。推荐“测试 A + 生产 B”，既满足全流程可验收，也不违反“观测故障不改变业务结果”的现有需求。
- 默认做字段级脱敏/截断；完整对话和代码只进入本地 Langfuse runtime data，不进入 `.ai-dev`。授权头、Key、环境变量永不记录。

**完成标准与测试**

- 一次 Parent→Tool→Child→Tool→Parent 流程可以从本地 Langfuse API 查到完整树；所有 generation/tool attempt 数与数据库事实一致。
- shutdown 后查询不到 pending export；断网恢复测试能从 outbox 补传且不重复。

### P1-08 生产 App 工厂和测试依赖仍混在一起

**原因与证据**

- [`create_app`](../../backend/src/bridle/app.py#L26) 暴露 `test_db/test_workspace/container_runner/project_runtime_registry/runtime_lifecycle` 等测试注入参数。
- [`api/deps.py`](../../backend/src/bridle/api/deps.py#L8) 维护全局 `_test_db`；并发测试/后台 Runtime teardown 已出现数据库归属混乱。

**解决方案**

- 选项 A（推荐）：生产 `create_app(settings)` 只接受正式配置；在 `backend/tests/helpers/app_factory.py` 创建 test app，通过 FastAPI dependency overrides 和测试生命周期注入 Fake。
- 选项 B：保留一个通用 composition root，但把 `TestOverrides` 类型放进测试包并由独立入口调用。可行，但生产函数仍容易被误用。
- Protocol/依赖倒置接口继续保留；只移动测试实现，不要把业务接口删掉。

**完成标准与测试**

- `backend/src` 不出现 `test_db`、`set_test_db`、Fake runner/provider 或生产可选 dry-run；并发 app fixture 互不共享状态。

### P1-09 真实容器 Runner 继承 Fake，Docker 失败时退回内存结果

**原因与证据**

- [`LocalContainerRuntimeRunner(FakeContainerRunner)`](../../backend/src/bridle/agent/container/runner.py#L458) 在 find/exec/create/start/inspect/stop/wait/logs 多处 `return super()`。
- Docker 不可用、inspect 失败或 logs 失败时，生产可能得到伪造的内存容器状态，而不是明确失败。

**解决方案**

- 真实 runner 改为独立实现，只实现 `ContainerRunner` Protocol；Docker 缺失、daemon 不可达、容器不存在、inspect 失败使用不同 typed errors。
- Fake runner 移至测试 helper。删除 `BRIDLE_CONTAINER_DRY_RUN` 和生产 `mode=fake`。
- 不要误删 [`unified_diff.dry_run_apply`](../../backend/src/bridle/agent/tools/unified_diff.py#L161)：它是实际补丁安全校验，不是伪运行。`ModuleContainerTestBackend` 是“在容器内运行项目测试”的真实后端，应重命名为 `ContainerProjectTestBackend`，不能当 mock 删除。

**完成标准与测试**

- Docker daemon 停止时 API/Turn 明确失败且没有容器成功记录；Fake 仅能由 test app factory 构造。

### P1-10 容器镜像、digest 和 Linux UID/GID readiness 未闭环

**原因与证据**

- Candidate 默认 `bridle-agent:local`，review builder 使用 `bridle-agent:review`，没有统一的生产构建/选择入口。
- [`resolve_image_identity`](../../backend/src/bridle/agent/container/image_identity.py#L8) 查询失败时持久化 `unresolved:<hash>`，使“镜像不可用”看似有 identity。
- [`active_slot`](../../backend/src/bridle/agent/container/active_slot.py#L748) 的 Docker chown/身份路径受 `BRIDLE_RUN_DOCKER_TESTS=1` 控制，生产 Linux 不一定执行相同的 UID/GID 对齐。

**解决方案**

- 选项 A（推荐开发/自托管）：仓库提供固定 Dockerfile/build command，启动或首次使用时构建/验证，运行记录保存不可变 digest。
- 选项 B（推荐正式部署）：运维只提供 immutable digest；readiness 验证镜像存在、entrypoint、用户、挂载和必要工具，禁止 tag-only 与 unresolved identity。
- UID/GID 对齐应由真实运行配置控制，不应依赖“运行 Docker 测试”的环境变量。

**完成标准与测试**

- Linux Docker live gate 验证只读/读写挂载、非 root 用户、文件所有权、网络策略、超时清理和 digest 一致性。

### P1-11 新项目默认不扫描，前端又没有 rescan，用户无法开始对话

**原因与证据**

- [`ProjectService.open_project`](../../backend/src/bridle/features/projects/service.py#L25) 调用 `initialize(scan_if_created=False)`，新项目返回 `not_scanned` 且不能 chat。
- 后端虽有 [`rescan_project`](../../backend/src/bridle/features/projects/service.py#L95)，前端 [`projectsApi`](../../frontend/src/api/endpoints.ts#L38) 只有 list/open；用户没有触发入口。
- `rescan_project` 是 async 函数，却直接执行同步扫描、tree-sitter/SCIP/语义工作，可能阻塞事件循环。

**解决方案**

- 选项 A（推荐）：实现持久化 `MapScanJob`，open 后自动入队或由 UI 明确启动；提供 status/cancel/retry，SSE 通知，重启可恢复。
- 选项 B（过渡）：`asyncio.to_thread()` 执行扫描并由前端 polling。能解除事件循环阻塞，但无持久恢复，不应作为最终方案。

**完成标准与测试**

- 空项目、普通项目、扫描失败、重启恢复都有明确 UI；扫描完成前发送按钮说明原因，完成后自动可用。

### P1-12 前端没有异步 Turn 状态机，SSE 也不能作为恢复事实源

**原因与证据**

- Axios 默认 timeout 为 15 秒；当前长 `/converse` 必然容易超时。
- 发送失败不展示；输入在 Promise 完成前已清空；Map/node 查询失败常降为 null。
- [`EventBus`](../../backend/src/bridle/events/bus.py#L30) 是进程内 ring buffer，重启后事件消失，不能承担 durable Turn 恢复。

**解决方案**

- 前端围绕 `queued/running/retrying/waiting_child/completed/blocked/failed/interrupted/cancelled` 建立状态与操作；POST 只等 202，15 秒 timeout 不再覆盖整个 Agent 回合。
- SSE 只发送 turn-id/version；断线按 last-seq 重连，发现 gap 或服务重启后调用 GET status/history 校准。
- 输入在服务器接受 Turn 后才清空；失败前保留/恢复草稿，UI 显示标准 `ApiError` 和可重试按钮。

**完成标准与测试**

- Vitest/浏览器 E2E 覆盖所有终态、刷新页面、SSE 断线、服务重启、重复提交、取消和错误脱敏。

### P1-13 没有真实 Provider + 本地 Langfuse + Child 的受控 live suite

**原因与证据**

- 当前 Provider、Runtime、观测测试主要使用 Fake client/monkeypatch；Docker 测试又依赖显式 gate。它们能验证代码契约，不能证明真实网络、模型工具调用、Child 和 trace 都可达。
- 前端 80 个测试全绿也没有覆盖真实失败链。

**解决方案**

- 新增 `backend/tests/live/`，仅在 `BRIDLE_RUN_LIVE_API_TESTS=1` 时运行；Key 只从环境注入，代理显式用 `http://127.0.0.1:7890`，运行前先验证本地 Langfuse 和预算上限。
- 分层：本地 wire-server 覆盖可重复的 HTTP 429/500/503；真实 DeepSeek smoke 覆盖普通回复、真实工具、重复结果阻断、Parent→Child→Parent；Linux Docker gate 覆盖真实容器。
- live 测试产生最小 token，记录 request-id/usage/trace-id，不把完整对话、Key 或环境写入 `.ai-dev`。

**完成标准与测试**

- 一条受控命令能生成脱敏证据摘要，失败时明确落在 transport/provider/tool/runtime/observability/container 哪一层；CI 可手动或夜间执行，不混入普通单测。

### P1-14 `web_search` 当前对模型可见但真实链路不可用且会阻塞事件循环

**原因与证据**

- `web_search` 在默认 `V1_TOOL_NAMES` 中；[`_web_search_impl`](../../backend/src/bridle/agent/tools/sandboxed_executor.py#L79) 在 async 方法里直接运行阻塞 `urllib`，最长可阻塞事件循环 15 秒。
- gateway 当前把 network policy 设为不允许，模型调用后通常只得到失败；DuckDuckGo Instant Answer 也经常没有搜索结果。

**解决方案**

- 选项 A（推荐首轮）：在真正实现前从生产模型工具目录删除 `web_search`，避免宣称一个必失败能力；测试 helper 仍可保留。
- 选项 B：实现异步、可取消的正式搜索 provider，遵守域名 allowlist、代理、限速和观测，再按 grant 暴露。

**完成标准与测试**

- 模型可见工具不存在“必然 policy denied”的项；若选择实现，测试网络禁止、域名限制、超时、取消和结果为空的明确状态。

## 6. P2：设计和维护一致性问题

### P2-01 所有角色共用编码 Worker system prompt，终态 schema 又过于宽松

**原因与证据**

- [`_SYSTEM_TEMPLATE`](../../backend/src/bridle/agent/context/template.py#L12) 固定宣称“node-level worker + strict TDD”；[`build_messages`](../../backend/src/bridle/agent/context/template.py#L95) 对所有 context 都使用它。
- Mapping、planning、review 等角色会收到错误职责；[`AgentProposalSchema`](../../backend/src/bridle/agent/runtime/schemas.py#L60) 又允许 completed 时 `file_patches=[]`、`tests_to_run=[]`，无法强制“完成必须有最终证据”。

**解决方案**

- 选项 A（推荐）：每个角色独立 system template 和输出 schema；execution completed 必须引用 GREEN evidence，review 默认只读，planner 使用现有 planner 模板并禁止工具/改码。
- 选项 B：一个模板内按 role 条件拼接。文件更少，但职责容易再次串线。

**完成标准与测试**

- snapshot 测试逐角色检查 system prompt、可见工具和终态 schema；错误角色输出必须在 Provider 边界被拒绝。

### P2-02 “interface mock” 实际是只读接口契约产物，命名持续误导

**原因与证据**

- `interface_mock_artifacts` 保存 signature/evidence/file/hash，供依赖分析和只读访问；不是运行时替代真实依赖的假实现。
- 但表、字段、目录 `.bridle/semantic-map/mocks/` 和 `/interface-mocks` API 都使用 mock 名称，和“生产不能有 mock”原则冲突。

**解决方案**

- 选项 A（推荐）：迁移为 `interface_contract_artifacts`、`contract_file_path/hash`、`.bridle/semantic-map/contracts/` 和 `/interface-contracts`；保持只读和现有数据迁移。
- 选项 B：完全删除该功能。只有确认项目 Map 不再依赖跨模块接口契约时才可选，否则会误删真实能力。

**完成标准与测试**

- 生产代码中的 `mock` 只允许出现在测试目录或迁移兼容注释；契约产物不能被执行或覆盖真实依赖。

### P2-03 当前项目文档仍保留 Fake、同步 converse、云 Langfuse、dry-run 等旧设计

**原因与证据**

- [`requirements.md`](../../docs/project/requirements.md#L38) 仍要求 interface mock，并保留同步 converse、Fake/Stub MUST 等语义。
- [`api_spec.md`](../../docs/project/api_spec.md#L54) 仍把 converse 写成同步 201，并公开 `/interface-mocks`。
- [`architecture.md`](../../docs/project/architecture.md#L23) 和 [`ADR-004`](../../docs/reference/adrs/adr-004-langfuse-v4-observability.md#L1) 把 Langfuse 设计为任意外部地址、失败静默降级；architecture 还保留 Fake/Stub 默认设计。
- [`runbook.md`](../../docs/project/runbook.md#L107) 仍说明 `BRIDLE_CONTAINER_DRY_RUN`；database schema、tech stack、patterns catalog、agent runtime、implementation status 也把旧契约写成当前或 Verified。

**解决方案**

- 选项 A（推荐，符合 `.ai-dev` 版本管理）：从所有**当前生效文档**直接删除旧方案并写入唯一新契约；增加 `superseded_by` 元数据让 `.ai-dev/history` 只作证据，当前文档不得链接它作为设计依据。
- 选项 B：连历史证据也物理删除。能做到字面上的“所有旧设计删除”，但破坏审计链且是不可逆操作，不建议；若选择需单独授权精确删除目标。
- 文档修改必须与代码在同一变更完成，并增加残留扫描；不能先把未实现行为写成 Verified。

**完成标准与测试**

- 当前文档只描述：真实 Provider fail closed、异步 Turn、语义重复阻断、真实 Child、local-only Langfuse、测试/生产隔离、真实容器错误。
- `implementation_status` 分为 `Contract Verified`、`Live Verified`、`Unverified`；未跑 Linux Docker/真实 API 的项目不能标成 Live Verified。

### P2-04 `.ai-dev` 全量版本管理与瞬时目录/ACL 污染发生冲突

**原因与证据**

- [`.ai-dev/README.md`](../README.md#L3) 要求目录内全部进入 Git；第 9 行明确瞬时文件必须在 `.ai-dev-runtime/`。
- [`.gitignore`](../../.gitignore#L113) 已取消忽略整个 `.ai-dev/**`，并在第 20 行忽略 `.ai-dev-runtime/`，规则本身正确。
- 实际存在 `.ai-dev/runtime/pip-temp/pip-*` 和 `backend/pytest-cache-files-*` 等拒绝访问目录；`git status`、`rg`、pytest cache 都无法遍历，因而无法证明 `.ai-dev` 已完整纳入版本管理。它们也可能包含缓存、凭据或大文件，不应被提交。

**解决方案**

- 选项 A（推荐）：先修复所有 producer，把 pip/test/Langfuse/temp 根目录强制设为 `D:\代码仓\Bridle-dev\.ai-dev-runtime\...`；验证绝对路径后，安全隔离或删除现有 ACL 污染目录，再检查 `.ai-dev` 全量 Git 状态。
- 选项 B：提交 `.ai-dev/runtime` 内所有临时文件。与 README 的长期事实边界、凭据安全和 Git 可访问性冲突，不可接受。

**完成标准与测试**

- `git status --short -- .ai-dev` 无拒绝访问；所有 `.ai-dev` 文件可枚举、可 diff、无密钥；运行测试后只改变 `.ai-dev-runtime`。
- 删除不存在的 `plan.md` 后，同时移除 `.gitignore` 中失效的 `!/plan.md` 白名单，避免旧计划入口复活。

## 7. 推荐实施顺序与阶段门禁

以下顺序尽量先消除“假通过”和“重复计费”，再扩展能力；每一阶段通过后再进入下一阶段。

1. **Fail-closed 基线**：完成 P0-01、P0-02、P1-08、P1-09，移动所有 Fake/Stub 到测试包。
   门禁：缺真实配置启动失败；Docker 不可达不返回成功；生产 wheel 不含测试实现。
2. **真实 HTTP 边界**：完成 P0-03、P1-01、P1-03。
   门禁：wire-server 全矩阵通过；取消无孤儿请求；所有上游错误可追踪、可呈现。
3. **工具与权限**：完成 P0-04、P1-02、P1-04、P1-14。
   门禁：工具目录唯一、授权 fail closed、重复语义结果直接 blocked、没有固定轮数上限。
4. **方案 3 异步 Turn**：完成 P0-06、P1-12，并先修复 P0-08 的 Runtime 生命周期。
   门禁：幂等、取消、重启、interrupted 和 SSE gap 恢复全部通过。
5. **真实 Child Agent**：完成 P0-05、P1-05、P1-06、P2-01。
   门禁：Parent→Child→Parent 真实 generation 链通过，child 权限不可越界。
6. **本地全流程 Langfuse**：完成 P0-07、P1-07。
   门禁：禁止云 host；本地 trace 树、flush、outbox、脱敏和 degraded health 全部可验证。
7. **用户可达性与容器**：完成 P1-10、P1-11；补齐前端所有真实状态。
   门禁：新项目从 open 到 scan 到 chat 可完成；Linux Docker live gate 通过。
8. **Live suite 与文档收口**：完成 P1-13、P2-02、P2-03、P2-04。
   门禁：真实 DeepSeek + 本地 Langfuse + Child + 容器最小 E2E 通过，当前文档不存在旧设计残留。

## 8. 最终放行清单

只有以下各项全部满足，才建议 ash 接入正式 Key 做整个软件测试：

- [ ] 生产路径不存在 Fake/Stub/mock 执行、container dry-run 或 silent fallback。
- [ ] DeepSeek model/base URL/proxy 显式且 readiness 通过；不使用停服模型。
- [ ] 429/500/503 有有限退避和限速；请求取消是真取消；模糊写后断开不自动重放。
- [ ] 工具 schema 与授权 registry 完全一致；strict 未完成时不能开启。
- [ ] 重复语义结果会直接 blocked，且没有 max rounds/tool calls。
- [ ] Child 会真实调用模型、同 Turn 回传结果、重试产生新 attempt。
- [ ] Turn 异步持久化、幂等、可取消、可恢复；崩溃后的已发请求只标 interrupted。
- [ ] Langfuse 只能连接本地；全流程 trace 可查、可 flush、可脱敏、可恢复。
- [ ] 前端能显示 retrying/blocked/failed/interrupted/cancelled 和标准错误。
- [ ] 新项目能完成首次扫描；真实容器镜像 digest、UID/GID 和网络策略已 live 验证。
- [ ] 后端聚焦套件、前端测试/构建、真实 API live suite 全绿。
- [ ] 当前项目文档只保留新设计；`.ai-dev` 全量可版本管理且无瞬时/敏感数据。

## 9. 本次审计未执行的动作

- 未修改业务代码、数据库 schema、项目设计文档或运行配置。
- 未使用真实 API Key，未产生 DeepSeek/Langfuse 云端调用或费用。
- 未清理 ACL 异常目录；清理属于可能破坏数据的操作，应在实施阶段先验证精确绝对路径和 producer 修复后执行。
- 未提交、暂存或推送任何 Git 变更。本文件是本次审计的唯一新增产物。

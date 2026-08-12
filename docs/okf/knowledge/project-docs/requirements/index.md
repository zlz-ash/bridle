---
title: "requirements.json source"
type: "reference"
status: "current"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: ""
audience: "machine"
tags: ["project-document", "json-source"]
---
# requirements.json

Exact source: `../../../references/project-docs/requirements.json`

```json
{
  "contract_binding": {
    "analysis_hash": "2d69f1c7ad754a787eaf68bd147113e6690bb133d9e8f82eabffdf65c5bce92d",
    "binding_hash": "8be3ca7bdf85ef4e74a263c8e8876e3b037c518b2c455a9d630e3d98accc5649",
    "candidate_hash": "8eba913cfa5590fcd5a49176366be7f16d3ac9fade61af00620c7b87b9cd0699",
    "confirmation_checkpoint": "8a3e3dc4bc46a02e4967a47ea0135c98ba568e082de7e95692d43160e89d29e0",
    "confirmation_ref": "chat:ash-approved-plan-node-semantics-2026-08-12",
    "default_profile_hash": "ef22f6b828c1894a7b90fd07ae9aa4dd742bc01e4e9028ca40b46b07baa5f867",
    "kind": "pipeline-contract-binding",
    "profile_hash": "4248c75e495596cbaed22324a0b6e6148618404a22c0f114c00ac675cb99cf19",
    "profile_receipt_hash": "cc2be01fc0bf23d540419ade2b0b42143b9e87e458cbf482661c31da927ffbe2",
    "requirements_receipt_hash": "4b728fae1951ddc4dca75c2765273db6cb8ac19187b0eb3b1e5736449c57a9c5",
    "schema_version": 1
  },
  "items": [
    {
      "acceptance": [
        "AC-REALAPI-001"
      ],
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "REQ-REALAPI-001",
      "kind": "requirement",
      "statement": "整改 P0-01、P0-02、P1-08、P1-09：生产 composition root 只能装配真实 Provider 与真实容器 runner，删除生产 Fake/Stub、测试依赖注入和容器 dry-run/fallback；缺 provider、Key、base URL、model 或 Docker 时返回稳定 typed error。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-REALAPI-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-REALAPI-001",
      "kind": "acceptance",
      "statement": "RED/GREEN 覆盖缺 Key、未知 provider、stub 值、空/unknown model、并发 app fixture、Docker 各失败阶段和生产 wheel 内容；backend/src 无测试 Fake/Stub 导入，失败日志脱敏且不返回伪成功。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-HTTP-001"
      ],
      "dependencies": [
        "REQ-REALAPI-001"
      ],
      "evidence_strategy": "automated",
      "id": "REQ-HTTP-001",
      "kind": "requirement",
      "statement": "整改 P0-03、P1-01、P1-03：以生命周期托管的 httpx.AsyncClient 取代 urllib 线程请求，实现可取消连接、有限 transport retry、进程级限速、Retry-After 和 interrupted_unknown typed error，模糊写后断开不得自动重放。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-HTTP-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-HTTP-001",
      "kind": "acceptance",
      "statement": "本地 wire server 覆盖 Retry-After 秒/HTTP-date、500 后成功、503 超预算、401/400/402/403/422 不重试、取消终止连接和写后断开不重放；request-id、attempt、retryable 可追踪且 Authorization 不入日志。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-TOOLS-001"
      ],
      "dependencies": [
        "REQ-HTTP-001"
      ],
      "evidence_strategy": "automated",
      "id": "SEC-TOOLS-001",
      "kind": "requirement",
      "statement": "整改 P0-04、P1-02、P1-04、P1-14：由单一 Pydantic 工具目录同时驱动 Provider schema、registry、可见性、参数校验和 Runtime grant 执行授权；删除 strict 半成品与联网搜索占位，连续 3 次相同规范化语义结果直接 blocked/repeated_tool_result。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "SEC-TOOLS-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-TOOLS-001",
      "kind": "acceptance",
      "statement": "普通 function-calling schema 与 registry 精确一致，strict 配置被拒绝，未知/越界/过期 grant 同时不可见且不可执行；直接 handler 绕过、成功/失败重复、随机字段和真实进展重置均有测试，且不存在固定模型/工具轮数上限。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-TURN-001"
      ],
      "dependencies": [
        "SEC-TOOLS-001"
      ],
      "evidence_strategy": "automated",
      "id": "REQ-TURN-001",
      "kind": "requirement",
      "statement": "整改 P0-06、P0-08、P1-12：采用方案 3 持久异步 Turn，提供 POST turns→202、查询、取消、显式新 attempt 与版本化事件；数据库为事实源、SSE 只通知，旧消息不得使用新 context。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-TURN-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-TURN-001",
      "kind": "acceptance",
      "statement": "同一 idempotency key 只产生同一 Turn；queued 可恢复，Provider 发出后崩溃只落 interrupted 且不自动重放；覆盖 queued/running-before-send/running-after-send/waiting_child/completed/cancelled、SSE gap、刷新、重启和重复提交，并连续 3 次验证后台任务先于 DB teardown 结束。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-CHILD-001"
      ],
      "dependencies": [
        "SEC-TOOLS-001",
        "REQ-TURN-001"
      ],
      "evidence_strategy": "automated",
      "id": "SEC-CHILD-001",
      "kind": "requirement",
      "statement": "整改 P0-05、P1-05、P1-06、P2-01：在现有 Host、授权和 Mail 基础上派生窄 grant，启动真实 Child Provider generation，以 durable attempt-id 与 await_child_result 回传；删除 snapshot 冒充执行和旧 receipt 吞重试分支。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "SEC-CHILD-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-CHILD-001",
      "kind": "acceptance",
      "statement": "端到端证明 Parent generation→dispatch→Child generation→child tool→durable result→Parent generation；active attempt 幂等复用，terminal retry 生成新 generation/supersedes，迟到旧回执不覆盖，跨重启恢复且 child 不越权。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-OBS-001"
      ],
      "dependencies": [
        "REQ-TURN-001",
        "SEC-CHILD-001"
      ],
      "evidence_strategy": "automated",
      "id": "SEC-OBS-001",
      "kind": "requirement",
      "statement": "整改 P0-07、P1-07：观测配置只允许 off 或 local_langfuse 与本地 allowlist，拒绝公共云 host 和静默 Noop；覆盖 Turn、Provider、tool、child、Mail、container、test，并为生产提供 D 盘 durable outbox。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "SEC-OBS-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-OBS-001",
      "kind": "acceptance",
      "statement": "公共云 host 只存在于拒绝测试；本地 trace 树与数据库 attempt 一致，flush 后无 pending export，断网恢复不重复，Key/Authorization/完整环境不记录；生产故障 health degraded 且业务结果不变，live profile fail closed。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-UXOPS-001"
      ],
      "dependencies": [
        "REQ-REALAPI-001",
        "REQ-TURN-001"
      ],
      "evidence_strategy": "automated",
      "id": "REQ-UXOPS-001",
      "kind": "requirement",
      "statement": "整改 P1-10、P1-11：UI 提供明确开始扫描操作，由用户触发持久 MapScanJob，并提供 status/cancel/retry/恢复反馈；容器使用仓库内固定 Dockerfile/build command 与不可变 digest，验证真实 Linux UID/GID、挂载、网络和清理。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "REQ-UXOPS-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-UXOPS-001",
      "kind": "acceptance",
      "statement": "open 不自动扫描，用户可完成 open→scan→chat；空/普通/失败/取消/重启恢复状态在 UI 可见；Linux Docker gate 验证只读/读写挂载、非 root、所有权、网络、超时清理和 digest 一致性。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-LIVE-001"
      ],
      "dependencies": [
        "REQ-REALAPI-001",
        "REQ-HTTP-001",
        "SEC-TOOLS-001",
        "REQ-TURN-001",
        "SEC-CHILD-001",
        "SEC-OBS-001",
        "REQ-UXOPS-001"
      ],
      "evidence_strategy": "hybrid",
      "id": "OPS-LIVE-001",
      "kind": "requirement",
      "statement": "整改 P1-13、P2-02、P2-03、P2-04：实现受控 live suite、interface contract 迁移、当前文档与 producer 路径收口；旧 API/配置/文档入口不存在，所有瞬时数据只写 D 盘 .ai-dev-runtime，.ai-dev/history 仅保留证据。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "OPS-LIVE-001"
      ],
      "evidence_strategy": "hybrid",
      "id": "AC-LIVE-001",
      "kind": "acceptance",
      "statement": "contract suites、数据迁移、旧入口不存在、残留字符串、Git/路径检查和 Linux 容器验证通过；最小 DeepSeek+本地 Langfuse+Child E2E 具备预算/脱敏摘要，文档以 Contract/Live/Unverified 区分证据等级。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-LOG-001"
      ],
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "NFR-LOG-001",
      "kind": "requirement",
      "statement": "所有 8 个阶段复用现有结构化日志入口，关联 trace-id、turn-id、attempt-id、request-id 和 batch-id，记录开始、授权决定、重试、状态转换、取消、恢复、失败与结束；禁止记录 API Key、Authorization 和完整环境。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "NFR-LOG-001"
      ],
      "evidence_strategy": "automated",
      "id": "AC-LOG-001",
      "kind": "acceptance",
      "statement": "每个新增状态机和外部边界都有结构化开始/结束/失败日志，关键 ID 可跨 Provider、tool、child、Mail、container 与 UI 追踪；脱敏测试证明凭据和完整环境不进入日志或 trace。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-PAID-LIVE-001"
      ],
      "dependencies": [
        "OPS-LIVE-001"
      ],
      "evidence_strategy": "manual-approved",
      "id": "OPS-PAID-LIVE-001",
      "kind": "requirement",
      "statement": "Codex 只能实现、静态检查和验证不产生费用的 contract/local 测试，不得运行任何付费 DeepSeek 请求；真实付费 live 执行必须等待 ash 单独、明确、绑定 command-id 的未来授权。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [
        "OPS-PAID-LIVE-001"
      ],
      "evidence_strategy": "manual-approved",
      "id": "AC-PAID-LIVE-001",
      "kind": "acceptance",
      "statement": "在没有 ash 新授权时，流水线不登记或运行付费 command-id，所有报告将真实付费链标为 Unverified；非付费测试不得伪造 Live 通过。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "REQ-CONTEXT-WINDOW-001",
      "kind": "requirement",
      "statement": "会话原始事件必须按发生顺序完整持久化 user、assistant、tool_call 与 tool_result；模型可见的短期记忆只是同一会话原始记录的动态投影，固定系统提示与工具定义独立于该窗口但共同计入请求总 token。当前用户输入及其未闭合工具调用链必须始终受保护，只有已经闭合的旧轮次允许压缩；项目地图和当前节点信息继续以工具结果进入短期窗口，压缩摘要不得覆盖、替代或删除原始聊天历史。验收时必须以 DeepSeek 模型兼容 Tokenizer 对最终请求计数，达到阈值后仅压缩旧闭合轮次并重新计数；恢复会话后仍能重建原始工具链，相同工具读取能看到上一结果，不再发生即时 Receipt 替换；固定内容或受保护轮次本身超限时返回可识别错误，并产生不含正文、凭据的结构化日志；所有自动化测试使用假 Provider 与假 Tokenizer，禁止调用真实 AI 接口。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "AC-CHILD-ROLE-ROUTING-001",
      "kind": "acceptance",
      "statement": "静态测试证明规划提示词按最终交付物区分 mapping、executing、sidecar，并明确含糊的“分析”任务不能仅凭动词选角色；dispatch_child_agent 的 target_role 在 Provider schema 中为必填，三个合法角色均可通过，缺失或未知角色在 handler 执行前返回 invalid_tool_arguments，且失败不创建 child attempt。",
      "status": "pending"
    },
    {
      "acceptance": [
        "AC-CHILD-ROLE-ROUTING-001"
      ],
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "REQ-CHILD-ROLE-ROUTING-001",
      "kind": "requirement",
      "statement": "规划代理派发子代理时必须按子任务最终交付物显式选择 target_role：语义地图、模块关系或盲点证据使用 mapping；为实现修改而进行的代码诊断、代码修改或测试使用 executing；对既有改动或证据的独立只读审查使用 sidecar。不得将 mapping 作为通用研究角色或缺省回退。",
      "status": "pending"
    },
    {
      "acceptance": [],
      "completion_evidence": {
        "batch_id": "BATCH-RUNTIME-MESSAGE-EXECUTION-001",
        "receipt_paths": [
          ".ai-dev/history/run-stage/000ab0ee062d9214d670a466a872d3464edb9de8cf8a35a6f84c05d5b0b0d04c.json",
          ".ai-dev/history/run-stage/3e556cd8834ff3c500dae8ec0dcccab9d51cf767f98471887a729e1842e62105.json",
          ".ai-dev/history/run-stage/fd494e5971b0a98e68c2cfaca0680c8fa8c99bac248e276c60044607cce9d9fe.json"
        ]
      },
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "AC-RUNTIME-EXECUTION-SNAPSHOT-001",
      "kind": "acceptance",
      "statement": "定向测试证明节点物化后保存 Candidate 引用、边界和 immutable image digest；首次派发与幂等重派发复用同一节点规格，缺失 Candidate 或不可变镜像时在创建 child attempt 前返回稳定错误；执行容器继续通过挂载 Candidate 源码运行，不构建每候选镜像，并记录不含源码正文和绝对项目路径的结构化日志。",
      "status": "complete"
    },
    {
      "acceptance": [
        "AC-RUNTIME-EXECUTION-SNAPSHOT-001"
      ],
      "completion_evidence": {
        "batch_id": "BATCH-RUNTIME-MESSAGE-EXECUTION-001",
        "receipt_paths": [
          ".ai-dev/history/run-stage/000ab0ee062d9214d670a466a872d3464edb9de8cf8a35a6f84c05d5b0b0d04c.json",
          ".ai-dev/history/run-stage/3e556cd8834ff3c500dae8ec0dcccab9d51cf767f98471887a729e1842e62105.json",
          ".ai-dev/history/run-stage/fd494e5971b0a98e68c2cfaca0680c8fa8c99bac248e276c60044607cce9d9fe.json"
        ]
      },
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "REQ-RUNTIME-EXECUTION-SNAPSHOT-001",
      "kind": "requirement",
      "statement": "计划节点进入可派发状态时必须一次性物化受控 Candidate 工作区引用、读写与测试边界，以及从当前可信执行环境解析出的不可变容器镜像摘要；dispatch_child_agent 只能读取节点执行规格并做一次轻量完整性校验，禁止派发时重新猜测工作集、重复解析镜像或把可变 tag 当作执行身份。镜像只保存引用与摘要，不复制镜像二进制，也不把 Candidate 工作区误称为 Git worktree。",
      "status": "complete"
    },
    {
      "acceptance": [],
      "completion_evidence": {
        "batch_id": "BATCH-RUNTIME-MESSAGE-EXECUTION-001",
        "receipt_paths": [
          ".ai-dev/history/run-stage/000ab0ee062d9214d670a466a872d3464edb9de8cf8a35a6f84c05d5b0b0d04c.json",
          ".ai-dev/history/run-stage/3e556cd8834ff3c500dae8ec0dcccab9d51cf767f98471887a729e1842e62105.json",
          ".ai-dev/history/run-stage/fd494e5971b0a98e68c2cfaca0680c8fa8c99bac248e276c60044607cce9d9fe.json"
        ]
      },
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "AC-RUNTIME-GRANT-MAILBOX-001",
      "kind": "acceptance",
      "statement": "静态测试使用可控时钟证明超过 300 秒但 generation 未撤销时仍可消费本代执行结果，撤销或换代后旧 Grant 立即拒绝，max_wall_seconds 仍能终止超预算运行；成功结果提交后的邮箱状态为 delivered，模拟提交后确认中断并重启或重投时能够对账补确认且 Provider 零次重复调用，失败、恢复和最终状态均写结构化日志。",
      "status": "complete"
    },
    {
      "acceptance": [
        "AC-RUNTIME-GRANT-MAILBOX-001"
      ],
      "completion_evidence": {
        "batch_id": "BATCH-RUNTIME-MESSAGE-EXECUTION-001",
        "receipt_paths": [
          ".ai-dev/history/run-stage/000ab0ee062d9214d670a466a872d3464edb9de8cf8a35a6f84c05d5b0b0d04c.json",
          ".ai-dev/history/run-stage/3e556cd8834ff3c500dae8ec0dcccab9d51cf767f98471887a729e1842e62105.json",
          ".ai-dev/history/run-stage/fd494e5971b0a98e68c2cfaca0680c8fa8c99bac248e276c60044607cce9d9fe.json"
        ]
      },
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "REQ-RUNTIME-GRANT-MAILBOX-001",
      "kind": "requirement",
      "statement": "Turn Grant 的有效期必须绑定 Agent generation 生命周期和显式撤销，不得以固定 300 秒权限超时打断仍有效的长任务；Provider wall-time 预算继续独立生效。主输入处理结果成功持久化后必须使对应 mailbox 消息最终进入 delivered；重投发现相同 message_id 已有 handled 结果时只补确认，不得再次调用 Provider。",
      "status": "complete"
    },
    {
      "acceptance": [],
      "completion_evidence": {
        "batch_id": "BATCH-RUNTIME-MESSAGE-EXECUTION-001",
        "receipt_paths": [
          ".ai-dev/history/run-stage/000ab0ee062d9214d670a466a872d3464edb9de8cf8a35a6f84c05d5b0b0d04c.json",
          ".ai-dev/history/run-stage/3e556cd8834ff3c500dae8ec0dcccab9d51cf767f98471887a729e1842e62105.json",
          ".ai-dev/history/run-stage/fd494e5971b0a98e68c2cfaca0680c8fa8c99bac248e276c60044607cce9d9fe.json"
        ]
      },
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "AC-RUNTIME-AGENT-HISTORY-NODE-001",
      "kind": "acceptance",
      "statement": "迁移与定向测试覆盖同一 session 下主 Agent、executing、mapping、sidecar 的消息和工具链隔离及全会话排序，旧消息继续可读；SQLite 查询计划命中 session+sequence、session+agent+sequence、attempt+sequence、mail target+status 和 child attempt session 复合索引，不出现目标查询全表扫描或临时排序；读取计划节点一次返回 node 与 current_execution 摘要，而完整历史和 await 接口行为保持不变。",
      "status": "complete"
    },
    {
      "acceptance": [
        "AC-RUNTIME-AGENT-HISTORY-NODE-001"
      ],
      "completion_evidence": {
        "batch_id": "BATCH-RUNTIME-MESSAGE-EXECUTION-001",
        "receipt_paths": [
          ".ai-dev/history/run-stage/000ab0ee062d9214d670a466a872d3464edb9de8cf8a35a6f84c05d5b0b0d04c.json",
          ".ai-dev/history/run-stage/3e556cd8834ff3c500dae8ec0dcccab9d51cf767f98471887a729e1842e62105.json",
          ".ai-dev/history/run-stage/fd494e5971b0a98e68c2cfaca0680c8fa8c99bac248e276c60044607cce9d9fe.json"
        ]
      },
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "REQ-RUNTIME-AGENT-HISTORY-NODE-001",
      "kind": "requirement",
      "statement": "Agent 原始消息、工具调用与工具结果必须在项目数据库中按 session_id、agent_id、generation/attempt_id 和单调序号持久化，支持整会话和单 Agent 的有序重建；不得按每个 session 或 Agent 动态创建物理表。计划节点查询必须同时返回当前活跃或最近终态执行摘要，普通调用方不再为了查看节点状态单独查询 execution 模式；完整执行历史和 await 同步保持独立能力。",
      "status": "complete"
    },
    {
      "acceptance": [],
      "completion_evidence": {
        "batch_id": "BATCH-PLAN-NODE-SEMANTICS-001",
        "receipt_paths": [
          ".ai-dev/history/run-stage/682981a6e701337a83bd4a55c18d2da7e28d5b3fc3d1057cd7dfc1350aa9e4cb.json",
          ".ai-dev/history/run-stage/f0b56ee8d18100f94af40695915e4a2e2eadffe520c1cfbe84c0478806ecfb33.json",
          ".ai-dev/history/run-stage/4322c4056148855345707236b92dfea2e191dcee8a174b77024f230e10054256.json",
          ".ai-dev/history/BATCH-PLAN-NODE-SEMANTICS-001/reviews/spec-test-review/46d27c83a09430a71abc400c2ac39d700f771fd179d7285f7ebc70710ad2ce16.json",
          ".ai-dev/history/BATCH-PLAN-NODE-SEMANTICS-001/reviews/quality-review/802d920cd455bd18b4bf7b769b9d9d0c73c35404417fbbd7225e6d646812bd93.json"
        ]
      },
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "AC-PLAN-NODE-CAPABILITY-SEMANTICS-001",
      "kind": "acceptance",
      "statement": "静态契约测试证明规划提示词说明编写计划节点的目的：把用户修改意图沉淀为项目准备实现、可确认和可验收的功能或能力，并为后续执行、状态跟踪、证据与项目地图演进提供稳定语义锚点；提示词同时定义标题、目标、依赖、数量和粒度的判断标准，要求实现该能力所需的分析、实现、测试、验证和审查围绕对应能力组织而不成为项目功能节点，且不得包含具体项目、具体功能或固定节点数量的示例。",
      "status": "complete"
    },
    {
      "acceptance": [
        "AC-PLAN-NODE-CAPABILITY-SEMANTICS-001"
      ],
      "completion_evidence": {
        "batch_id": "BATCH-PLAN-NODE-SEMANTICS-001",
        "receipt_paths": [
          ".ai-dev/history/run-stage/682981a6e701337a83bd4a55c18d2da7e28d5b3fc3d1057cd7dfc1350aa9e4cb.json",
          ".ai-dev/history/run-stage/f0b56ee8d18100f94af40695915e4a2e2eadffe520c1cfbe84c0478806ecfb33.json",
          ".ai-dev/history/run-stage/4322c4056148855345707236b92dfea2e191dcee8a174b77024f230e10054256.json",
          ".ai-dev/history/BATCH-PLAN-NODE-SEMANTICS-001/reviews/spec-test-review/46d27c83a09430a71abc400c2ac39d700f771fd179d7285f7ebc70710ad2ce16.json",
          ".ai-dev/history/BATCH-PLAN-NODE-SEMANTICS-001/reviews/quality-review/802d920cd455bd18b4bf7b769b9d9d0c73c35404417fbbd7225e6d646812bd93.json"
        ]
      },
      "dependencies": [],
      "evidence_strategy": "automated",
      "id": "REQ-PLAN-NODE-CAPABILITY-SEMANTICS-001",
      "kind": "requirement",
      "statement": "规划提示词必须解释编写计划节点的目的：将用户的修改意图转化为项目准备实现的功能或能力，并持久化为可确认、可验收、可追踪的项目地图语义锚点。每个节点的标题应说明准备实现的能力，目标应说明产生该能力的原因、期望行为、影响范围和完成后的可观察结果，依赖只表达项目能力之间真实存在的先后或依赖关系，节点数量和粒度由当前项目需求决定。提示词不得写入具体项目、具体功能或固定节点数量的示例。",
      "status": "complete"
    }
  ],
  "project": {
    "boundaries": [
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
    ],
    "commands": [
      ".\\.venv\\Scripts\\python.exe -m pytest backend\\tests\\agent\\providers backend\\tests\\agent\\container -q --basetemp .ai-dev-runtime\\pytest-real-api-b01",
      ".\\.venv\\Scripts\\python.exe -m pytest backend\\tests\\agent\\providers backend\\tests\\features\\sessions -q --basetemp .ai-dev-runtime\\pytest-real-api-b02",
      ".\\.venv\\Scripts\\python.exe -m pytest backend\\tests\\agent\\tools backend\\tests\\agent\\providers backend\\tests\\agent\\runtime -q --basetemp .ai-dev-runtime\\pytest-real-api-b03",
      ".\\.venv\\Scripts\\python.exe -m pytest backend\\tests\\agent\\runtime backend\\tests\\features\\sessions -q --basetemp .ai-dev-runtime\\pytest-real-api-b04",
      ".\\.venv\\Scripts\\python.exe -m pytest backend\\tests\\observability -q --basetemp .ai-dev-runtime\\pytest-real-api-b06",
      "npm test -- --run",
      "npm run build"
    ],
    "definition_of_done": [
      "8 个批次全部具备真实 RED、最小 GREEN、定向回归、独立 Spec/Test Review、Quality Review、CI 审计和合同绑定证据。",
      "生产调用图中不再存在 Fake/Stub/dry-run/silent fallback/旧 API/strict 半成品；缺少真实依赖时返回稳定 typed error。",
      "异步 Turn、真实 Child、本地 Langfuse、用户触发扫描和 Linux 容器链具备幂等、取消、恢复、日志和持久状态证明。",
      "当前代码、配置和文档只描述新契约；.ai-dev 可枚举、可 diff、无密钥且运行测试只改变 .ai-dev-runtime。",
      "受控 live suite 已实现并具备预算/脱敏门禁；在 ash 未另行授权付费请求时，真实付费结果明确标记 Unverified。"
    ],
    "name": "Bridle 真实 API 就绪整改",
    "purpose": "按 2026-07-20 真实 API 就绪审计完成全部 26 项整改，使 open→scan→chat→tool→child→result→local trace 主链在失败、取消、重启和恢复场景下都返回真实、持久、可解释的状态。"
  },
  "requirements_baseline_hash": "7c323b177c05a2599e7dbb61aaa17fecee60a90237182776ffa518be8ec0d807",
  "schema_version": 1
}
```

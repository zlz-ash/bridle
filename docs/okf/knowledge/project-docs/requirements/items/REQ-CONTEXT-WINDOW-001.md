---
title: "REQ-CONTEXT-WINDOW-001"
type: "requirement"
status: "pending"
source_path: ".ai-dev/project-docs/requirements.json"
source_sha256: "9b30c781875c8b1ee4712dd4faf051024e301c483f3cc848f24dd21ad564adf6"
json_pointer: "/items/20"
audience: "machine"
tags: ["project-item", "requirement"]
---
# REQ-CONTEXT-WINDOW-001

## acceptance

[]

## dependencies

[]

## evidence_strategy

automated

## id

REQ-CONTEXT-WINDOW-001

## kind

requirement

## statement

会话原始事件必须按发生顺序完整持久化 user、assistant、tool_call 与 tool_result；模型可见的短期记忆只是同一会话原始记录的动态投影，固定系统提示与工具定义独立于该窗口但共同计入请求总 token。当前用户输入及其未闭合工具调用链必须始终受保护，只有已经闭合的旧轮次允许压缩；项目地图和当前节点信息继续以工具结果进入短期窗口，压缩摘要不得覆盖、替代或删除原始聊天历史。验收时必须以 DeepSeek 模型兼容 Tokenizer 对最终请求计数，达到阈值后仅压缩旧闭合轮次并重新计数；恢复会话后仍能重建原始工具链，相同工具读取能看到上一结果，不再发生即时 Receipt 替换；固定内容或受保护轮次本身超限时返回可识别错误，并产生不含正文、凭据的结构化日志；所有自动化测试使用假 Provider 与假 Tokenizer，禁止调用真实 AI 接口。

## status

pending

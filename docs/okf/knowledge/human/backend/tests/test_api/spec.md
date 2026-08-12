---
title: "Spec: 节点 report agent_runs 汇总统计"
type: "reference"
status: "current"
source_path: "backend/tests/test_api/spec.md"
source_sha256: "630a3428a7c219038852b5b6f5afaff16c4d7060017ff5c52c049d3ad856ebca"
audience: "human"
tags: ["project-document", "human-readable"]
---
# Spec: 节点 report agent_runs 汇总统计

## Objective

`ReportService.generate_node_report()` 已包含 `agent_runs`，但 `summary.total_runs` / `completed_runs` / `failed_runs` 仅统计 legacy `runs`，导致预算耗尽的 agent run 不在 summary 中。本 spec 让 summary 正确反映全部运行，并保留分类计数。

## Tech Stack

- Python 3.14, FastAPI, pytest + httpx AsyncClient
- 虚拟环境：`D:\Bridle\.venv\Scripts\python.exe`

## Commands

```powershell
$env:HTTP_PROXY="http://127.0.0.1:7890"; $env:HTTPS_PROXY="http://127.0.0.1:7890"
D:\Bridle\.venv\Scripts\python.exe -m pytest backend/tests/test_api/test_nodes_api.py backend/tests/test_services/test_node_agent_worker.py -q --basetemp D:\Bridle\backend\tests\.test-workspaces\report-agent-run-summary
```

## Project Structure

```
backend/src/bridle/services/report_service.py → generate_node_report() summary
backend/tests/test_api/test_nodes_api.py        → report summary 集成测试
```

## Code Style

```python
legacy_run_count = len(runs)
agent_run_count = len(agent_runs)
agent_completed_runs = sum(1 for r in agent_runs if r.get("status") == "completed")
agent_failed_runs = sum(1 for r in agent_runs if r.get("status") in _AGENT_FAILED_STATUSES)
"total_runs": legacy_run_count + agent_run_count,
"failed_runs": legacy_failed_runs + agent_failed_runs,
```

## Testing Strategy

- 测试先行：先写 report summary 断言，再改 service
- 走 `NodeAgentWorkerService.run_once` + `GET /nodes/{node_id}/report`
- 覆盖：仅 budget 耗尽 agent run；成功 agent run；summary 与 agent_runs 一致
- 必须断言 summary 字段，不能只断言 agent_runs 列表存在

## Boundaries

- **Always:** `runs` / `agent_runs` 列表结构不变；evidence 仍脱敏
- **Ask first:** 无
- **Never:** 删除 `plan.md`；改变 baseline_run 选择逻辑

## Success Criteria

1. 仅 budget 耗尽 agent run 时：`agent_run_count=1`、`agent_failed_runs=1`、`failed_runs=1`、`total_runs=1`
2. 成功 agent run 时：`agent_completed_runs=1`、`completed_runs=1`
3. `agent_runs[*].budget_report` / `replan_decision` 仍可读取
4. summary 含 `legacy_run_count`、`agent_run_count` 分类计数

## Open Questions

无（用户免 review，按 plan.md 执行）

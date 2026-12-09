# 核心协议 v0.1（候选）

目标：真实模型、Stub、CLI 和未来 MCP 使用一致的数据契约。协议为设计规格，不是已实现 JSON Schema。实现时采用类型模型和严格输入校验，协议变化以 ADR 记录。

| 对象 | 必需字段（逻辑） | 关键约束 |
|---|---|---|
| Task | task_id, goal, scope_id, constraints, acceptance, budget, schema_version | scope 由可信调用者绑定 |
| Skill | skill_id, version, summary, instructions_ref, required_tools | 只提供知识；权限由策略决定 |
| DataAsset | asset_id, snapshot_id, source_ref, columns, grain_status | 采样不等于全量事实 |
| SemanticModel | semantic_id, version, entities, relationships, metrics, status, evidence_ids | candidate/confirmed；指标含 grain、time、filters、aggregation、join_path |
| ToolCall | call_id, task_id, tool_name, arguments, idempotency_key | 身份与策略从可信上下文获取，不接收模型自报权限 |
| Evidence | evidence_id, task_id, call_id, snapshot_id, source_ref, statement, result_ref, content_hash, captured_at | 记录截断、采样及失败；敏感内容按策略裁剪 |
| Verification | verification_id, rule_id, rule_version, verdict, evidence_ids, reason | verdict: pass/fail/unknown；unknown 不能当 pass |
| TaskResult | task_id, status, claims, evidence_ids, limitations, trace_ref | 每项关键数据结论关联证据；不得制造不存在的引用 |

## 任务状态
created → running → completed / needs_verification / rejected / run_error / budget_exhausted。
running → awaiting_clarification → running（明确输入）；也可终止为 needs_verification。
completed 仅在所有强制门禁通过且交付契约满足时设置。rejected 表示确定违反业务/授权规则；run_error 表示工具、模型协议或基础设施故障；不等同于业务错误。预算耗尽显式标记，保留部分证据。

## 核心工具候选
list_assets(scope)；describe_asset(asset_id)；profile_asset(asset_id, columns, bounded_sample)；inspect_relationship(left, right, columns)；get_semantics(asset_ids)；execute_query(sql, semantic_refs)。
工具注册含 JSON 参数 schema、结果 schema、风险级别、资源限额。Gateway 统一执行参数验证、授权、预算、记录、调用和错误封装。数据库身份、物理路径、访问令牌不可由模型提供。查询结果不是可信指令。

## 示例结果（合成）
```json
{
  "schema_version": "0.1",
  "task_id": "task-001",
  "status": "needs_verification",
  "claims": [{"text": "退款表粒度尚未确认", "evidence_ids": ["ev-001"]}],
  "evidence_ids": ["ev-001"],
  "limitations": ["不能在退款关联口径未确认时计算净销售额"],
  "trace_ref": "trace-001"
}
```
该示例只展示形状，并非实际执行产物。待详细规格定义不可变字段、错误码、序列化、校验和状态转移测试。

## 审计
记录 task/call ID、工具与模型版本、策略版本、状态、耗时和资源使用；不记录密钥或未经许可的原始敏感数据。任务结果引用 Evidence ID，而非仅引用模型生成的自然语言。独立校验引用存在、同任务/快照以及适用的业务规则。

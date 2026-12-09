# 总体架构 v0.1

状态：首版总体设计（P0）。已实现的结构以代码与后续架构文档为准：[应用层](MDA_01_APPLICATION_ARCHITECTURE.md)、[MCP](P5_MCP_REFERENCE_ARCHITECTURE.md)、[专业应用](MDA_02_ARCHITECTURE.md)。

## 逻辑调用链
```mermaid
flowchart TD
  U[CLI] --> R[Agent Runtime]
  R <--> S[Skills Registry]
  R <--> C[Context and Semantic Catalog]
  R --> G[Policy and Execution Gateway]
  G --> T[Native Tool Registry]
  T --> D[Read-only Data Connector]
  D --> T
  T --> E[Evidence Store]
  E --> R
  R --> V[Verification and Result Assembly]
  V --> U
  G --> A[Audit and Budget]
  V --> A
  X[Future MCP Host] --> G
```
真实模型与 Stub 共享 Runtime 接口；MCP 入口不得绕过 Gateway。图中箭头描述调用与信息流，不代表每一步只执行一次。

## 模块职责
| 模块 | 拥有的状态/责任 | 禁止 |
|---|---|---|
| runtime | 任务循环、模型适配、预算、澄清 | 直接连数据库、修改策略 |
| skills | 技能元数据、版本、按需读取 | 授权、执行任意脚本 |
| context | 元数据、语义候选与核定定义、上下文裁剪 | 把源数据内指令视为系统指令 |
| governance | 身份/任务范围、AST 和对象白名单、限额 | 信任模型自报授权 |
| tools | 类型化参数、受控工具调用、结果封装 | 绕过 Gateway |
| connectors | 受控数据接入、只读会话 | 公开任意路径、网络与扩展访问 |
| evidence | 数据快照标识、查询来源、结果、哈希、引用 | 将 hash 当作业务正确性的证明 |
| evaluation | fixtures、回归断言、独立评分 | 访问盲测标签或泄漏答案 |
| interfaces | CLI / 后续 MCP 传输 | 重复实现门禁 |

## 运行时
逐轮构建受限上下文 → 模型提出单个结构化动作 → 对动作解析与授权 → 执行 → 记录证据 → 将安全裁剪后的结果返回模型 → 校验交付物或继续。设置最大轮次、工具调用次数、查询超时、返回行数与模型预算。所有退出路径生成明确状态。首版不要求完整可恢复执行；持久化审计与任务结果先行。

## 数据与语义
DataAsset 记录 schema、快照和来源；采样/统计作为 Evidence。推断的实体、粒度、候选键和关系标为 candidate，已确认的定义由受信配置或明确授权流程提供。指标须绑定粒度、聚合、时间列、过滤、关联路径；遇到不可消解歧义必须澄清或 needs_verification。第一版仅支持有限指标语法，不承诺通用 SQL 语义验证。

## 安全边界
以部署隔离和最小权限为基础，不能只靠字符串或 AST 检查。受控预加载数据、只读连接、允许列表、禁止任意文件/网络扫描、ATTACH/COPY/INSTALL/LOAD 等越权能力，设置进程与查询资源限制。SQL 解析失败拒绝；测试覆盖嵌套查询、间接文件读取、提示注入、预算耗尽与错误路径。配置策略不可由模型变更。外部 Agent 若可访问文件系统，MCP 不构成安全沙箱。

## 代码目录（规划，尚未创建空壳）
src/mini_data_agent/{runtime,skills,context,governance,tools,connectors,evidence,evaluation,interfaces}/
skills/；examples/；datasets/；benchmarks/；tests/。优先简单模块，出现实际需求才拆包。Python 版本与依赖锁定在实现阶段决定。

## P3 设计增量（v0.4 候选）

P1 已实现并独立验收，P2 已按 ADR-0005 有限原型集成（原始严格实时验收 NOT ACCEPTED）。P3 在现有 Runtime 与 Gateway 上扩展受控语义目录、候选关系探查、确定性指标编译与类型化交付；不绕过执行层。模型提交候选和引用，不批准定义。核定语义由可信操作方提供版本化配置，任务绑定配置哈希与数据快照；核定定义不等于当前数据满足规则。详细设计与门禁见 [P3 语义规格](../specifications/P3_SEMANTIC_LAYER.md)、[验收计划](../specifications/P3_EVALUATION_PLAN.md)。本节为候选，不表示已实现。

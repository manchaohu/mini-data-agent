# 研发路线与验收 v0.1

采用阶段门禁而非工期承诺。每阶段产出代码/文档、版本提交、运行命令与实际结果；不允许将跳过或模拟结果统计为真实模型通过。

| 阶段 | 核心工作 | 出口 |
|---|---|---|
| P0 架构与资产审计 | 核查原仓、固定上游版本、范围及协议评审 | 来源清单与 ADR；明确实现范围 |
| P1 最小执行内核 | Python 包、DuckDB 受控连接、工具注册、Gateway、Task/Evidence | Stub 端到端通过；拒绝路径、超时、错误分类有测试 |
| P2 真实模型运行 | ModelAdapter、循环、Skills、Context、CLI | 可用真实模型完成未知表探索；预算、错误、澄清测试；保存 trace |
| P3 语义与可信交付 | 受信语义配置、规则、证据引用及交付核验 | 正确指标、口径冲突、越权、证据不足案例 |
| P4 独立盲测 | 未见业务域、冻结评分协议、独立 Reviewer | 报告真实与 Stub 分开，完整记录失败与成本 |
| P5 扩展及发布 | MCP 适配、文档、示例、来源与许可审查 | 共享门禁测试；干净环境安装；发布权审查后再转 Public |

## 首次可运行里程碑 M1（P1-P3）
- 一条 CLI 命令对受控本地数据执行任务；可配置一个真实模型适配器。
- 两套合成业务数据集：开发集与独立领域评测集。不得将评测答案嵌入 prompt、skills 或 fixtures。
- 核心可独立安装；没有原研究仓/商业平台的运行依赖。
- 至少覆盖正常查询、歧义澄清、证据不足、越权、运行故障、预算耗尽和不可信数据注入。
- 回归测试必跑且零意外 skip；依赖缺失使 preflight 失败。真实模型测试独立报告；没有真实调用就不能宣称真实 Agent 成功。
- 输出结构化结果与证据，关键业务数值由独立 SQL/规则核验；错误拒绝与误放行分别统计。

## 历史工作安排（P0）
1. Kiro：核查原仓 commit、逐文件资产审计；输出迁移矩阵及 P1 可执行详细规格（不编码）。
2. Gemini：核查 Google DAK / WrenAI 上游固定版本、官方许可与调用链，提交带源码路径的架构对比。
3. ChatGPT：汇总审计，冻结 P1 契约及 ADR。Cursor/Antigravity 在冻结后实现，独立 Reviewer 依据验收规则评测。
4. 不要求所有实验在首版实现；以完整小链路优先。

本文件提出的分工与顺序是建议，不代表任何 Agent 已接单或测试已经执行。

## 当前阶段更新（2026-11-29）

- P0 定向审计与架构设计完成；P1 独立验收 80 项通过并合入。
- P2 冻结源 `7a4ff34`；131 项独立测试通过；原始五场景实时验收 NOT ACCEPTED。项目负责人批准 ADR-0005 有限研究原型集成，合入 `0ad9ae5`。原始验收结论不变。
- P3 纵切片已实现（WI-09–WI-12）：见 实现说明 (internal record, not published)、测试报告 (internal record, not published)、[ADR-0007](../adr/0007-p3-implementation-reconciliation.md)。S01–S12 是确定性门禁。L31–L35 没有密钥时保持未验证，不把 scripted 结果记成真实模型通过。
- P4 保持未见领域盲测，P5 保持 MCP/许可/发布；当前仍私有。

## 2026-11-30 — P3-H accepted baseline

P3 autonomous L31–L35: NOT ACCEPTED (1/5), retained as historical evidence. P3-H strict gates D-H01–D-H08 and H31–H35: ACCEPTED at `4c781ce`, 237 independent tests, merge `72a6bfc` via PR #4. See ADR-0010 and independent report. P4 is the next phase, not started: freeze engine, seal unseen-domain evaluation and independent labels before execution. P5 remains MCP, packaging, license and release review. No automatic public release.


## MDA-02 status (2026-12-07)

MDA-02 (open-source data capability integration and four professional apps) is implemented on `impl/mda-02-professional-agents` as a research-preview candidate, draft PR #13, awaiting one independent review (V07). Results: MDA_02_DELIVERY.md (internal record, not published). Public release stays blocked; no earlier verdict is changed.


## 2026-12-08 — positioning and 0.4.0a1

Owner decision ADR-0015: teaching and demonstration reference framework; Apache-2.0; `0.4.0a1` public preview from a sanitized export. Next stage: framework generalization (extension points, kernel expressiveness) and a runnable tutorial track, under its own stage SDD. Current state: ../STATUS.md (internal record, not published).

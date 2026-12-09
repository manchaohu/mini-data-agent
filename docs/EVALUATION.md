# Evaluation record

This page is the public summary of every evaluated stage. Each stage was evaluated against its own contract, so the results are listed side by side and never combined into one success rate. The detailed delivery reports, independent reviews and sealed evaluation material are internal engineering records and are not part of the public tree.

| Stage | What was evaluated | Verdict |
|---|---|---|
| P1 execution kernel | DuckDB gateway, SQLGlot allowlist, evidence store, deterministic stub | Independently accepted (80 tests) |
| P2 model runtime | Dynamic tool loop, skills, bounded context, real OpenAI-compatible endpoint | Strict review **NOT ACCEPTED** (profile delivery incomplete); kept as a limited prototype (ADR-0005) |
| P3 semantic layer, autonomous | Five live autonomous semantic tasks (L31–L35) | **NOT ACCEPTED, 1/5** |
| P3-H execution modes | autonomous / hybrid / workflow; H31–H35 and D-H01–D-H08 | Independently accepted, 5/5 (development domains only; not a generalization claim, see P4) |
| P4 unseen-domain blind batch | 18 sealed cases, independent scoring | **Strict NOT ACCEPTED, 15/18**. Workflow 9/9 with zero model calls, autonomous 3/3, hybrid 3/6 (two safe non-completions, one runner interruption). These tasks are now exposed and cannot be reused as a blind test. |
| P5-B MCP adapter | Six read-only tools over one bound workspace, official SDK and Inspector | Independently accepted (24/24 MCP matrix) |
| MDA-01 application layer | Importer, Data Explorer, Trusted BI, `mda` CLI, Streamlit pages | Independently reviewed and accepted as a research prototype |
| MDA-02 professional apps | Data quality, diagnosis, SQL Advisor, Semantic Assistant on real open-source libraries | Three independent review rounds (5 major findings fixed); accepted as a research prototype. Real-model efficacy not measured in this stage |

## What the evidence supports

- Deterministic, governed paths (workflow mode, Trusted BI, the quality and diagnosis apps without a model) are the reliable part of the framework.
- Autonomous model control did not pass its strict gates. Treat the autonomous and hybrid modes as teaching material about failure and containment, not as a capability claim.
- All experiment data is synthetic, with faults planted by the developers. Real-model runs used one provider and small samples, so nothing here estimates accuracy on unknown data.
- No production security, sandbox, multi-user isolation or prompt-injection immunity is claimed. See [guides/KNOWN_LIMITATIONS.md](guides/KNOWN_LIMITATIONS.md).

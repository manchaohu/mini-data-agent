# ADR-0010 — P3-H accepted integration

Status: Accepted, 2026-11-30. The owner delegated the PR #4 integration decision to the architecture reviewer.

- Frozen implementation: `4c781ceda946e0da006f623777bdb23ac2bb407a`.
- Reviewed archive head: `2e2dd1954c3f2434934595537cdc9648ac063e6d`. GitHub comparison confirms documentation-only changes after the implementation freeze.
- Independent acceptance: report (internal record, not published) and suite summary (internal record, not published). 237 tests, D-H01–D-H08 pass; H32–H34 zero-model workflow contracts pass; H31 and H35 real hybrid contracts pass, including all six H35 dimensions. Strict P3-H ACCEPTED.
- PR #4 merged into main at `72a6bfc19b65a80d166871d60cab28dcf1372eba`, preserving history. PR #3 is now closed/marked merged by GitHub through the shared ancestry; its historical autonomous verdict NOT ACCEPTED (L31–L35 1/5) is unchanged. P2 ADR-0005 exception is unchanged. No separate merge or rerun of PR #3.

Decision: accept the task-bound hybrid architecture as the next reference implementation baseline. Keep explicit execution modes, shared controlled execution, evidence, and candidate/confirmed semantic boundary. Historical L versus H single-run comparisons are descriptive and use different execution contracts; zero-model workflow does not demonstrate autonomous intelligence. The real hybrid gates demonstrate bounded tasks in the tested synthetic datasets and provider configuration, not general reliability or injection immunity. Independent report and suite were read and checked against repository metadata by the architecture reviewer; tests and live runs were performed by the independent reviewer, not rerun in this integration step.

P4 remains a separate unopened implementation/evaluation phase: predeclare unseen-domain fixtures and scoring, freeze the evaluated engine, isolate gold and test inputs, compare execution modes only within their supported contracts, and retain failures. Do not claim production readiness, general semantic correctness, multi-provider robustness or publication readiness. P5 licensing, clean packaging and MCP/public release remain pending; repository stays private.

# ADR-0002: Source reuse and P1 boundary
Status: Proposed for review, 2026-11-29. Refines ADR-0001; not a production security claim.

Evidence: P0_UPSTREAM_AUDIT.md and P0_ASSET_AUDIT.md. DAK and current Wren both integrate external agents; Wren license differs by path. Old demos are Stub mechanisms and contain domain coupling and compatibility fallback.

Decision: implement fresh native-only DuckDB core, no direct old/upstream code import. Carry forward design invariants and independently authored test cases. First slice uses a generated dedicated database, a single trusted scope, and a bounded Stub tool plan. SQL allowlist + native controls, fail closed. No fallback, no cache, no resumability, no unverified semantics as fact. Use P1_EXECUTION_KERNEL.md as implementation candidate. P2 real-model adapter remains essential before calling project a real Data Agent.

Alternatives: copy old labs (coupling, fallback, ownership review); wrap Wren (valuable later but hides minimal control plane); implement generic runtime first (harder to isolate deterministic defects). Reconsider after P1 evidence. Original source license not frozen; no LICENSE until review. Full upstream live comparison and old test-by-test provenance audit deferred, not represented as complete.

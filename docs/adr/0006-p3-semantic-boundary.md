# ADR-0006: bounded semantic layer before general ontology

Status: Proposed for P3, 2026-11-29.

Decision: build a small versioned JSON semantic catalog, separate evidence-backed candidate proposals from operator-confirmed definitions, and deterministically compile a restricted additive metric grammar over declared entities/keys/relationships. Current-snapshot rule verification remains separate from semantic approval. Use the existing gateway, read-only worker, snapshot, budgets and evidence; add typed profile/metric/candidate result contracts. No model approval or source writes. The model selects intent/actions/evidence rather than generating an authoritative metric definition or repeating structured metadata.

Initial vertical domain is synthetic commerce sale lines / refund events; integer minor units, explicit eligibility and settled refunds, one-to-many fanout safe. P2 profile-delivery residual becomes an explicit P3 gate. Existing historical P2 NOT ACCEPTED is not changed. S01–S12 and L31–L35 predeclare acceptance before implementation.

Alternatives: all-purpose ontology/knowledge graph (too broad for reference implementation); delegate metric formulas and SQL entirely to model (cannot reliably establish approved business semantics); import full third-party semantic engine (coupling, licensing and scope); hardcode business domain into runtime (invalid reference architecture). Choose finite domain-independent contracts and compiler with clear limits; P4 tests new domains, P5 evaluates extension/MCP/publication. No production security, broad ontology reasoning or general semantic correctness claim.

"""Graph schema shared by the canonical store and every fork.

Layers:
  A  Ontology   Concept, Table, Column, MetricDef, JoinRule
  B  Reality    TableStats, ColumnProfile, JoinTelemetry, UnitSignature
  C  Code       SourceFile, Function, BasicBlock, AuthGuard, StateMutation,
                ErrorSink, OpaqueRegion, HttpRoute
  D  Workflow   WorkflowSpec, WorkflowState, ResourceLock, ExternalEffect,
                RaceWitness
  E  Skills     AgentSkill, MissingRef, RepairPatch
  P  Proposals  ProposedQuery (fork-only)

Every statement here was run against relate-db 1.4.0.
"""

SCHEMA_STATEMENTS = [
    "CREATE CONSTRAINT fp_uid IF NOT EXISTS FOR (n:FP) REQUIRE n.uid IS UNIQUE",
    "CREATE CONSTRAINT profile_null_type IF NOT EXISTS FOR (p:ColumnProfile) REQUIRE p.null_ratio IS :: FLOAT",
    "CREATE CONSTRAINT join_fanout_type IF NOT EXISTS FOR (j:JoinTelemetry) REQUIRE j.fanout_max IS :: FLOAT",
    "CREATE CONSTRAINT effect_idem_type IF NOT EXISTS FOR (e:ExternalEffect) REQUIRE e.idempotent IS :: BOOLEAN",
    "CREATE RANGE INDEX idx_fn_file IF NOT EXISTS FOR (f:Function) ON (f.file_path)",
    "CREATE RANGE INDEX idx_bb_fn IF NOT EXISTS FOR (b:BasicBlock) ON (b.fn_uid)",
    "CREATE RANGE INDEX idx_skill_status IF NOT EXISTS FOR (s:AgentSkill) ON (s.status)",
    "CREATE RANGE INDEX idx_metric_dep IF NOT EXISTS FOR (m:MetricDef) ON (m.is_deprecated)",
    "CREATE TEXT INDEX idx_fn_symbol IF NOT EXISTS FOR (f:Function) ON (f.symbol)",
    "CREATE TEXT INDEX idx_column_fqn IF NOT EXISTS FOR (c:Column) ON (c.fqn)",
    "CREATE FULLTEXT INDEX ft_semantic IF NOT EXISTS FOR (n:MetricDef|Concept|AgentSkill) ON EACH [n.name, n.description]",
]

import os

# 384 matches all-MiniLM-L6-v2 when the optional sentence-transformers
# embedder is selected; the built-in hashing embedder uses 256.
VECTOR_DIMENSIONS = 384 if os.environ.get("FORKPROOF_EMBEDDER") == "st" else 256


def vector_index_statement(dimensions: int = VECTOR_DIMENSIONS) -> str:
    return (
        "CREATE VECTOR INDEX vec_metric IF NOT EXISTS FOR (m:MetricDef) ON (m.embedding) "
        "WITH [m.is_deprecated] "
        f"OPTIONS {{indexConfig: {{`vector.dimensions`: {dimensions}, `vector.similarity_function`: 'cosine'}}}}"
    )


SCHEMA_STATEMENTS.append(vector_index_statement())

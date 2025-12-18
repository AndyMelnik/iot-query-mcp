"""Pydantic models for IoT Query MCP Server.

Defines typed schemas for all request/response objects.
"""

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


# ============================================================================
# Enums
# ============================================================================

class ConnectionStatus(str, Enum):
    """Database connection status."""
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    ERROR = "error"


class PolicyAction(str, Enum):
    """Firewall policy action."""
    ALLOW = "allow"
    BLOCK = "block"
    WARN = "warn"


class QueryStatus(str, Enum):
    """Query execution status."""
    SUCCESS = "success"
    ERROR = "error"
    BLOCKED = "blocked"
    TIMEOUT = "timeout"


class ConfidenceLevel(str, Enum):
    """NL→SQL confidence level."""
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


# ============================================================================
# Database Models
# ============================================================================

class ColumnInfo(BaseModel):
    """Column information."""
    name: str
    data_type: str
    is_nullable: bool = True
    default_value: str | None = None
    comment: str | None = None
    is_primary_key: bool = False
    is_foreign_key: bool = False
    references: str | None = None  # "schema.table.column" if FK


class ConstraintInfo(BaseModel):
    """Constraint information."""
    name: str
    constraint_type: str  # PRIMARY KEY, FOREIGN KEY, UNIQUE, CHECK
    columns: list[str]
    references_table: str | None = None
    references_columns: list[str] | None = None


class IndexInfo(BaseModel):
    """Index information."""
    name: str
    columns: list[str]
    is_unique: bool = False
    is_primary: bool = False


class TableInfo(BaseModel):
    """Table basic information."""
    schema_name: str
    table_name: str
    table_type: str = "table"  # table, view, materialized view
    comment: str | None = None
    row_estimate: int | None = None


class TableDescription(BaseModel):
    """Full table description with columns, constraints, and statistics."""
    schema_name: str
    table_name: str
    table_type: str = "table"
    comment: str | None = None
    columns: list[ColumnInfo] = Field(default_factory=list)
    constraints: list[ConstraintInfo] = Field(default_factory=list)
    indexes: list[IndexInfo] = Field(default_factory=list)
    row_estimate: int | None = None
    is_safe_to_query: bool = True


class SchemaInfo(BaseModel):
    """Schema information."""
    schema_name: str
    comment: str | None = None
    table_count: int = 0


class Relationship(BaseModel):
    """Foreign key relationship between tables."""
    constraint_name: str
    source_schema: str
    source_table: str
    source_columns: list[str]
    target_schema: str
    target_table: str
    target_columns: list[str]


class SchemaGraph(BaseModel):
    """Schema graph with tables as nodes and FK as edges."""
    schema_name: str
    nodes: list[TableInfo]
    edges: list[Relationship]


# ============================================================================
# Connection Models
# ============================================================================

class DatabaseConfig(BaseModel):
    """Database configuration."""
    host: str
    port: int = 5432
    database: str
    user: str
    sslmode: str = "require"
    schemas_allowlist: list[str] = Field(default_factory=list)


class ConnectionResult(BaseModel):
    """Result of database connection attempt."""
    status: ConnectionStatus
    db_version: str | None = None
    server_time: datetime | None = None
    allowed_schemas: list[str] = Field(default_factory=list)
    limits: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None


class DisconnectResult(BaseModel):
    """Result of database disconnection."""
    status: ConnectionStatus
    message: str


# ============================================================================
# Query Models
# ============================================================================

class QueryContext(BaseModel):
    """Context for NL→SQL generation."""
    schemas: list[str] | None = None
    tables: list[str] | None = None
    time_range: str | None = None  # e.g., "last 7 days"
    additional_context: str | None = None


class QueryMetrics(BaseModel):
    """Query execution metrics."""
    elapsed_ms: float
    rows_returned: int
    rows_truncated: bool = False
    bytes_returned: int | None = None


class QueryResult(BaseModel):
    """Result of SQL query execution."""
    status: QueryStatus
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    metrics: QueryMetrics | None = None
    query_fingerprint: str | None = None
    error_message: str | None = None
    error_code: str | None = None


class SampleData(BaseModel):
    """Sample data from a table."""
    schema_name: str
    table_name: str
    columns: list[str]
    rows: list[list[Any]]
    total_sampled: int
    limit_applied: int


# ============================================================================
# Firewall Models
# ============================================================================

class FirewallCheck(BaseModel):
    """Result of SQL firewall check."""
    action: PolicyAction
    sql: str
    modified_sql: str | None = None  # If LIMIT was auto-added
    violations: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    tables_accessed: list[str] = Field(default_factory=list)
    complexity_score: int | None = None


class ErrorExplanation(BaseModel):
    """Human-readable error explanation."""
    error_type: str  # "policy_violation", "syntax_error", "semantic_error", "timeout"
    original_error: str
    explanation: str
    suggestions: list[str] = Field(default_factory=list)
    is_retryable: bool = False


# ============================================================================
# NL→SQL Models
# ============================================================================

class SqlDraft(BaseModel):
    """Generated SQL draft from natural language."""
    sql: str
    confidence: ConfidenceLevel
    assumptions: list[str] = Field(default_factory=list)
    tables_used: list[str] = Field(default_factory=list)
    safety_notes: list[str] = Field(default_factory=list)
    schema_context_used: str | None = None


class SqlFixAttempt(BaseModel):
    """SQL fix attempt result."""
    attempt_number: int
    original_sql: str
    fixed_sql: str
    error_fixed: str
    success: bool


# ============================================================================
# Interpreter Models
# ============================================================================

class KeyMetric(BaseModel):
    """Key metric extracted from query result."""
    name: str
    value: Any
    unit: str | None = None
    context: str | None = None


class DataQualityNote(BaseModel):
    """Data quality note for interpretation."""
    type: str  # "truncation", "null_values", "sampling", "time_range"
    message: str


class Interpretation(BaseModel):
    """Interpretation of query results."""
    answer_summary: str
    key_metrics: list[KeyMetric] = Field(default_factory=list)
    data_quality_notes: list[DataQualityNote] = Field(default_factory=list)
    trends: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)


class FinalAnswer(BaseModel):
    """Final answer from the query() orchestrator."""
    question: str
    answer: str
    sql_used: str | None = None
    interpretation: Interpretation | None = None
    data_preview: list[dict[str, Any]] | None = None
    repro_steps: list[str] = Field(default_factory=list)
    metrics: QueryMetrics | None = None
    status: QueryStatus


# ============================================================================
# MSchema Format
# ============================================================================

class MSchemaColumn(BaseModel):
    """Column representation in MSchema format."""
    name: str
    type: str
    nullable: bool = True
    comment: str | None = None
    examples: list[str] = Field(default_factory=list)
    is_pk: bool = False
    is_fk: bool = False
    fk_ref: str | None = None


class MSchemaTable(BaseModel):
    """Table representation in MSchema format."""
    schema_name: str
    table_name: str
    comment: str | None = None
    columns: list[MSchemaColumn] = Field(default_factory=list)
    primary_key: list[str] = Field(default_factory=list)
    foreign_keys: list[dict[str, Any]] = Field(default_factory=list)


class MSchemaContext(BaseModel):
    """Full schema context in MSchema format for NL→SQL."""
    dialect: str = "postgresql"
    tables: list[MSchemaTable] = Field(default_factory=list)
    relationships: list[Relationship] = Field(default_factory=list)

    def to_prompt_string(self) -> str:
        """Convert to text format for LLM prompt."""
        lines = [f"Database dialect: {self.dialect}", "", "### Tables:"]
        
        for table in self.tables:
            lines.append(f"\n## {table.schema_name}.{table.table_name}")
            if table.comment:
                lines.append(f"-- {table.comment}")
            lines.append("Columns:")
            
            for col in table.columns:
                pk_marker = " [PK]" if col.is_pk else ""
                fk_marker = f" [FK → {col.fk_ref}]" if col.is_fk and col.fk_ref else ""
                null_marker = " NULL" if col.nullable else " NOT NULL"
                comment = f" -- {col.comment}" if col.comment else ""
                examples = f" (examples: {', '.join(col.examples[:3])})" if col.examples else ""
                lines.append(f"  - {col.name}: {col.type}{null_marker}{pk_marker}{fk_marker}{comment}{examples}")
            
            if table.primary_key:
                lines.append(f"Primary Key: ({', '.join(table.primary_key)})")
        
        if self.relationships:
            lines.append("\n### Relationships:")
            for rel in self.relationships:
                src = f"{rel.source_schema}.{rel.source_table}.{', '.join(rel.source_columns)}"
                tgt = f"{rel.target_schema}.{rel.target_table}.{', '.join(rel.target_columns)}"
                lines.append(f"  - {src} → {tgt}")
        
        return "\n".join(lines)


"""SQL query executor with metrics and safety checks."""

import hashlib
import time
from typing import Any

import asyncpg
import structlog

from ..config import get_settings
from ..models import (
    ErrorExplanation,
    QueryMetrics,
    QueryResult,
    QueryStatus,
)
from .connection import DatabaseManager

logger = structlog.get_logger(__name__)


class QueryExecutor:
    """Executes SQL queries with metrics collection and error handling."""
    
    def __init__(self, db: DatabaseManager):
        self.db = db
        self._settings = get_settings()
    
    def _compute_fingerprint(self, sql: str) -> str:
        """Compute a fingerprint for the query (for logging/caching)."""
        # Simple hash-based fingerprint
        return hashlib.sha256(sql.encode()).hexdigest()[:12]
    
    def _serialize_value(self, value: Any) -> Any:
        """Serialize a value for JSON output."""
        if value is None:
            return None
        if isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, (list, tuple)):
            return [self._serialize_value(v) for v in value]
        if isinstance(value, dict):
            return {k: self._serialize_value(v) for k, v in value.items()}
        # Convert datetime, UUID, Decimal, etc. to string
        return str(value)
    
    async def execute(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None
    ) -> QueryResult:
        """
        Execute a SQL query and return structured results.
        
        Args:
            sql: SQL query to execute (must be SELECT)
            params: Query parameters (named)
            timeout: Optional timeout in seconds
            
        Returns:
            QueryResult with data and metrics
        """
        if not self.db.is_connected:
            return QueryResult(
                status=QueryStatus.ERROR,
                error_message="Database not connected"
            )
        
        fingerprint = self._compute_fingerprint(sql)
        max_rows = self._settings.database.max_limit
        
        start_time = time.perf_counter()
        
        try:
            # Convert named params to positional if needed
            param_list = list(params.values()) if params else None
            
            # Execute query
            rows = await self.db.execute(
                sql,
                param_list,
                timeout=timeout or (self._settings.database.statement_timeout_ms / 1000)
            )
            
            elapsed_ms = (time.perf_counter() - start_time) * 1000
            
            # Check if truncated
            truncated = len(rows) >= max_rows
            
            # Extract columns from first row
            columns = list(rows[0].keys()) if rows else []
            
            # Convert rows to list of lists
            data = [
                [self._serialize_value(row[col]) for col in columns]
                for row in rows[:max_rows]
            ]
            
            logger.info(
                "query_executed",
                fingerprint=fingerprint,
                rows=len(data),
                elapsed_ms=round(elapsed_ms, 2),
                truncated=truncated
            )
            
            return QueryResult(
                status=QueryStatus.SUCCESS,
                columns=columns,
                rows=data,
                metrics=QueryMetrics(
                    elapsed_ms=round(elapsed_ms, 2),
                    rows_returned=len(data),
                    rows_truncated=truncated
                ),
                query_fingerprint=fingerprint
            )
            
        except asyncpg.QueryCanceledError:
            elapsed_ms = (time.perf_counter() - start_time) * 1000
            logger.warning("query_timeout", fingerprint=fingerprint, elapsed_ms=elapsed_ms)
            
            return QueryResult(
                status=QueryStatus.TIMEOUT,
                error_message="Query exceeded timeout limit",
                error_code="TIMEOUT",
                query_fingerprint=fingerprint
            )
            
        except asyncpg.PostgresError as e:
            elapsed_ms = (time.perf_counter() - start_time) * 1000
            logger.error(
                "query_error",
                fingerprint=fingerprint,
                error=str(e),
                error_code=getattr(e, 'sqlstate', None)
            )
            
            return QueryResult(
                status=QueryStatus.ERROR,
                error_message=str(e),
                error_code=getattr(e, 'sqlstate', None),
                query_fingerprint=fingerprint
            )
            
        except Exception as e:
            elapsed_ms = (time.perf_counter() - start_time) * 1000
            logger.error("query_unexpected_error", fingerprint=fingerprint, error=str(e))
            
            return QueryResult(
                status=QueryStatus.ERROR,
                error_message=f"Unexpected error: {str(e)}",
                query_fingerprint=fingerprint
            )
    
    def explain_error(self, sql: str, error: str, error_code: str | None = None) -> ErrorExplanation:
        """
        Generate a human-readable explanation of a query error.
        
        Args:
            sql: The SQL that failed
            error: The error message
            error_code: PostgreSQL error code (sqlstate)
            
        Returns:
            ErrorExplanation with friendly message and suggestions
        """
        # PostgreSQL error code mappings
        error_explanations = {
            "42601": {
                "type": "syntax_error",
                "explanation": "There's a syntax error in the SQL query.",
                "suggestions": [
                    "Check for missing or extra parentheses, quotes, or commas",
                    "Verify keyword spelling (SELECT, FROM, WHERE, etc.)",
                    "Ensure string values are properly quoted"
                ],
                "retryable": True
            },
            "42P01": {
                "type": "undefined_table",
                "explanation": "The specified table or view does not exist.",
                "suggestions": [
                    "Verify the table name and schema",
                    "Check that you're querying from allowed schemas",
                    "The table might be named differently"
                ],
                "retryable": True
            },
            "42703": {
                "type": "undefined_column",
                "explanation": "The specified column does not exist in the table.",
                "suggestions": [
                    "Check column name spelling",
                    "Verify the column exists in the specified table",
                    "Column names are case-sensitive in quoted form"
                ],
                "retryable": True
            },
            "42501": {
                "type": "permission_denied",
                "explanation": "Permission denied to access this table or perform this operation.",
                "suggestions": [
                    "This table may not be in the allowed schemas",
                    "Only SELECT queries on allowed schemas are permitted"
                ],
                "retryable": False
            },
            "57014": {
                "type": "timeout",
                "explanation": "The query took too long and was cancelled.",
                "suggestions": [
                    "Add more specific filters to reduce data scanned",
                    "Use LIMIT to restrict result size",
                    "Simplify complex JOINs or subqueries"
                ],
                "retryable": True
            },
            "25006": {
                "type": "read_only_violation",
                "explanation": "Write operations are not allowed.",
                "suggestions": [
                    "Only SELECT queries are permitted",
                    "INSERT, UPDATE, DELETE are blocked"
                ],
                "retryable": False
            }
        }
        
        # Check for known error codes
        if error_code and error_code in error_explanations:
            info = error_explanations[error_code]
            return ErrorExplanation(
                error_type=info["type"],
                original_error=error,
                explanation=info["explanation"],
                suggestions=info["suggestions"],
                is_retryable=info["retryable"]
            )
        
        # Pattern-based detection for common errors
        error_lower = error.lower()
        
        if "permission denied" in error_lower:
            return ErrorExplanation(
                error_type="permission_denied",
                original_error=error,
                explanation="Access to this resource is not permitted.",
                suggestions=["Only allowed schemas can be queried"],
                is_retryable=False
            )
        
        if "does not exist" in error_lower:
            if "column" in error_lower:
                return ErrorExplanation(
                    error_type="undefined_column",
                    original_error=error,
                    explanation="A referenced column was not found.",
                    suggestions=["Verify column names match the table schema"],
                    is_retryable=True
                )
            elif "relation" in error_lower or "table" in error_lower:
                return ErrorExplanation(
                    error_type="undefined_table",
                    original_error=error,
                    explanation="The table or view was not found.",
                    suggestions=["Check table name and schema qualifier"],
                    is_retryable=True
                )
        
        if "syntax error" in error_lower:
            return ErrorExplanation(
                error_type="syntax_error",
                original_error=error,
                explanation="There's a syntax error in the SQL.",
                suggestions=["Review SQL syntax near the indicated position"],
                is_retryable=True
            )
        
        # Generic fallback
        return ErrorExplanation(
            error_type="unknown",
            original_error=error,
            explanation="An error occurred while executing the query.",
            suggestions=[
                "Review the query for correctness",
                "Ensure all referenced tables and columns exist"
            ],
            is_retryable=True
        )

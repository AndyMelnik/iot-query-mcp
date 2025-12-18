"""SQL Firewall with AST-based analysis using sqlglot.

Implements security checks and query validation for read-only access.
"""

import re
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError
import structlog

from ..models import FirewallCheck, PolicyAction
from .policy import SecurityPolicy

logger = structlog.get_logger(__name__)


class SQLFirewall:
    """
    SQL Firewall that validates queries using AST analysis.
    
    Features:
    - Statement type validation (only SELECT allowed)
    - Keyword blocking
    - Schema/table access control
    - Complexity limits (joins, CTEs, subqueries)
    - Automatic LIMIT injection
    - SELECT * detection
    """
    
    def __init__(self, policy: SecurityPolicy | None = None):
        self.policy = policy or SecurityPolicy.from_config()
    
    def check(self, sql: str) -> FirewallCheck:
        """
        Validate SQL query against security policy.
        
        Args:
            sql: SQL query to validate
            
        Returns:
            FirewallCheck with action (ALLOW/BLOCK/WARN) and details
        """
        violations: list[str] = []
        warnings: list[str] = []
        tables_accessed: list[str] = []
        modified_sql: str | None = None
        
        # Normalize SQL
        sql_normalized = sql.strip()
        sql_lower = sql_normalized.lower()
        
        # Check for multiple statements
        if self._has_multiple_statements(sql_normalized):
            violations.append("Multiple statements are not allowed. Use single SELECT query.")
            return FirewallCheck(
                action=PolicyAction.BLOCK,
                sql=sql,
                violations=violations
            )
        
        # Check for blocked keywords (pre-parse check)
        keyword_violations = self._check_blocked_keywords(sql_lower)
        if keyword_violations:
            violations.extend(keyword_violations)
            return FirewallCheck(
                action=PolicyAction.BLOCK,
                sql=sql,
                violations=violations
            )
        
        # Parse SQL with sqlglot
        try:
            parsed = sqlglot.parse_one(sql_normalized, dialect="postgres")
        except ParseError as e:
            violations.append(f"SQL syntax error: {str(e)}")
            return FirewallCheck(
                action=PolicyAction.BLOCK,
                sql=sql,
                violations=violations
            )
        
        # Check statement type
        if not self._is_select_statement(parsed):
            violations.append("Only SELECT statements are allowed.")
            return FirewallCheck(
                action=PolicyAction.BLOCK,
                sql=sql,
                violations=violations
            )
        
        # Extract and check tables
        tables_accessed = self._extract_tables(parsed)
        table_violations = self._check_table_access(tables_accessed)
        violations.extend(table_violations)
        
        # Check complexity
        complexity = self._analyze_complexity(parsed)
        complexity_violations = self._check_complexity(complexity)
        violations.extend(complexity_violations)
        
        # Check for SELECT *
        if self._has_select_star(parsed):
            if self.policy.block_select_star:
                violations.append("SELECT * is not allowed. Please specify column names.")
            else:
                warnings.append("SELECT * may return many columns. Consider specifying needed columns.")
        
        # Check for LIMIT
        has_limit, limit_value = self._get_limit(parsed)
        if not has_limit and self.policy.require_limit:
            # Auto-add LIMIT
            modified_sql = self._add_limit(parsed, self.policy.default_limit)
            warnings.append(f"Added LIMIT {self.policy.default_limit} to query.")
        elif has_limit and limit_value and limit_value > self.policy.max_limit:
            # Enforce max limit
            modified_sql = self._replace_limit(parsed, self.policy.max_limit)
            warnings.append(f"Reduced LIMIT from {limit_value} to {self.policy.max_limit}.")
        
        # Check for cartesian joins (cross join without conditions)
        if self._has_cartesian_join(parsed):
            warnings.append("Query contains potential cartesian join. Consider adding JOIN conditions.")
        
        if violations:
            return FirewallCheck(
                action=PolicyAction.BLOCK,
                sql=sql,
                violations=violations,
                warnings=warnings,
                tables_accessed=tables_accessed,
                complexity_score=complexity.get("total", 0)
            )
        
        return FirewallCheck(
            action=PolicyAction.ALLOW if not warnings else PolicyAction.WARN,
            sql=sql,
            modified_sql=modified_sql,
            warnings=warnings,
            tables_accessed=tables_accessed,
            complexity_score=complexity.get("total", 0)
        )
    
    def _has_multiple_statements(self, sql: str) -> bool:
        """Check if SQL contains multiple statements."""
        # Try parsing as multiple statements
        try:
            statements = list(sqlglot.parse(sql, dialect="postgres"))
            return len(statements) > 1
        except Exception:
            # Fallback: check for semicolon not in string
            # This is a simple heuristic
            clean_sql = re.sub(r"'[^']*'", "", sql)  # Remove string literals
            clean_sql = re.sub(r'"[^"]*"', "", clean_sql)  # Remove quoted identifiers
            return ";" in clean_sql.rstrip(";").strip()
    
    def _check_blocked_keywords(self, sql_lower: str) -> list[str]:
        """Check for blocked SQL keywords."""
        violations = []
        
        # Tokenize to avoid false positives in strings/identifiers
        # Simple word boundary check
        for keyword in self.policy.deny_keywords:
            pattern = rf'\b{re.escape(keyword)}\b'
            if re.search(pattern, sql_lower):
                violations.append(f"Blocked keyword detected: {keyword.upper()}")
        
        return violations
    
    def _is_select_statement(self, parsed: exp.Expression) -> bool:
        """Check if the parsed statement is a SELECT (including WITH...SELECT)."""
        if isinstance(parsed, exp.Select):
            return True
        if isinstance(parsed, exp.Union):
            return True
        if isinstance(parsed, exp.Intersect):
            return True
        if isinstance(parsed, exp.Except):
            return True
        # Handle CTE (WITH ... SELECT)
        if hasattr(parsed, 'this'):
            return self._is_select_statement(parsed.this)
        return False
    
    def _extract_tables(self, parsed: exp.Expression) -> list[str]:
        """Extract all table references from the query."""
        tables = []
        
        for table in parsed.find_all(exp.Table):
            schema = table.db or ""
            name = table.name
            if schema:
                tables.append(f"{schema}.{name}")
            else:
                tables.append(name)
        
        return list(set(tables))
    
    def _check_table_access(self, tables: list[str]) -> list[str]:
        """Check if all accessed tables are allowed."""
        violations = []
        
        for table in tables:
            if "." in table:
                schema, table_name = table.split(".", 1)
            else:
                schema = None
                table_name = table
            
            # Check system catalogs
            if schema and schema.lower() in ("pg_catalog", "information_schema"):
                if self.policy.block_system_catalogs:
                    if not self.policy.is_system_view_allowed(schema, table_name):
                        violations.append(
                            f"Access to system catalog '{table}' is blocked."
                        )
            elif schema and not self.policy.is_schema_allowed(schema):
                violations.append(
                    f"Schema '{schema}' is not in the allowed list. "
                    f"Allowed schemas: {', '.join(self.policy.allowed_schemas)}"
                )
        
        return violations
    
    def _analyze_complexity(self, parsed: exp.Expression) -> dict[str, int]:
        """Analyze query complexity metrics."""
        metrics = {
            "joins": 0,
            "ctes": 0,
            "subqueries": 0,
            "depth": 0,
            "total": 0
        }
        
        # Count JOINs
        metrics["joins"] = len(list(parsed.find_all(exp.Join)))
        
        # Count CTEs
        for with_clause in parsed.find_all(exp.With):
            metrics["ctes"] += len(list(with_clause.find_all(exp.CTE)))
        
        # Count subqueries (SELECT within SELECT)
        def count_subqueries(node: exp.Expression, depth: int = 0) -> tuple[int, int]:
            count = 0
            max_depth = depth
            
            for child in node.iter_expressions():
                if isinstance(child, exp.Subquery):
                    count += 1
                    sub_count, sub_depth = count_subqueries(child, depth + 1)
                    count += sub_count
                    max_depth = max(max_depth, sub_depth)
                else:
                    sub_count, sub_depth = count_subqueries(child, depth)
                    count += sub_count
                    max_depth = max(max_depth, sub_depth)
            
            return count, max_depth
        
        subq_count, depth = count_subqueries(parsed)
        metrics["subqueries"] = subq_count
        metrics["depth"] = depth
        
        # Total complexity score
        metrics["total"] = (
            metrics["joins"] * 2 +
            metrics["ctes"] * 3 +
            metrics["subqueries"] * 4 +
            metrics["depth"] * 2
        )
        
        return metrics
    
    def _check_complexity(self, complexity: dict[str, int]) -> list[str]:
        """Check complexity against policy limits."""
        violations = []
        
        if complexity["joins"] > self.policy.max_joins:
            violations.append(
                f"Query has {complexity['joins']} JOINs, exceeding limit of {self.policy.max_joins}."
            )
        
        if complexity["ctes"] > self.policy.max_cte:
            violations.append(
                f"Query has {complexity['ctes']} CTEs, exceeding limit of {self.policy.max_cte}."
            )
        
        if complexity["subqueries"] > self.policy.max_subqueries:
            violations.append(
                f"Query has {complexity['subqueries']} subqueries, exceeding limit of {self.policy.max_subqueries}."
            )
        
        if complexity["depth"] > self.policy.max_depth:
            violations.append(
                f"Query nesting depth is {complexity['depth']}, exceeding limit of {self.policy.max_depth}."
            )
        
        return violations
    
    def _has_select_star(self, parsed: exp.Expression) -> bool:
        """Check if query uses SELECT *."""
        for star in parsed.find_all(exp.Star):
            return True
        return False
    
    def _get_limit(self, parsed: exp.Expression) -> tuple[bool, int | None]:
        """Get LIMIT value from query."""
        for limit in parsed.find_all(exp.Limit):
            if limit.expression:
                try:
                    return True, int(limit.expression.this)
                except (ValueError, AttributeError):
                    return True, None
            return True, None
        return False, None
    
    def _add_limit(self, parsed: exp.Expression, limit_value: int) -> str:
        """Add LIMIT clause to query."""
        # Create a new LIMIT expression
        limited = parsed.copy()
        
        # Find the outermost SELECT and add LIMIT
        if isinstance(limited, exp.Select):
            limited.set("limit", exp.Limit(this=exp.Literal.number(limit_value)))
        else:
            # For UNION, etc., wrap appropriately
            pass
        
        return limited.sql(dialect="postgres")
    
    def _replace_limit(self, parsed: exp.Expression, limit_value: int) -> str:
        """Replace LIMIT clause with new value."""
        modified = parsed.copy()
        
        for limit in modified.find_all(exp.Limit):
            limit.set("expression", exp.Literal.number(limit_value))
            break
        
        return modified.sql(dialect="postgres")
    
    def _has_cartesian_join(self, parsed: exp.Expression) -> bool:
        """Detect potential cartesian/cross joins."""
        for join in parsed.find_all(exp.Join):
            # Check for CROSS JOIN
            if join.kind and "cross" in str(join.kind).lower():
                return True
            
            # Check for implicit cartesian (no ON/USING clause)
            if not join.args.get("on") and not join.args.get("using"):
                # Could be an implicit cross join in FROM clause
                return True
        
        return False
    
    def validate_and_modify(self, sql: str) -> tuple[str, FirewallCheck]:
        """
        Validate and potentially modify SQL for safe execution.
        
        Returns:
            Tuple of (possibly modified SQL, FirewallCheck result)
        """
        check = self.check(sql)
        
        if check.action == PolicyAction.BLOCK:
            return sql, check
        
        # Return modified SQL if available
        final_sql = check.modified_sql or sql
        return final_sql, check

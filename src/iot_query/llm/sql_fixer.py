"""SQL Fixer - repairs broken SQL queries.

Implements sql_fix with retry logic for automatic error correction.
"""

import re

import structlog

from ..config import get_settings
from ..models import MSchemaContext, SqlFixAttempt
from .client import get_nl2sql_client
from .prompts import SQL_FIX_SYSTEM_PROMPT, SQL_FIX_USER_PROMPT, get_domain_context

logger = structlog.get_logger(__name__)


# Errors that should not trigger fix attempts
NON_FIXABLE_ERRORS = [
    "permission denied",
    "read-only",
    "access denied",
    "schema blocked",
    "not in allowlist",
]


class SQLFixer:
    """Attempts to fix SQL queries that fail with syntax/semantic errors."""
    
    def __init__(self):
        self._settings = get_settings()
    
    def _is_fixable_error(self, error: str) -> bool:
        """Check if error is potentially fixable."""
        error_lower = error.lower()
        
        for non_fixable in NON_FIXABLE_ERRORS:
            if non_fixable in error_lower:
                return False
        
        return True
    
    def _extract_sql_from_response(self, response: str) -> str | None:
        """Extract SQL from fix response."""
        # Try to find ```sql block
        sql_block_pattern = r"```sql\s*([\s\S]*?)```"
        match = re.search(sql_block_pattern, response, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        
        # Try generic code block
        code_block_pattern = r"```\s*([\s\S]*?)```"
        match = re.search(code_block_pattern, response)
        if match:
            content = match.group(1).strip()
            if content.upper().startswith(("SELECT", "WITH")):
                return content
        
        return None
    
    async def fix(
        self,
        sql: str,
        error: str,
        schema_context: MSchemaContext
    ) -> SqlFixAttempt:
        """
        Attempt to fix a SQL query.
        
        Args:
            sql: The failing SQL query
            error: The error message
            schema_context: Schema context for reference
            
        Returns:
            SqlFixAttempt with the result
        """
        if not self._is_fixable_error(error):
            logger.info("sql_fix_skipped_non_fixable", error=error[:100])
            return SqlFixAttempt(
                attempt_number=0,
                original_sql=sql,
                fixed_sql=sql,
                error_fixed=error,
                success=False
            )
        
        settings = self._settings
        allowed_schemas = ", ".join(settings.database.schemas_allowlist)
        
        # Build prompts with IoT domain context
        system_prompt = SQL_FIX_SYSTEM_PROMPT.format(
            allowed_schemas=allowed_schemas,
            domain_context=get_domain_context(),
            schema_context=schema_context.to_prompt_string()
        )
        
        user_prompt = SQL_FIX_USER_PROMPT.format(
            sql=sql,
            error=error
        )
        
        # Call LLM
        client = await get_nl2sql_client()
        
        logger.info("sql_fix_attempting", error=error[:100])
        
        try:
            response = await client.complete([
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ])
        except Exception as e:
            logger.error("sql_fix_llm_error", error=str(e))
            return SqlFixAttempt(
                attempt_number=1,
                original_sql=sql,
                fixed_sql=sql,
                error_fixed=error,
                success=False
            )
        
        # Extract fixed SQL
        fixed_sql = self._extract_sql_from_response(response)
        
        if not fixed_sql:
            logger.warning("sql_fix_no_sql_extracted")
            return SqlFixAttempt(
                attempt_number=1,
                original_sql=sql,
                fixed_sql=sql,
                error_fixed=error,
                success=False
            )
        
        # Check if actually different
        if fixed_sql.strip() == sql.strip():
            logger.info("sql_fix_no_change")
            return SqlFixAttempt(
                attempt_number=1,
                original_sql=sql,
                fixed_sql=sql,
                error_fixed=error,
                success=False
            )
        
        logger.info("sql_fix_generated", original_len=len(sql), fixed_len=len(fixed_sql))
        
        return SqlFixAttempt(
            attempt_number=1,
            original_sql=sql,
            fixed_sql=fixed_sql,
            error_fixed=error,
            success=True
        )
    
    async def fix_with_retry(
        self,
        sql: str,
        error: str,
        schema_context: MSchemaContext,
        execute_fn,
        max_attempts: int | None = None
    ) -> tuple[str, bool, list[SqlFixAttempt]]:
        """
        Attempt to fix SQL with retry loop.
        
        Args:
            sql: Original failing SQL
            error: Initial error message
            schema_context: Schema context
            execute_fn: Async function to execute SQL and return (success, error)
            max_attempts: Max fix attempts (default from config)
            
        Returns:
            Tuple of (final_sql, success, list of attempts)
        """
        max_attempts = max_attempts or self._settings.models.nl_to_sql.max_fix_attempts
        
        current_sql = sql
        current_error = error
        attempts: list[SqlFixAttempt] = []
        
        for attempt_num in range(1, max_attempts + 1):
            logger.info("sql_fix_retry", attempt=attempt_num, max=max_attempts)
            
            fix_result = await self.fix(current_sql, current_error, schema_context)
            fix_result.attempt_number = attempt_num
            attempts.append(fix_result)
            
            if not fix_result.success:
                logger.info("sql_fix_could_not_fix", attempt=attempt_num)
                break
            
            # Try executing the fixed SQL
            success, new_error = await execute_fn(fix_result.fixed_sql)
            
            if success:
                logger.info("sql_fix_success", attempt=attempt_num)
                return fix_result.fixed_sql, True, attempts
            
            # Prepare for next iteration
            current_sql = fix_result.fixed_sql
            current_error = new_error
            
            # Check if error is the same (no progress)
            if new_error == error:
                logger.info("sql_fix_no_progress", attempt=attempt_num)
                break
        
        logger.warning("sql_fix_exhausted", attempts=len(attempts))
        return current_sql, False, attempts


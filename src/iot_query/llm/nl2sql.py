"""Natural Language to SQL generator.

Implements NL→SQL conversion with schema context for IoT/Telematics databases.
"""

import re
from typing import Any

import structlog

from ..config import get_settings
from ..models import (
    ConfidenceLevel,
    MSchemaContext,
    QueryContext,
    SqlDraft,
)
from .client import get_nl2sql_client
from .prompts import NL2SQL_SYSTEM_PROMPT, NL2SQL_USER_PROMPT, get_domain_context

logger = structlog.get_logger(__name__)


class NL2SQLGenerator:
    """Generates SQL from natural language questions."""
    
    def __init__(self):
        self._settings = get_settings()
    
    def _extract_sql_from_response(self, response: str) -> str | None:
        """
        Extract SQL from LLM response.
        
        Look for ```sql blocks first,
        then try to find raw SELECT statement.
        """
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
        
        # Try to find raw SELECT statement
        select_pattern = r"((?:WITH\s+[\s\S]+?\s+)?SELECT\s+[\s\S]+?)(?:;|\s*$)"
        match = re.search(select_pattern, response, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        
        return None
    
    def _extract_assumptions(self, response: str) -> list[str]:
        """Extract stated assumptions from LLM response."""
        assumptions = []
        
        # Look for common assumption patterns
        patterns = [
            r"(?:I (?:assume|will assume|am assuming)|Assumption:?)\s*[:\-]?\s*(.+?)(?:\.|$)",
            r"(?:Note:?|Interpretation:?)\s*[:\-]?\s*(.+?)(?:\.|$)",
        ]
        
        for pattern in patterns:
            matches = re.findall(pattern, response, re.IGNORECASE | re.MULTILINE)
            assumptions.extend([m.strip() for m in matches if m.strip()])
        
        return assumptions[:5]  # Limit to 5 assumptions
    
    def _assess_confidence(self, response: str, sql: str | None) -> ConfidenceLevel:
        """Assess confidence level of the generated SQL."""
        if not sql:
            return ConfidenceLevel.LOW
        
        # Check for uncertainty indicators
        uncertainty_phrases = [
            "not sure", "unclear", "ambiguous", "might be",
            "could be", "possibly", "may not", "uncertain"
        ]
        
        response_lower = response.lower()
        uncertainty_count = sum(1 for phrase in uncertainty_phrases if phrase in response_lower)
        
        if uncertainty_count >= 2:
            return ConfidenceLevel.LOW
        elif uncertainty_count == 1:
            return ConfidenceLevel.MEDIUM
        
        return ConfidenceLevel.HIGH
    
    def _extract_tables_from_sql(self, sql: str) -> list[str]:
        """Extract table names from SQL (simple pattern matching)."""
        # Pattern for FROM and JOIN clauses
        pattern = r"(?:FROM|JOIN)\s+([\"']?[\w.]+[\"']?)"
        matches = re.findall(pattern, sql, re.IGNORECASE)
        
        # Clean up quotes
        tables = [m.strip("\"'") for m in matches]
        return list(set(tables))
    
    async def generate(
        self,
        question: str,
        schema_context: MSchemaContext,
        context: QueryContext | None = None
    ) -> SqlDraft:
        """
        Generate SQL from natural language question.
        
        Args:
            question: Natural language question
            schema_context: MSchema context with table/column info
            context: Optional additional context
            
        Returns:
            SqlDraft with generated SQL and metadata
        """
        settings = self._settings
        allowed_schemas = ", ".join(settings.database.schemas_allowlist)
        
        # Build system prompt with IoT domain context
        system_prompt = NL2SQL_SYSTEM_PROMPT.format(
            default_limit=settings.database.default_limit,
            max_limit=settings.database.max_limit,
            allowed_schemas=allowed_schemas,
            domain_context=get_domain_context(),
            schema_context=schema_context.to_prompt_string()
        )
        
        # Build user prompt
        additional_context = ""
        if context:
            if context.time_range:
                additional_context += f"Time range: {context.time_range}\n"
            if context.additional_context:
                additional_context += f"Additional context: {context.additional_context}\n"
        
        user_prompt = NL2SQL_USER_PROMPT.format(
            question=question,
            additional_context=additional_context,
            allowed_schemas=allowed_schemas
        )
        
        # Call LLM
        client = await get_nl2sql_client()
        
        logger.info("nl2sql_generating", question_length=len(question))
        
        try:
            response = await client.complete([
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ])
        except Exception as e:
            logger.error("nl2sql_failed", error=str(e))
            return SqlDraft(
                sql="",
                confidence=ConfidenceLevel.LOW,
                assumptions=[],
                tables_used=[],
                safety_notes=[f"Error generating SQL: {str(e)}"]
            )
        
        # Extract SQL from response
        sql = self._extract_sql_from_response(response)
        
        if not sql:
            logger.warning("nl2sql_no_sql_found", response_preview=response[:200])
            return SqlDraft(
                sql="",
                confidence=ConfidenceLevel.LOW,
                assumptions=[],
                tables_used=[],
                safety_notes=["Could not extract valid SQL from LLM response"]
            )
        
        # Extract metadata
        assumptions = self._extract_assumptions(response)
        confidence = self._assess_confidence(response, sql)
        tables_used = self._extract_tables_from_sql(sql)
        
        # Check for safety notes
        safety_notes = []
        sql_upper = sql.upper()
        
        if "LIMIT" not in sql_upper:
            safety_notes.append(f"No LIMIT clause - will be added automatically ({settings.database.default_limit})")
        
        if "*" in sql and "SELECT *" in sql_upper:
            safety_notes.append("Uses SELECT * - consider specifying columns")
        
        logger.info(
            "nl2sql_generated",
            sql_length=len(sql),
            confidence=confidence,
            tables=tables_used
        )
        
        return SqlDraft(
            sql=sql,
            confidence=confidence,
            assumptions=assumptions,
            tables_used=tables_used,
            safety_notes=safety_notes,
            schema_context_used=schema_context.to_prompt_string()[:500]  # Truncate for reference
        )


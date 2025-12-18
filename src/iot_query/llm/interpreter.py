"""Result Interpreter - generates human-readable analysis of query results."""

import re
from typing import Any

import structlog

from ..config import get_settings
from ..models import (
    DataQualityNote,
    Interpretation,
    KeyMetric,
    QueryResult,
)
from .client import get_interpreter_client
from .prompts import INTERPRETER_SYSTEM_PROMPT, INTERPRETER_USER_PROMPT, format_data_for_prompt

logger = structlog.get_logger(__name__)


class ResultInterpreter:
    """Interprets SQL query results into human-readable analysis."""
    
    def __init__(self):
        self._settings = get_settings()
    
    def _parse_interpretation(self, response: str) -> Interpretation:
        """Parse LLM response into structured Interpretation."""
        # Extract summary (first section after Summary header or first paragraph)
        summary = ""
        summary_match = re.search(
            r"\*\*Summary\*\*:?\s*(.+?)(?=\n\n|\n\*\*|$)",
            response,
            re.IGNORECASE | re.DOTALL
        )
        if summary_match:
            summary = summary_match.group(1).strip()
        else:
            # Use first paragraph
            first_para = response.split("\n\n")[0]
            summary = first_para.strip()[:500]
        
        # Extract key findings/metrics
        key_metrics: list[KeyMetric] = []
        findings_match = re.search(
            r"\*\*Key Findings?\*\*:?\s*((?:[-•*]\s*.+\n?)+)",
            response,
            re.IGNORECASE
        )
        if findings_match:
            findings_text = findings_match.group(1)
            for line in findings_text.split("\n"):
                line = line.strip()
                if line.startswith(("-", "•", "*")):
                    metric_text = line.lstrip("-•* ").strip()
                    if metric_text:
                        # Try to extract numeric value
                        num_match = re.search(r"(\d+(?:,\d+)*(?:\.\d+)?)", metric_text)
                        if num_match:
                            key_metrics.append(KeyMetric(
                                name=metric_text[:100],
                                value=num_match.group(1),
                                context=metric_text
                            ))
                        else:
                            key_metrics.append(KeyMetric(
                                name=metric_text[:100],
                                value=metric_text,
                                context=None
                            ))
        
        # Extract data notes
        data_quality_notes: list[DataQualityNote] = []
        notes_match = re.search(
            r"\*\*Data Notes?\*\*:?\s*((?:[-•*]\s*.+\n?)+)",
            response,
            re.IGNORECASE
        )
        if notes_match:
            notes_text = notes_match.group(1)
            for line in notes_text.split("\n"):
                line = line.strip()
                if line.startswith(("-", "•", "*")):
                    note_text = line.lstrip("-•* ").strip()
                    if note_text:
                        # Categorize note type
                        note_type = "general"
                        if "truncat" in note_text.lower():
                            note_type = "truncation"
                        elif "null" in note_text.lower():
                            note_type = "null_values"
                        elif "sample" in note_text.lower():
                            note_type = "sampling"
                        elif "time" in note_text.lower() or "date" in note_text.lower():
                            note_type = "time_range"
                        
                        data_quality_notes.append(DataQualityNote(
                            type=note_type,
                            message=note_text
                        ))
        
        # Extract trends if mentioned
        trends: list[str] = []
        trend_patterns = [
            r"(?:trend|pattern|increasing|decreasing|growing|declining)[:\s]+(.+?)(?:\.|$)",
        ]
        for pattern in trend_patterns:
            matches = re.findall(pattern, response, re.IGNORECASE)
            trends.extend([m.strip() for m in matches if m.strip()][:3])
        
        # Extract caveats
        caveats: list[str] = []
        caveat_patterns = [
            r"(?:note that|keep in mind|caveat|limitation)[:\s]+(.+?)(?:\.|$)",
            r"(?:however|although|but)[,\s]+(.+?)(?:\.|$)",
        ]
        for pattern in caveat_patterns:
            matches = re.findall(pattern, response, re.IGNORECASE)
            caveats.extend([m.strip() for m in matches if m.strip()][:3])
        
        return Interpretation(
            answer_summary=summary or "Unable to generate summary from results.",
            key_metrics=key_metrics[:10],
            data_quality_notes=data_quality_notes[:5],
            trends=trends[:5],
            caveats=caveats[:5]
        )
    
    async def interpret(
        self,
        question: str,
        sql: str,
        result: QueryResult
    ) -> Interpretation:
        """
        Interpret query results and generate human-readable analysis.
        
        Args:
            question: Original natural language question
            sql: SQL query that was executed
            result: Query execution result
            
        Returns:
            Interpretation with summary and key findings
        """
        # Handle empty results
        if not result.rows:
            return Interpretation(
                answer_summary="No results found for this query.",
                data_quality_notes=[DataQualityNote(
                    type="no_data",
                    message="The query returned no matching records."
                )]
            )
        
        # Format data for prompt
        data_preview = format_data_for_prompt(result.columns, result.rows, max_rows=30)
        
        # Truncation note
        truncation_note = ""
        if result.metrics and result.metrics.rows_truncated:
            truncation_note = " - TRUNCATED"
        
        # Build prompts
        user_prompt = INTERPRETER_USER_PROMPT.format(
            question=question,
            sql=sql,
            row_count=len(result.rows),
            truncation_note=truncation_note,
            data_preview=data_preview
        )
        
        # Call LLM
        client = await get_interpreter_client()
        
        logger.info("interpreting_results", rows=len(result.rows))
        
        try:
            response = await client.complete([
                {"role": "system", "content": INTERPRETER_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt}
            ])
        except Exception as e:
            logger.error("interpretation_failed", error=str(e))
            return Interpretation(
                answer_summary=f"Query returned {len(result.rows)} rows, but interpretation failed.",
                data_quality_notes=[DataQualityNote(
                    type="error",
                    message=f"Interpretation error: {str(e)}"
                )]
            )
        
        # Parse response
        interpretation = self._parse_interpretation(response)
        
        # Add truncation note if applicable
        if result.metrics and result.metrics.rows_truncated:
            interpretation.data_quality_notes.append(DataQualityNote(
                type="truncation",
                message=f"Results were truncated to {result.metrics.rows_returned} rows."
            ))
        
        logger.info(
            "interpretation_complete",
            summary_length=len(interpretation.answer_summary),
            metrics_count=len(interpretation.key_metrics)
        )
        
        return interpretation
    
    def quick_summary(self, result: QueryResult) -> str:
        """Generate a quick template-based summary without LLM."""
        if not result.rows:
            return "No results found."
        
        row_count = len(result.rows)
        col_count = len(result.columns)
        
        summary_parts = [f"Query returned {row_count} row(s) with {col_count} column(s)."]
        
        if result.metrics:
            summary_parts.append(f"Execution time: {result.metrics.elapsed_ms}ms.")
            if result.metrics.rows_truncated:
                summary_parts.append("Note: Results were truncated due to size limits.")
        
        # Try to detect aggregates in column names
        agg_cols = [c for c in result.columns if any(
            agg in c.lower() for agg in ["count", "sum", "avg", "min", "max", "total"]
        )]
        
        if agg_cols and row_count == 1:
            # Single row with aggregates - show values
            values = []
            for col in agg_cols:
                idx = result.columns.index(col)
                val = result.rows[0][idx]
                values.append(f"{col}: {val}")
            summary_parts.append(f"Results: {', '.join(values)}")
        
        return " ".join(summary_parts)

"""FastAPI web application for IoT Query chat interface."""

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import structlog
import uvicorn

from ..config import DatabaseConfig, ModelConfig, Settings, get_settings
from ..db import DatabaseManager, SchemaIntrospector, QueryExecutor
from ..guardrails import SQLFirewall
from ..llm import NL2SQLGenerator, ResultInterpreter, SQLFixer
from ..llm.client import OpenAIClient, close_clients
from ..llm.prompts import (
    NL2SQL_SYSTEM_PROMPT,
    NL2SQL_USER_PROMPT,
    INTERPRETER_SYSTEM_PROMPT,
    INTERPRETER_USER_PROMPT,
    get_domain_context,
    format_data_for_prompt,
)
from ..models import (
    ConfidenceLevel,
    DataQualityNote,
    Interpretation,
    KeyMetric,
    MSchemaContext,
    PolicyAction,
    QueryContext,
    QueryResult,
    QueryStatus,
    SqlDraft,
)

logger = structlog.get_logger(__name__)


# ============================================================================
# Request/Response Models
# ============================================================================

class ConnectionRequest(BaseModel):
    """Database connection request."""
    dsn: str  # postgresql://user:pass@host:port/db
    openai_api_key: str
    openai_base_url: str = "https://api.openai.com/v1"
    model_name: str = "gpt-4o-mini"


class ChatMessage(BaseModel):
    """Chat message from user."""
    message: str
    mode: str = "full"  # "sql_only" or "full"
    schemas: list[str] | None = None


class ConnectionStatus(BaseModel):
    """Connection status response."""
    connected: bool
    database: str | None = None
    schemas: list[str] = []
    error: str | None = None


# ============================================================================
# Session State
# ============================================================================

class SessionState:
    """Holds the current session state."""
    
    def __init__(self):
        self.db: DatabaseManager | None = None
        self.introspector: SchemaIntrospector | None = None
        self.executor: QueryExecutor | None = None
        self.firewall = SQLFirewall()
        self.nl2sql: NL2SQLGenerator | None = None
        self.interpreter: ResultInterpreter | None = None
        self.sql_fixer: SQLFixer | None = None
        self.llm_client: OpenAIClient | None = None
        self.schemas: list[str] = []
        self.connected = False
    
    async def connect(self, dsn: str, openai_api_key: str, openai_base_url: str, model_name: str) -> ConnectionStatus:
        """Connect to database and initialize LLM."""
        try:
            # Parse DSN to extract schemas (default to IoT schemas)
            # Create custom database config
            db_config = self._parse_dsn(dsn)
            
            # Connect to database
            self.db = DatabaseManager(db_config)
            result = await self.db.connect()
            
            if result.status.value != "connected":
                return ConnectionStatus(
                    connected=False,
                    error=result.error_message or "Connection failed"
                )
            
            # Initialize components
            self.introspector = SchemaIntrospector(self.db)
            self.executor = QueryExecutor(self.db)
            
            # Get available schemas
            schemas_info = await self.introspector.list_schemas()
            self.schemas = [s.schema_name for s in schemas_info]
            
            # Initialize LLM client with custom config
            model_config = ModelConfig(
                provider="openai",
                name=model_name,
                base_url=openai_base_url,
                api_key=openai_api_key,
                temperature=0.0,
                max_tokens=2048,
                max_fix_attempts=3
            )
            self.llm_client = OpenAIClient(model_config)
            
            # Initialize generators
            self.nl2sql = NL2SQLGenerator()
            self.interpreter = ResultInterpreter()
            self.sql_fixer = SQLFixer()
            
            self.connected = True
            
            return ConnectionStatus(
                connected=True,
                database=db_config.database,
                schemas=self.schemas
            )
            
        except Exception as e:
            logger.error("connection_error", error=str(e))
            return ConnectionStatus(
                connected=False,
                error=str(e)
            )
    
    def _parse_dsn(self, dsn: str) -> DatabaseConfig:
        """Parse PostgreSQL DSN into DatabaseConfig."""
        from urllib.parse import urlparse, parse_qs
        
        parsed = urlparse(dsn)
        
        # Extract query parameters
        query_params = parse_qs(parsed.query)
        sslmode = query_params.get("sslmode", ["prefer"])[0]
        
        # Get schemas from query or default
        schemas = query_params.get("schemas", ["raw_business_data", "raw_telematics_data"])
        if isinstance(schemas, str):
            schemas = schemas.split(",")
        
        return DatabaseConfig(
            dialect="postgresql",
            host=parsed.hostname or "localhost",
            port=parsed.port or 5432,
            database=parsed.path.lstrip("/") if parsed.path else "postgres",
            user=parsed.username or "postgres",
            password=parsed.password or "",
            sslmode=sslmode,
            schemas_allowlist=schemas,
            statement_timeout_ms=30000,
            default_limit=500,
            max_limit=5000
        )
    
    async def disconnect(self):
        """Disconnect from database."""
        if self.db:
            await self.db.disconnect()
        if self.llm_client:
            await self.llm_client.close()
        
        self.db = None
        self.introspector = None
        self.executor = None
        self.llm_client = None
        self.connected = False
        self.schemas = []
        self._schema_context_cache = None
        self._schema_context_cache: MSchemaContext | None = None
    
    def clear_cache(self):
        """Clear schema context cache."""
        self._schema_context_cache = None
    
    async def _generate_sql(
        self,
        question: str,
        schema_context: MSchemaContext,
        context: QueryContext
    ) -> SqlDraft:
        """Generate SQL using the session's LLM client."""
        import re
        
        if not self.llm_client:
            return SqlDraft(
                sql="",
                confidence=ConfidenceLevel.LOW,
                assumptions=[],
                tables_used=[],
                safety_notes=["LLM client not configured. Please check your API key."]
            )
        
        settings = get_settings()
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
        if context.time_range:
            additional_context += f"Time range: {context.time_range}\n"
        
        user_prompt = NL2SQL_USER_PROMPT.format(
            question=question,
            additional_context=additional_context,
            allowed_schemas=allowed_schemas
        )
        
        try:
            response = await self.llm_client.complete([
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
                safety_notes=[f"LLM API error: {str(e)}"]
            )
        
        # Extract SQL from response
        sql = None
        sql_block_pattern = r"```sql\s*([\s\S]*?)```"
        match = re.search(sql_block_pattern, response, re.IGNORECASE)
        if match:
            sql = match.group(1).strip()
        else:
            # Try generic code block
            code_block_pattern = r"```\s*([\s\S]*?)```"
            match = re.search(code_block_pattern, response)
            if match:
                content = match.group(1).strip()
                if content.upper().startswith(("SELECT", "WITH")):
                    sql = content
        
        if not sql:
            # Try raw SELECT
            select_pattern = r"((?:WITH\s+[\s\S]+?\s+)?SELECT\s+[\s\S]+?)(?:;|\s*$)"
            match = re.search(select_pattern, response, re.IGNORECASE)
            if match:
                sql = match.group(1).strip()
        
        if not sql:
            logger.warning("nl2sql_no_sql_found", response_preview=response[:500])
            return SqlDraft(
                sql="",
                confidence=ConfidenceLevel.LOW,
                assumptions=[],
                tables_used=[],
                safety_notes=[f"LLM did not return SQL. Response: {response[:300]}..."]
            )
        
        # Extract tables from SQL
        tables_pattern = r"(?:FROM|JOIN)\s+([\"']?[\w.]+[\"']?)"
        tables_matches = re.findall(tables_pattern, sql, re.IGNORECASE)
        tables_used = list(set(m.strip("\"'") for m in tables_matches))
        
        return SqlDraft(
            sql=sql,
            confidence=ConfidenceLevel.HIGH,
            assumptions=[],
            tables_used=tables_used,
            safety_notes=[]
        )
    
    async def _interpret_results(
        self,
        question: str,
        sql: str,
        result: QueryResult
    ) -> Interpretation:
        """Interpret query results using the session's LLM client."""
        import re
        
        if not self.llm_client:
            return Interpretation(
                answer_summary="Cannot interpret results: LLM client not configured.",
                data_quality_notes=[DataQualityNote(
                    type="error",
                    message="API key not configured"
                )]
            )
        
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
        
        # Build prompt
        user_prompt = INTERPRETER_USER_PROMPT.format(
            question=question,
            sql=sql,
            row_count=len(result.rows),
            truncation_note=truncation_note,
            data_preview=data_preview
        )
        
        try:
            response = await self.llm_client.complete([
                {"role": "system", "content": INTERPRETER_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt}
            ])
        except Exception as e:
            logger.error("interpretation_failed", error=str(e))
            return Interpretation(
                answer_summary=f"Query returned {len(result.rows)} rows.",
                data_quality_notes=[DataQualityNote(
                    type="error",
                    message=f"Interpretation error: {str(e)}"
                )]
            )
        
        # Parse response - extract summary
        summary = response.strip()
        
        # Try to extract structured parts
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
        
        # Extract key findings
        key_metrics = []
        findings_match = re.search(
            r"\*\*Key Findings?\*\*:?\s*((?:[-•*]\s*.+\n?)+)",
            response,
            re.IGNORECASE
        )
        if findings_match:
            for line in findings_match.group(1).split("\n"):
                line = line.strip()
                if line.startswith(("-", "•", "*")):
                    metric_text = line.lstrip("-•* ").strip()
                    if metric_text:
                        key_metrics.append(KeyMetric(
                            name=metric_text[:100],
                            value=metric_text
                        ))
        
        # Data quality notes
        data_quality_notes = []
        if result.metrics and result.metrics.rows_truncated:
            data_quality_notes.append(DataQualityNote(
                type="truncation",
                message=f"Results were truncated to {result.metrics.rows_returned} rows."
            ))
        
        return Interpretation(
            answer_summary=summary or f"Query returned {len(result.rows)} rows.",
            key_metrics=key_metrics[:10],
            data_quality_notes=data_quality_notes
        )
    
    async def process_message(self, message: str, mode: str, schemas: list[str] | None):
        """Process a chat message and yield response chunks."""
        if not self.connected:
            yield {"type": "error", "content": "Not connected to database. Please connect first."}
            return
        
        try:
            yield {"type": "status", "content": "🔍 Analyzing your question..."}
            
            # Build schema context
            target_schemas = schemas or self.schemas
            
            # Use cached schema context if available
            if not hasattr(self, '_schema_context_cache') or self._schema_context_cache is None:
                yield {"type": "status", "content": "📊 Loading database schema (first time, will be cached)..."}
                self._schema_context_cache = await self.introspector.build_mschema_context(
                    schemas=target_schemas,
                    include_samples=True,
                    sample_limit=3
                )
            schema_context = self._schema_context_cache
            
            yield {"type": "status", "content": "🧠 Generating SQL..."}
            
            # Generate SQL using session's LLM client
            context = QueryContext(schemas=target_schemas)
            draft = await self._generate_sql(message, schema_context, context)
            
            if not draft.sql:
                error_details = ""
                if draft.safety_notes:
                    error_details = "\n".join(f"• {note}" for note in draft.safety_notes)
                yield {"type": "error", "content": f"Could not generate SQL for this question.\n{error_details}\n\nPlease check your OpenAI API key and try rephrasing."}
                return
            
            # Return SQL
            yield {"type": "sql", "content": draft.sql}
            
            if draft.assumptions:
                yield {"type": "assumptions", "content": draft.assumptions}
            
            # If SQL-only mode, stop here
            if mode == "sql_only":
                yield {"type": "complete", "content": "SQL generated successfully."}
                return
            
            # Full mode: validate and execute
            yield {"type": "status", "content": "🛡️ Validating query..."}
            
            validated_sql, check = self.firewall.validate_and_modify(draft.sql)
            
            if check.action == PolicyAction.BLOCK:
                yield {
                    "type": "error", 
                    "content": f"Query blocked by security policy:\n" + "\n".join(f"• {v}" for v in check.violations)
                }
                return
            
            if check.warnings:
                yield {"type": "warning", "content": "\n".join(f"⚠️ {w}" for w in check.warnings)}
            
            if check.modified_sql:
                yield {"type": "sql_modified", "content": check.modified_sql}
                validated_sql = check.modified_sql
            
            # Execute query
            yield {"type": "status", "content": "⚡ Executing query..."}
            
            result = await self.executor.execute(validated_sql)
            
            # Handle errors with sql_fix
            if result.status == QueryStatus.ERROR and result.error_message:
                yield {"type": "status", "content": "🔧 Attempting to fix query..."}
                
                async def try_execute(sql: str):
                    res = await self.executor.execute(sql)
                    if res.status == QueryStatus.SUCCESS:
                        return True, ""
                    return False, res.error_message or "Unknown error"
                
                fixed_sql, fixed_ok, attempts = await self.sql_fixer.fix_with_retry(
                    validated_sql,
                    result.error_message,
                    schema_context,
                    try_execute
                )
                
                if fixed_ok:
                    yield {"type": "sql_fixed", "content": fixed_sql}
                    result = await self.executor.execute(fixed_sql)
                    validated_sql = fixed_sql
            
            if result.status != QueryStatus.SUCCESS:
                yield {
                    "type": "error",
                    "content": f"Query execution failed: {result.error_message}"
                }
                return
            
            # Return results
            yield {
                "type": "results",
                "content": {
                    "columns": result.columns,
                    "rows": result.rows[:100],  # Limit for display
                    "total_rows": len(result.rows),
                    "truncated": result.metrics.rows_truncated if result.metrics else False,
                    "elapsed_ms": result.metrics.elapsed_ms if result.metrics else 0
                }
            }
            
            # Interpret results using session's LLM client
            yield {"type": "status", "content": "📊 Analyzing results..."}
            
            # Build QueryResult for interpreter
            query_result = QueryResult(
                status=result.status,
                columns=result.columns,
                rows=result.rows,
                metrics=result.metrics
            )
            interpretation = await self._interpret_results(message, validated_sql, query_result)
            
            yield {
                "type": "interpretation",
                "content": {
                    "summary": interpretation.answer_summary,
                    "key_metrics": [m.model_dump() for m in interpretation.key_metrics],
                    "notes": [n.model_dump() for n in interpretation.data_quality_notes]
                }
            }
            
            yield {"type": "complete", "content": "Analysis complete."}
            
        except Exception as e:
            logger.error("processing_error", error=str(e))
            yield {"type": "error", "content": f"Error: {str(e)}"}


# Global session state
_session = SessionState()


# ============================================================================
# FastAPI Application
# ============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler."""
    yield
    await _session.disconnect()
    await close_clients()


def create_app() -> FastAPI:
    """Create FastAPI application."""
    app = FastAPI(
        title="IoT Query Chat",
        description="AI-powered PostgreSQL query assistant",
        version="0.1.0",
        lifespan=lifespan
    )
    
    # CORS for embedding
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    
    # ========================================================================
    # API Endpoints
    # ========================================================================
    
    @app.post("/api/connect", response_model=ConnectionStatus)
    async def connect(request: ConnectionRequest):
        """Connect to database and initialize LLM."""
        # Disconnect if already connected
        if _session.connected:
            await _session.disconnect()
        
        return await _session.connect(
            dsn=request.dsn,
            openai_api_key=request.openai_api_key,
            openai_base_url=request.openai_base_url,
            model_name=request.model_name
        )
    
    @app.post("/api/disconnect")
    async def disconnect():
        """Disconnect from database."""
        await _session.disconnect()
        return {"status": "disconnected"}
    
    @app.get("/api/status", response_model=ConnectionStatus)
    async def status():
        """Get current connection status."""
        return ConnectionStatus(
            connected=_session.connected,
            database=_session.db.config.database if _session.db else None,
            schemas=_session.schemas
        )
    
    @app.get("/api/schemas")
    async def list_schemas():
        """List available schemas."""
        if not _session.connected:
            raise HTTPException(status_code=400, detail="Not connected")
        
        schemas = await _session.introspector.list_schemas()
        return {"schemas": [s.model_dump() for s in schemas]}
    
    @app.get("/api/tables/{schema}")
    async def list_tables(schema: str):
        """List tables in a schema."""
        if not _session.connected:
            raise HTTPException(status_code=400, detail="Not connected")
        
        tables = await _session.introspector.list_tables(schema)
        return {"tables": [t.model_dump() for t in tables]}
    
    @app.post("/api/chat")
    async def chat(message: ChatMessage):
        """Process chat message with streaming response."""
        async def generate():
            async for chunk in _session.process_message(
                message.message,
                message.mode,
                message.schemas
            ):
                yield f"data: {json.dumps(chunk)}\n\n"
        
        return StreamingResponse(
            generate(),
            media_type="text/event-stream"
        )
    
    @app.post("/api/check-sql")
    async def check_sql(request: dict):
        """Check SQL against firewall."""
        sql = request.get("sql", "")
        check = _session.firewall.check(sql)
        return {
            "action": check.action.value,
            "violations": check.violations,
            "warnings": check.warnings,
            "tables": check.tables_accessed
        }
    
    # ========================================================================
    # UI Endpoint
    # ========================================================================
    
    @app.get("/", response_class=HTMLResponse)
    async def index():
        """Serve the chat UI."""
        return get_chat_html()
    
    @app.get("/embed", response_class=HTMLResponse)
    async def embed():
        """Serve embeddable chat widget."""
        return get_embed_html()
    
    return app


def get_chat_html() -> str:
    """Return the main chat HTML."""
    return '''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>IoT Query Chat</title>
    <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Space+Grotesk:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-primary: #0a0a0f;
            --bg-secondary: #12121a;
            --bg-tertiary: #1a1a24;
            --bg-hover: #22222e;
            --text-primary: #e8e8ed;
            --text-secondary: #9898a6;
            --text-muted: #6b6b78;
            --accent: #6366f1;
            --accent-light: #818cf8;
            --accent-glow: rgba(99, 102, 241, 0.3);
            --success: #22c55e;
            --warning: #f59e0b;
            --error: #ef4444;
            --border: #2a2a36;
            --code-bg: #0d0d14;
        }
        
        * {
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }
        
        body {
            font-family: 'Space Grotesk', sans-serif;
            background: var(--bg-primary);
            color: var(--text-primary);
            min-height: 100vh;
            display: flex;
            flex-direction: column;
        }
        
        /* Header */
        .header {
            background: var(--bg-secondary);
            border-bottom: 1px solid var(--border);
            padding: 1rem 2rem;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }
        
        .logo {
            display: flex;
            align-items: center;
            gap: 0.75rem;
        }
        
        .logo-icon {
            width: 36px;
            height: 36px;
            background: linear-gradient(135deg, var(--accent), var(--accent-light));
            border-radius: 8px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 1.25rem;
        }
        
        .logo h1 {
            font-size: 1.25rem;
            font-weight: 600;
            background: linear-gradient(90deg, var(--text-primary), var(--accent-light));
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
        }
        
        .status-badge {
            display: flex;
            align-items: center;
            gap: 0.5rem;
            padding: 0.5rem 1rem;
            background: var(--bg-tertiary);
            border-radius: 20px;
            font-size: 0.875rem;
        }
        
        .status-dot {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background: var(--error);
        }
        
        .status-dot.connected {
            background: var(--success);
            box-shadow: 0 0 8px var(--success);
        }
        
        /* Main Layout */
        .main {
            display: flex;
            flex: 1;
            overflow: hidden;
        }
        
        /* Sidebar */
        .sidebar {
            width: 320px;
            background: var(--bg-secondary);
            border-right: 1px solid var(--border);
            padding: 1.5rem;
            display: flex;
            flex-direction: column;
            gap: 1.5rem;
            overflow-y: auto;
        }
        
        .section-title {
            font-size: 0.75rem;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.1em;
            color: var(--text-muted);
            margin-bottom: 0.75rem;
        }
        
        .input-group {
            display: flex;
            flex-direction: column;
            gap: 0.5rem;
        }
        
        .input-group label {
            font-size: 0.875rem;
            color: var(--text-secondary);
        }
        
        .input-group input, .input-group select {
            padding: 0.75rem 1rem;
            background: var(--bg-primary);
            border: 1px solid var(--border);
            border-radius: 8px;
            color: var(--text-primary);
            font-family: 'JetBrains Mono', monospace;
            font-size: 0.875rem;
            transition: border-color 0.2s, box-shadow 0.2s;
        }
        
        .input-group input:focus, .input-group select:focus {
            outline: none;
            border-color: var(--accent);
            box-shadow: 0 0 0 3px var(--accent-glow);
        }
        
        .input-group input::placeholder {
            color: var(--text-muted);
        }
        
        .btn {
            padding: 0.75rem 1.5rem;
            border: none;
            border-radius: 8px;
            font-family: 'Space Grotesk', sans-serif;
            font-size: 0.875rem;
            font-weight: 500;
            cursor: pointer;
            transition: all 0.2s;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 0.5rem;
        }
        
        .btn-primary {
            background: linear-gradient(135deg, var(--accent), var(--accent-light));
            color: white;
        }
        
        .btn-primary:hover {
            transform: translateY(-1px);
            box-shadow: 0 4px 12px var(--accent-glow);
        }
        
        .btn-secondary {
            background: var(--bg-tertiary);
            color: var(--text-primary);
            border: 1px solid var(--border);
        }
        
        .btn-secondary:hover {
            background: var(--bg-hover);
        }
        
        .btn:disabled {
            opacity: 0.5;
            cursor: not-allowed;
            transform: none;
        }
        
        /* Mode Toggle */
        .mode-toggle {
            display: flex;
            background: var(--bg-primary);
            border-radius: 8px;
            padding: 4px;
            gap: 4px;
        }
        
        .mode-btn {
            flex: 1;
            padding: 0.5rem;
            border: none;
            background: transparent;
            color: var(--text-secondary);
            font-size: 0.75rem;
            font-weight: 500;
            border-radius: 6px;
            cursor: pointer;
            transition: all 0.2s;
        }
        
        .mode-btn.active {
            background: var(--accent);
            color: white;
        }
        
        /* Chat Area */
        .chat-container {
            flex: 1;
            display: flex;
            flex-direction: column;
            background: var(--bg-primary);
        }
        
        .chat-messages {
            flex: 1;
            overflow-y: auto;
            padding: 2rem;
            display: flex;
            flex-direction: column;
            gap: 1.5rem;
        }
        
        .message {
            max-width: 90%;
            animation: fadeIn 0.3s ease;
        }
        
        @keyframes fadeIn {
            from { opacity: 0; transform: translateY(10px); }
            to { opacity: 1; transform: translateY(0); }
        }
        
        .message.user {
            align-self: flex-end;
        }
        
        .message.assistant {
            align-self: flex-start;
        }
        
        .message-content {
            padding: 1rem 1.25rem;
            border-radius: 12px;
            line-height: 1.6;
        }
        
        .message.user .message-content {
            background: linear-gradient(135deg, var(--accent), var(--accent-light));
            color: white;
            border-bottom-right-radius: 4px;
        }
        
        .message.assistant .message-content {
            background: var(--bg-secondary);
            border: 1px solid var(--border);
            border-bottom-left-radius: 4px;
        }
        
        /* Special Message Types */
        .message-sql {
            background: var(--code-bg) !important;
            border: 1px solid var(--border) !important;
            font-family: 'JetBrains Mono', monospace;
            font-size: 0.875rem;
            white-space: pre-wrap;
            overflow-x: auto;
        }
        
        .message-sql::before {
            content: 'SQL';
            display: block;
            font-size: 0.7rem;
            font-weight: 600;
            color: var(--accent);
            margin-bottom: 0.5rem;
            font-family: 'Space Grotesk', sans-serif;
        }
        
        .message-status {
            background: transparent !important;
            border: none !important;
            padding: 0.5rem 0 !important;
            color: var(--text-muted);
            font-size: 0.875rem;
        }
        
        .message-error {
            background: rgba(239, 68, 68, 0.1) !important;
            border: 1px solid var(--error) !important;
            color: var(--error);
        }
        
        .message-warning {
            background: rgba(245, 158, 11, 0.1) !important;
            border: 1px solid var(--warning) !important;
            color: var(--warning);
        }
        
        .message-success {
            background: rgba(34, 197, 94, 0.1) !important;
            border: 1px solid var(--success) !important;
            color: var(--success);
        }
        
        /* Results Table */
        .results-table-container {
            overflow-x: auto;
            margin-top: 0.5rem;
        }
        
        .results-table {
            width: 100%;
            border-collapse: collapse;
            font-size: 0.8rem;
            font-family: 'JetBrains Mono', monospace;
        }
        
        .results-table th {
            background: var(--bg-tertiary);
            padding: 0.5rem 0.75rem;
            text-align: left;
            border-bottom: 1px solid var(--border);
            font-weight: 500;
            color: var(--accent-light);
        }
        
        .results-table td {
            padding: 0.5rem 0.75rem;
            border-bottom: 1px solid var(--border);
            max-width: 200px;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }
        
        .results-table tr:hover td {
            background: var(--bg-hover);
        }
        
        .results-meta {
            font-size: 0.75rem;
            color: var(--text-muted);
            margin-top: 0.5rem;
        }
        
        /* Interpretation */
        .interpretation {
            padding: 1rem;
            background: var(--bg-tertiary);
            border-radius: 8px;
            margin-top: 0.5rem;
        }
        
        .interpretation-summary {
            font-size: 1rem;
            line-height: 1.6;
            margin-bottom: 1rem;
        }
        
        .metrics-list {
            display: flex;
            flex-wrap: wrap;
            gap: 0.75rem;
        }
        
        .metric-badge {
            padding: 0.5rem 0.75rem;
            background: var(--bg-primary);
            border-radius: 6px;
            font-size: 0.8rem;
        }
        
        /* Input Area */
        .chat-input-area {
            padding: 1.5rem 2rem;
            background: var(--bg-secondary);
            border-top: 1px solid var(--border);
        }
        
        .chat-input-container {
            display: flex;
            gap: 0.75rem;
            align-items: flex-end;
        }
        
        .chat-input {
            flex: 1;
            padding: 1rem 1.25rem;
            background: var(--bg-primary);
            border: 1px solid var(--border);
            border-radius: 12px;
            color: var(--text-primary);
            font-family: 'Space Grotesk', sans-serif;
            font-size: 1rem;
            resize: none;
            min-height: 52px;
            max-height: 200px;
            transition: border-color 0.2s, box-shadow 0.2s;
        }
        
        .chat-input:focus {
            outline: none;
            border-color: var(--accent);
            box-shadow: 0 0 0 3px var(--accent-glow);
        }
        
        .chat-input::placeholder {
            color: var(--text-muted);
        }
        
        .send-btn {
            width: 52px;
            height: 52px;
            border-radius: 12px;
            font-size: 1.25rem;
        }
        
        /* Responsive */
        @media (max-width: 768px) {
            .sidebar {
                display: none;
            }
            
            .header {
                padding: 1rem;
            }
            
            .chat-messages {
                padding: 1rem;
            }
            
            .chat-input-area {
                padding: 1rem;
            }
        }
    </style>
</head>
<body>
    <header class="header">
        <div class="logo">
            <div class="logo-icon">⚡</div>
            <h1>IoT Query</h1>
        </div>
        <div class="status-badge">
            <div class="status-dot" id="statusDot"></div>
            <span id="statusText">Disconnected</span>
        </div>
    </header>
    
    <main class="main">
        <aside class="sidebar">
            <section>
                <h3 class="section-title">Connection</h3>
                <div class="input-group">
                    <label for="dsn">PostgreSQL DSN</label>
                    <input type="text" id="dsn" placeholder="postgresql://user:pass@host:5432/db">
                </div>
                <div class="input-group">
                    <label for="apiKey">OpenAI API Key</label>
                    <input type="password" id="apiKey" placeholder="sk-...">
                </div>
                <div class="input-group">
                    <label for="model">Model</label>
                    <select id="model">
                        <option value="gpt-4o-mini">GPT-4o Mini</option>
                        <option value="gpt-4o">GPT-4o</option>
                        <option value="gpt-4-turbo">GPT-4 Turbo</option>
                        <option value="gpt-3.5-turbo">GPT-3.5 Turbo</option>
                    </select>
                </div>
                <button class="btn btn-primary" id="connectBtn" onclick="toggleConnection()">
                    Connect
                </button>
            </section>
            
            <section>
                <h3 class="section-title">Mode</h3>
                <div class="mode-toggle">
                    <button class="mode-btn active" data-mode="full" onclick="setMode('full')">
                        Full Cycle
                    </button>
                    <button class="mode-btn" data-mode="sql_only" onclick="setMode('sql_only')">
                        SQL Only
                    </button>
                </div>
                <p style="font-size: 0.75rem; color: var(--text-muted); margin-top: 0.75rem;">
                    <strong>Full Cycle:</strong> NL → SQL → Execute → Interpret<br>
                    <strong>SQL Only:</strong> Generate SQL without execution
                </p>
            </section>
            
        </aside>
        
        <div class="chat-container">
            <div class="chat-messages" id="chatMessages">
                <div class="message assistant">
                    <div class="message-content">
                        👋 Hello! I'm your IoT Query assistant. Connect to your PostgreSQL database to start asking questions in natural language.
                        <br><br>
                        <strong>Examples:</strong><br>
                        • "Show me the top 10 devices by sensor readings"<br>
                        • "What's the average temperature per device last week?"<br>
                        • "List all active sensors with their latest values"
                    </div>
                </div>
            </div>
            
            <div class="chat-input-area">
                <div class="chat-input-container">
                    <textarea 
                        class="chat-input" 
                        id="chatInput" 
                        placeholder="Ask a question about your data..."
                        rows="1"
                        onkeydown="handleKeydown(event)"
                        oninput="autoResize(this)"
                    ></textarea>
                    <button class="btn btn-primary send-btn" id="sendBtn" onclick="sendMessage()" disabled>
                        ↑
                    </button>
                </div>
            </div>
        </div>
    </main>
    
    <script>
        let connected = false;
        let mode = 'full';
        let selectedSchemas = [];
        
        async function toggleConnection() {
            const btn = document.getElementById('connectBtn');
            
            if (connected) {
                btn.disabled = true;
                btn.textContent = 'Disconnecting...';
                
                await fetch('/api/disconnect', { method: 'POST' });
                
                connected = false;
                updateStatus(false);
                btn.textContent = 'Connect';
                btn.disabled = false;
                document.getElementById('sendBtn').disabled = true;
            } else {
                const dsn = document.getElementById('dsn').value;
                const apiKey = document.getElementById('apiKey').value;
                const model = document.getElementById('model').value;
                
                if (!dsn || !apiKey) {
                    addMessage('error', 'Please enter DSN and API key');
                    return;
                }
                
                btn.disabled = true;
                btn.textContent = 'Connecting...';
                
                try {
                    const response = await fetch('/api/connect', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            dsn: dsn,
                            openai_api_key: apiKey,
                            model_name: model
                        })
                    });
                    
                    const result = await response.json();
                    
                    if (result.connected) {
                        connected = true;
                        updateStatus(true, result.database);
                        btn.textContent = 'Disconnect';
                        document.getElementById('sendBtn').disabled = false;
                        
                        // Show schemas
                        // Use all available schemas internally
                        if (result.schemas.length > 0) {
                            selectedSchemas = [...result.schemas];
                        }
                        
                        addMessage('success', `Connected to ${result.database}! You can now ask questions.`);
                    } else {
                        addMessage('error', `Connection failed: ${result.error}`);
                        btn.textContent = 'Connect';
                    }
                } catch (e) {
                    addMessage('error', `Error: ${e.message}`);
                    btn.textContent = 'Connect';
                }
                
                btn.disabled = false;
            }
        }
        
        function updateStatus(isConnected, dbName = null) {
            const dot = document.getElementById('statusDot');
            const text = document.getElementById('statusText');
            
            if (isConnected) {
                dot.classList.add('connected');
                text.textContent = dbName ? `Connected: ${dbName}` : 'Connected';
            } else {
                dot.classList.remove('connected');
                text.textContent = 'Disconnected';
            }
        }
        
        function setMode(newMode) {
            mode = newMode;
            document.querySelectorAll('.mode-btn').forEach(btn => {
                btn.classList.toggle('active', btn.dataset.mode === newMode);
            });
        }
        
        async function sendMessage() {
            const input = document.getElementById('chatInput');
            const message = input.value.trim();
            
            if (!message || !connected) return;
            
            // Add user message
            addMessage('user', message);
            input.value = '';
            autoResize(input);
            
            // Disable input
            const sendBtn = document.getElementById('sendBtn');
            sendBtn.disabled = true;
            
            try {
                const response = await fetch('/api/chat', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        message: message,
                        mode: mode,
                        schemas: selectedSchemas.length > 0 ? selectedSchemas : null
                    })
                });
                
                const reader = response.body.getReader();
                const decoder = new TextDecoder();
                
                let currentAssistantDiv = null;
                
                while (true) {
                    const { done, value } = await reader.read();
                    if (done) break;
                    
                    const text = decoder.decode(value);
                    const lines = text.split('\\n');
                    
                    for (const line of lines) {
                        if (line.startsWith('data: ')) {
                            const data = JSON.parse(line.slice(6));
                            handleStreamChunk(data);
                        }
                    }
                }
            } catch (e) {
                addMessage('error', `Error: ${e.message}`);
            }
            
            sendBtn.disabled = false;
        }
        
        function handleStreamChunk(data) {
            switch (data.type) {
                case 'status':
                    addMessage('status', data.content);
                    break;
                case 'sql':
                    addMessage('sql', data.content);
                    break;
                case 'sql_modified':
                case 'sql_fixed':
                    addMessage('sql', data.content, data.type === 'sql_fixed' ? '(auto-fixed)' : '(modified)');
                    break;
                case 'assumptions':
                    const assumptions = data.content.map(a => `• ${a}`).join('\\n');
                    addMessage('info', `📝 Assumptions:\\n${assumptions}`);
                    break;
                case 'warning':
                    addMessage('warning', data.content);
                    break;
                case 'error':
                    addMessage('error', data.content);
                    break;
                case 'results':
                    addResultsMessage(data.content);
                    break;
                case 'interpretation':
                    addInterpretationMessage(data.content);
                    break;
                case 'complete':
                    // Optionally show completion message
                    break;
            }
        }
        
        function addMessage(type, content, suffix = '') {
            const container = document.getElementById('chatMessages');
            const div = document.createElement('div');
            
            if (type === 'user') {
                div.className = 'message user';
                div.innerHTML = `<div class="message-content">${escapeHtml(content)}</div>`;
            } else if (type === 'sql') {
                div.className = 'message assistant';
                div.innerHTML = `<div class="message-content message-sql">${escapeHtml(content)}${suffix ? `\\n\\n<em style="color: var(--text-muted);">${suffix}</em>` : ''}</div>`;
            } else if (type === 'status') {
                div.className = 'message assistant';
                div.innerHTML = `<div class="message-content message-status">${content}</div>`;
            } else if (type === 'error') {
                div.className = 'message assistant';
                div.innerHTML = `<div class="message-content message-error">${escapeHtml(content)}</div>`;
            } else if (type === 'warning') {
                div.className = 'message assistant';
                div.innerHTML = `<div class="message-content message-warning">${escapeHtml(content)}</div>`;
            } else if (type === 'success') {
                div.className = 'message assistant';
                div.innerHTML = `<div class="message-content message-success">${escapeHtml(content)}</div>`;
            } else if (type === 'info') {
                div.className = 'message assistant';
                div.innerHTML = `<div class="message-content">${escapeHtml(content).replace(/\\n/g, '<br>')}</div>`;
            } else {
                div.className = 'message assistant';
                div.innerHTML = `<div class="message-content">${escapeHtml(content)}</div>`;
            }
            
            container.appendChild(div);
            container.scrollTop = container.scrollHeight;
        }
        
        function addResultsMessage(results) {
            const container = document.getElementById('chatMessages');
            const div = document.createElement('div');
            div.className = 'message assistant';
            
            let tableHtml = '<div class="results-table-container"><table class="results-table">';
            tableHtml += '<thead><tr>' + results.columns.map(c => `<th>${escapeHtml(c)}</th>`).join('') + '</tr></thead>';
            tableHtml += '<tbody>';
            
            const displayRows = results.rows.slice(0, 20);
            for (const row of displayRows) {
                tableHtml += '<tr>' + row.map(v => `<td>${v !== null ? escapeHtml(String(v)) : '<em style="color:var(--text-muted)">null</em>'}</td>`).join('') + '</tr>';
            }
            
            tableHtml += '</tbody></table></div>';
            tableHtml += `<div class="results-meta">Showing ${displayRows.length} of ${results.total_rows} rows${results.truncated ? ' (truncated)' : ''} • ${results.elapsed_ms.toFixed(1)}ms</div>`;
            
            div.innerHTML = `<div class="message-content">${tableHtml}</div>`;
            container.appendChild(div);
            container.scrollTop = container.scrollHeight;
        }
        
        function addInterpretationMessage(interpretation) {
            const container = document.getElementById('chatMessages');
            const div = document.createElement('div');
            div.className = 'message assistant';
            
            let html = '<div class="interpretation">';
            html += `<div class="interpretation-summary">${escapeHtml(interpretation.summary)}</div>`;
            
            if (interpretation.key_metrics && interpretation.key_metrics.length > 0) {
                html += '<div class="metrics-list">';
                for (const metric of interpretation.key_metrics) {
                    html += `<div class="metric-badge">📊 ${escapeHtml(metric.name)}</div>`;
                }
                html += '</div>';
            }
            
            if (interpretation.notes && interpretation.notes.length > 0) {
                html += '<div style="margin-top: 0.75rem; font-size: 0.8rem; color: var(--text-secondary);">';
                for (const note of interpretation.notes) {
                    html += `<div>ℹ️ ${escapeHtml(note.message)}</div>`;
                }
                html += '</div>';
            }
            
            html += '</div>';
            
            div.innerHTML = `<div class="message-content">${html}</div>`;
            container.appendChild(div);
            container.scrollTop = container.scrollHeight;
        }
        
        function escapeHtml(text) {
            const div = document.createElement('div');
            div.textContent = text;
            return div.innerHTML;
        }
        
        function handleKeydown(e) {
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                sendMessage();
            }
        }
        
        function autoResize(el) {
            el.style.height = 'auto';
            el.style.height = Math.min(el.scrollHeight, 200) + 'px';
        }
        
        // Check initial status
        fetch('/api/status').then(r => r.json()).then(status => {
            if (status.connected) {
                connected = true;
                updateStatus(true, status.database);
                document.getElementById('connectBtn').textContent = 'Disconnect';
                document.getElementById('sendBtn').disabled = false;
                
                if (status.schemas.length > 0) {
                    selectedSchemas = [...status.schemas];
                }
            }
        });
    </script>
</body>
</html>'''


def get_embed_html() -> str:
    """Return embeddable chat widget HTML."""
    return '''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>IoT Query Widget</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body { font-family: system-ui, sans-serif; background: transparent; }
        
        .widget {
            width: 380px;
            height: 500px;
            border-radius: 16px;
            background: #1a1a24;
            border: 1px solid #2a2a36;
            display: flex;
            flex-direction: column;
            overflow: hidden;
            box-shadow: 0 20px 60px rgba(0,0,0,0.4);
        }
        
        .widget-header {
            padding: 1rem;
            background: #12121a;
            border-bottom: 1px solid #2a2a36;
            display: flex;
            align-items: center;
            gap: 0.5rem;
        }
        
        .widget-title { color: #e8e8ed; font-weight: 600; }
        .widget-dot { width: 8px; height: 8px; border-radius: 50%; background: #22c55e; }
        
        .widget-messages {
            flex: 1;
            overflow-y: auto;
            padding: 1rem;
        }
        
        .widget-input-area {
            padding: 1rem;
            background: #12121a;
            border-top: 1px solid #2a2a36;
            display: flex;
            gap: 0.5rem;
        }
        
        .widget-input {
            flex: 1;
            padding: 0.75rem;
            background: #0a0a0f;
            border: 1px solid #2a2a36;
            border-radius: 8px;
            color: #e8e8ed;
            font-size: 0.875rem;
        }
        
        .widget-input:focus { outline: none; border-color: #6366f1; }
        
        .widget-send {
            padding: 0.75rem 1rem;
            background: #6366f1;
            border: none;
            border-radius: 8px;
            color: white;
            cursor: pointer;
        }
    </style>
</head>
<body>
    <div class="widget">
        <div class="widget-header">
            <div class="widget-dot"></div>
            <span class="widget-title">IoT Query Assistant</span>
        </div>
        <div class="widget-messages" id="messages">
            <p style="color: #9898a6; font-size: 0.875rem;">
                Connect to start querying your database...
            </p>
        </div>
        <div class="widget-input-area">
            <input class="widget-input" placeholder="Ask a question..." id="input">
            <button class="widget-send" onclick="send()">→</button>
        </div>
    </div>
    <script>
        // Embed widget JS - customize as needed
        function send() {
            const input = document.getElementById('input');
            const msg = input.value.trim();
            if (!msg) return;
            
            // Add to messages and call API
            console.log('Send:', msg);
            input.value = '';
        }
    </script>
</body>
</html>'''


def run_app(host: str = "0.0.0.0", port: int = 8080):
    """Run the web application."""
    app = create_app()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run_app()


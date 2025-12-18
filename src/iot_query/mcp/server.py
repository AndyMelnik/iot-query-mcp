"""MCP Server implementation with tools and resources.

Implements the IoT Query MCP Server for PostgreSQL NL→SQL queries.
"""

import json
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    Resource,
    ResourceContents,
    TextResourceContents,
    Tool,
    TextContent,
)
import structlog

from ..config import get_settings, Settings
from ..db import DatabaseManager, SchemaIntrospector, QueryExecutor
from ..guardrails import SQLFirewall
from ..llm import NL2SQLGenerator, ResultInterpreter, SQLFixer
from ..llm.client import close_clients
from ..models import (
    ConnectionStatus,
    FinalAnswer,
    PolicyAction,
    QueryContext,
    QueryResult,
    QueryStatus,
)

logger = structlog.get_logger(__name__)


class IoTQueryServer:
    """
    MCP Server for IoT PostgreSQL queries.
    
    Provides tools and resources for:
    - Database connection management
    - Schema introspection
    - NL→SQL conversion
    - Safe query execution
    - Result interpretation
    """
    
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.server = Server("iot-query")
        
        # Components (initialized on connect)
        self.db: DatabaseManager | None = None
        self.introspector: SchemaIntrospector | None = None
        self.executor: QueryExecutor | None = None
        self.firewall = SQLFirewall()
        self.nl2sql = NL2SQLGenerator()
        self.interpreter = ResultInterpreter()
        self.sql_fixer = SQLFixer()
        
        # Register handlers
        self._register_tools()
        self._register_resources()
    
    def _register_tools(self) -> None:
        """Register all MCP tools."""
        
        @self.server.list_tools()
        async def list_tools() -> list[Tool]:
            return [
                # System tools
                Tool(
                    name="db_connect",
                    description="Connect to the PostgreSQL database. Returns connection status and metadata.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "config_alias": {
                                "type": "string",
                                "description": "Optional config alias (not used in current implementation)"
                            }
                        }
                    }
                ),
                Tool(
                    name="db_disconnect",
                    description="Disconnect from the database and close connection pool.",
                    inputSchema={"type": "object", "properties": {}}
                ),
                Tool(
                    name="db_list_schemas",
                    description="List all accessible database schemas.",
                    inputSchema={"type": "object", "properties": {}}
                ),
                Tool(
                    name="db_list_tables",
                    description="List all tables/views in a schema.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "schema": {
                                "type": "string",
                                "description": "Schema name to list tables from"
                            }
                        },
                        "required": ["schema"]
                    }
                ),
                Tool(
                    name="db_describe_table",
                    description="Get detailed description of a table including columns, types, constraints, and statistics.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "schema": {"type": "string", "description": "Schema name"},
                            "table": {"type": "string", "description": "Table name"}
                        },
                        "required": ["schema", "table"]
                    }
                ),
                Tool(
                    name="db_list_relationships",
                    description="List all foreign key relationships in a schema.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "schema": {"type": "string", "description": "Schema name"}
                        },
                        "required": ["schema"]
                    }
                ),
                Tool(
                    name="sql_execute",
                    description="Execute a SQL SELECT query. Query is validated by firewall before execution.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "sql": {"type": "string", "description": "SQL SELECT query to execute"},
                            "params": {
                                "type": "object",
                                "description": "Optional query parameters",
                                "additionalProperties": True
                            }
                        },
                        "required": ["sql"]
                    }
                ),
                Tool(
                    name="sql_explain_error",
                    description="Get a human-readable explanation of why a SQL query failed or was blocked.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "sql": {"type": "string", "description": "The SQL query that failed"},
                            "error": {"type": "string", "description": "The error message (if any)"}
                        },
                        "required": ["sql"]
                    }
                ),
                # Analytics tools
                Tool(
                    name="nl_to_sql",
                    description="Convert a natural language question to SQL without executing it.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "question": {
                                "type": "string",
                                "description": "Natural language question about the data"
                            },
                            "schemas": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Optional: specific schemas to consider"
                            },
                            "tables": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Optional: specific tables to consider (format: schema.table)"
                            },
                            "time_range": {
                                "type": "string",
                                "description": "Optional: time range context (e.g., 'last 7 days')"
                            }
                        },
                        "required": ["question"]
                    }
                ),
                Tool(
                    name="query",
                    description="End-to-end query: converts natural language to SQL, executes it, and interprets the results.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "question": {
                                "type": "string",
                                "description": "Natural language question about the data"
                            },
                            "schemas": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Optional: specific schemas to consider"
                            },
                            "time_range": {
                                "type": "string",
                                "description": "Optional: time range context"
                            },
                            "include_sql": {
                                "type": "boolean",
                                "description": "Include the generated SQL in response (default: true)"
                            }
                        },
                        "required": ["question"]
                    }
                ),
                Tool(
                    name="interpreter",
                    description="Interpret raw query results and generate a human-readable summary.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "question": {
                                "type": "string",
                                "description": "Original question that was asked"
                            },
                            "sql": {
                                "type": "string",
                                "description": "SQL query that was executed"
                            },
                            "columns": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Column names from query result"
                            },
                            "rows": {
                                "type": "array",
                                "items": {"type": "array"},
                                "description": "Data rows from query result"
                            }
                        },
                        "required": ["question", "sql", "columns", "rows"]
                    }
                ),
            ]
        
        @self.server.call_tool()
        async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
            try:
                result = await self._handle_tool(name, arguments)
                return [TextContent(type="text", text=json.dumps(result, default=str, indent=2))]
            except Exception as e:
                logger.error("tool_error", tool=name, error=str(e))
                return [TextContent(type="text", text=json.dumps({
                    "error": str(e),
                    "tool": name
                }, indent=2))]
    
    async def _handle_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Route tool calls to appropriate handlers."""
        handlers = {
            "db_connect": self._tool_db_connect,
            "db_disconnect": self._tool_db_disconnect,
            "db_list_schemas": self._tool_db_list_schemas,
            "db_list_tables": self._tool_db_list_tables,
            "db_describe_table": self._tool_db_describe_table,
            "db_list_relationships": self._tool_db_list_relationships,
            "sql_execute": self._tool_sql_execute,
            "sql_explain_error": self._tool_sql_explain_error,
            "nl_to_sql": self._tool_nl_to_sql,
            "query": self._tool_query,
            "interpreter": self._tool_interpreter,
        }
        
        handler = handlers.get(name)
        if not handler:
            raise ValueError(f"Unknown tool: {name}")
        
        return await handler(arguments)
    
    async def _ensure_connected(self) -> None:
        """Ensure database is connected."""
        if not self.db or not self.db.is_connected:
            raise RuntimeError("Database not connected. Use db_connect first.")
    
    # ========================================================================
    # System Tools
    # ========================================================================
    
    async def _tool_db_connect(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle db_connect tool."""
        if self.db and self.db.is_connected:
            return {
                "status": "already_connected",
                "message": "Already connected to database"
            }
        
        self.db = DatabaseManager(self.settings.database)
        result = await self.db.connect()
        
        if result.status == ConnectionStatus.CONNECTED:
            self.introspector = SchemaIntrospector(self.db)
            self.executor = QueryExecutor(self.db)
        
        return result.model_dump()
    
    async def _tool_db_disconnect(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle db_disconnect tool."""
        if self.db:
            result = await self.db.disconnect()
            self.db = None
            self.introspector = None
            self.executor = None
            await close_clients()
            return result.model_dump()
        
        return {"status": "disconnected", "message": "No active connection"}
    
    async def _tool_db_list_schemas(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle db_list_schemas tool."""
        await self._ensure_connected()
        schemas = await self.introspector.list_schemas()
        return {"schemas": [s.model_dump() for s in schemas]}
    
    async def _tool_db_list_tables(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle db_list_tables tool."""
        await self._ensure_connected()
        schema = args["schema"]
        tables = await self.introspector.list_tables(schema)
        return {"schema": schema, "tables": [t.model_dump() for t in tables]}
    
    async def _tool_db_describe_table(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle db_describe_table tool."""
        await self._ensure_connected()
        desc = await self.introspector.describe_table(args["schema"], args["table"])
        return desc.model_dump()
    
    async def _tool_db_list_relationships(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle db_list_relationships tool."""
        await self._ensure_connected()
        rels = await self.introspector.list_relationships(args["schema"])
        return {"schema": args["schema"], "relationships": [r.model_dump() for r in rels]}
    
    async def _tool_sql_execute(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle sql_execute tool."""
        await self._ensure_connected()
        
        sql = args["sql"]
        params = args.get("params")
        
        # Firewall check
        validated_sql, check = self.firewall.validate_and_modify(sql)
        
        if check.action == PolicyAction.BLOCK:
            return {
                "status": "blocked",
                "reason": "Query blocked by firewall",
                "violations": check.violations,
                "sql": sql
            }
        
        # Execute query
        result = await self.executor.execute(validated_sql, params)
        
        response = result.model_dump()
        
        # Add firewall warnings if any
        if check.warnings:
            response["firewall_warnings"] = check.warnings
        if check.modified_sql and check.modified_sql != sql:
            response["modified_sql"] = check.modified_sql
        
        return response
    
    async def _tool_sql_explain_error(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle sql_explain_error tool."""
        sql = args["sql"]
        error = args.get("error", "")
        
        # First check if blocked by firewall
        check = self.firewall.check(sql)
        
        if check.action == PolicyAction.BLOCK:
            return {
                "error_type": "policy_violation",
                "explanation": "Query was blocked by security policy",
                "violations": check.violations,
                "suggestions": [
                    "Use only SELECT statements",
                    f"Query only from allowed schemas: {', '.join(self.settings.database.schemas_allowlist)}",
                    "Avoid blocked keywords like INSERT, UPDATE, DELETE"
                ],
                "is_retryable": False
            }
        
        # If we have an actual error, explain it
        if error and self.executor:
            explanation = self.executor.explain_error(sql, error)
            return explanation.model_dump()
        
        return {
            "error_type": "no_error",
            "explanation": "No error found - query appears valid",
            "warnings": check.warnings
        }
    
    # ========================================================================
    # Analytics Tools
    # ========================================================================
    
    async def _tool_nl_to_sql(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle nl_to_sql tool."""
        await self._ensure_connected()
        
        question = args["question"]
        context = QueryContext(
            schemas=args.get("schemas"),
            tables=args.get("tables"),
            time_range=args.get("time_range")
        )
        
        # Build schema context
        schema_context = await self.introspector.build_mschema_context(
            schemas=context.schemas,
            tables=context.tables
        )
        
        # Generate SQL
        draft = await self.nl2sql.generate(question, schema_context, context)
        
        # Validate with firewall
        if draft.sql:
            check = self.firewall.check(draft.sql)
            if check.action == PolicyAction.BLOCK:
                draft.safety_notes.extend(check.violations)
        
        return draft.model_dump()
    
    async def _tool_query(self, args: dict[str, Any]) -> dict[str, Any]:
        """
        Handle end-to-end query tool.
        
        Orchestrates: NL→SQL → Firewall → Execute → (sql_fix if needed) → Interpret
        """
        await self._ensure_connected()
        
        question = args["question"]
        include_sql = args.get("include_sql", True)
        context = QueryContext(
            schemas=args.get("schemas"),
            time_range=args.get("time_range")
        )
        
        # Build schema context
        schema_context = await self.introspector.build_mschema_context(
            schemas=context.schemas
        )
        
        # Generate SQL
        draft = await self.nl2sql.generate(question, schema_context, context)
        
        if not draft.sql:
            return FinalAnswer(
                question=question,
                answer="Unable to generate SQL for this question.",
                status=QueryStatus.ERROR
            ).model_dump()
        
        # Validate with firewall
        validated_sql, check = self.firewall.validate_and_modify(draft.sql)
        
        if check.action == PolicyAction.BLOCK:
            return FinalAnswer(
                question=question,
                answer=f"Query blocked by security policy: {'; '.join(check.violations)}",
                sql_used=draft.sql if include_sql else None,
                status=QueryStatus.BLOCKED
            ).model_dump()
        
        # Execute query
        result = await self.executor.execute(validated_sql)
        
        # Handle execution errors with sql_fix retry
        if result.status == QueryStatus.ERROR and result.error_message:
            # Try to fix SQL
            async def try_execute(sql: str) -> tuple[bool, str]:
                res = await self.executor.execute(sql)
                if res.status == QueryStatus.SUCCESS:
                    return True, ""
                return False, res.error_message or "Unknown error"
            
            fixed_sql, fixed_success, attempts = await self.sql_fixer.fix_with_retry(
                validated_sql,
                result.error_message,
                schema_context,
                try_execute
            )
            
            if fixed_success:
                validated_sql = fixed_sql
                result = await self.executor.execute(validated_sql)
        
        # Handle final error
        if result.status != QueryStatus.SUCCESS:
            explanation = self.executor.explain_error(
                validated_sql,
                result.error_message or "Unknown error",
                result.error_code
            )
            return FinalAnswer(
                question=question,
                answer=f"Query failed: {explanation.explanation}",
                sql_used=validated_sql if include_sql else None,
                repro_steps=explanation.suggestions,
                status=result.status
            ).model_dump()
        
        # Interpret results
        interpretation = await self.interpreter.interpret(question, validated_sql, result)
        
        # Build data preview
        data_preview = None
        if result.rows and result.columns:
            data_preview = [
                dict(zip(result.columns, row))
                for row in result.rows[:10]  # First 10 rows
            ]
        
        return FinalAnswer(
            question=question,
            answer=interpretation.answer_summary,
            sql_used=validated_sql if include_sql else None,
            interpretation=interpretation,
            data_preview=data_preview,
            repro_steps=[
                f"1. Connect to database",
                f"2. Execute: {validated_sql[:200]}..." if len(validated_sql) > 200 else f"2. Execute: {validated_sql}",
                f"3. Review {len(result.rows)} returned rows"
            ],
            metrics=result.metrics,
            status=QueryStatus.SUCCESS
        ).model_dump()
    
    async def _tool_interpreter(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle interpreter tool for raw data interpretation."""
        question = args["question"]
        sql = args["sql"]
        columns = args["columns"]
        rows = args["rows"]
        
        # Build QueryResult from raw data
        result = QueryResult(
            status=QueryStatus.SUCCESS,
            columns=columns,
            rows=rows
        )
        
        interpretation = await self.interpreter.interpret(question, sql, result)
        return interpretation.model_dump()
    
    # ========================================================================
    # Resources
    # ========================================================================
    
    def _register_resources(self) -> None:
        """Register MCP resources."""
        
        @self.server.list_resources()
        async def list_resources() -> list[Resource]:
            resources = [
                Resource(
                    uri="postgresql://",
                    name="Database Overview",
                    description="List of accessible schemas and server policy",
                    mimeType="application/json"
                )
            ]
            
            # Add schema resources
            for schema in self.settings.database.schemas_allowlist:
                resources.append(Resource(
                    uri=f"postgresql://schema/{schema}",
                    name=f"Schema: {schema}",
                    description=f"Tables and views in {schema} schema",
                    mimeType="application/json"
                ))
                resources.append(Resource(
                    uri=f"postgresql://schema/{schema}/graph",
                    name=f"Schema Graph: {schema}",
                    description=f"Entity relationship graph for {schema}",
                    mimeType="application/json"
                ))
            
            return resources
        
        @self.server.read_resource()
        async def read_resource(uri: str) -> ResourceContents:
            content = await self._handle_resource(uri)
            return TextResourceContents(
                uri=uri,
                mimeType="application/json",
                text=json.dumps(content, default=str, indent=2)
            )
    
    async def _handle_resource(self, uri: str) -> dict[str, Any]:
        """Handle resource reads."""
        
        # Parse URI
        if uri == "postgresql://":
            return await self._resource_overview()
        
        parts = uri.replace("postgresql://", "").split("/")
        
        if len(parts) >= 2 and parts[0] == "schema":
            schema = parts[1]
            
            if len(parts) == 2:
                # Schema overview
                return await self._resource_schema(schema)
            
            if len(parts) == 3 and parts[2] == "graph":
                # Schema graph
                return await self._resource_schema_graph(schema)
            
            if len(parts) >= 4 and parts[2] == "table":
                table = parts[3]
                
                if len(parts) == 4:
                    # Table description
                    return await self._resource_table(schema, table)
                
                if len(parts) == 5 and parts[4].startswith("sample"):
                    # Sample data
                    limit = 20
                    if "?" in parts[4]:
                        query_part = parts[4].split("?")[1]
                        for param in query_part.split("&"):
                            if param.startswith("limit="):
                                try:
                                    limit = int(param.split("=")[1])
                                except ValueError:
                                    pass
                    return await self._resource_table_sample(schema, table, limit)
        
        raise ValueError(f"Unknown resource URI: {uri}")
    
    async def _resource_overview(self) -> dict[str, Any]:
        """Get database overview."""
        return {
            "description": "IoT Query MCP Server - PostgreSQL Read-Only Access",
            "allowed_schemas": self.settings.database.schemas_allowlist,
            "policy": {
                "read_only": True,
                "default_limit": self.settings.database.default_limit,
                "max_limit": self.settings.database.max_limit,
                "statement_timeout_ms": self.settings.database.statement_timeout_ms,
                "blocked_operations": ["INSERT", "UPDATE", "DELETE", "DDL"]
            }
        }
    
    async def _resource_schema(self, schema: str) -> dict[str, Any]:
        """Get schema overview."""
        if not self.db or not self.db.is_connected:
            return {"error": "Not connected to database"}
        
        tables = await self.introspector.list_tables(schema)
        return {
            "schema": schema,
            "tables": [t.model_dump() for t in tables]
        }
    
    async def _resource_schema_graph(self, schema: str) -> dict[str, Any]:
        """Get schema as graph."""
        if not self.db or not self.db.is_connected:
            return {"error": "Not connected to database"}
        
        graph = await self.introspector.get_schema_graph(schema)
        return graph.model_dump()
    
    async def _resource_table(self, schema: str, table: str) -> dict[str, Any]:
        """Get table description."""
        if not self.db or not self.db.is_connected:
            return {"error": "Not connected to database"}
        
        desc = await self.introspector.describe_table(schema, table)
        return desc.model_dump()
    
    async def _resource_table_sample(
        self, schema: str, table: str, limit: int
    ) -> dict[str, Any]:
        """Get sample data from table."""
        if not self.db or not self.db.is_connected:
            return {"error": "Not connected to database"}
        
        sample = await self.introspector.get_sample_data(schema, table, limit)
        return sample.model_dump()
    
    # ========================================================================
    # Server Lifecycle
    # ========================================================================
    
    async def run(self) -> None:
        """Run the MCP server."""
        logger.info("starting_mcp_server", transport=self.settings.mcp.transport)
        
        async with stdio_server() as (read_stream, write_stream):
            await self.server.run(
                read_stream,
                write_stream,
                self.server.create_initialization_options()
            )
    
    async def shutdown(self) -> None:
        """Clean shutdown."""
        if self.db:
            await self.db.disconnect()
        await close_clients()
        logger.info("server_shutdown")


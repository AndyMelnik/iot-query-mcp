"""Schema introspection for PostgreSQL databases.

Provides MSchema-compatible schema information for LLM context.
"""

from typing import Any

import structlog
from cachetools import TTLCache

from ..config import get_settings
from ..models import (
    ColumnInfo,
    ConstraintInfo,
    IndexInfo,
    MSchemaColumn,
    MSchemaContext,
    MSchemaTable,
    Relationship,
    SampleData,
    SchemaGraph,
    SchemaInfo,
    TableDescription,
    TableInfo,
)
from .connection import DatabaseManager

logger = structlog.get_logger(__name__)


class SchemaIntrospector:
    """Introspects PostgreSQL schema structure."""
    
    def __init__(self, db: DatabaseManager):
        self.db = db
        self._settings = get_settings()
        self._cache = TTLCache(
            maxsize=self._settings.cache.max_size,
            ttl=self._settings.cache.schema_ttl_seconds
        )
    
    def _is_schema_allowed(self, schema: str) -> bool:
        """Check if schema is in allowlist."""
        return schema in self._settings.database.schemas_allowlist
    
    def _get_cache_key(self, *parts: str) -> str:
        """Build cache key from parts."""
        return ":".join(parts)
    
    async def list_schemas(self) -> list[SchemaInfo]:
        """List all allowed schemas with metadata."""
        cache_key = self._get_cache_key("schemas")
        if cache_key in self._cache:
            return self._cache[cache_key]
        
        allowed = self._settings.database.schemas_allowlist
        
        query = """
        SELECT 
            n.nspname as schema_name,
            pg_catalog.obj_description(n.oid, 'pg_namespace') as comment,
            (SELECT count(*) FROM pg_class c WHERE c.relnamespace = n.oid 
             AND c.relkind IN ('r', 'v', 'm')) as table_count
        FROM pg_namespace n
        WHERE n.nspname = ANY($1)
        ORDER BY n.nspname;
        """
        
        rows = await self.db.execute(query, [allowed])
        
        result = [
            SchemaInfo(
                schema_name=row["schema_name"],
                comment=row["comment"],
                table_count=row["table_count"]
            )
            for row in rows
        ]
        
        self._cache[cache_key] = result
        return result
    
    async def list_tables(self, schema: str) -> list[TableInfo]:
        """List tables/views in a schema."""
        if not self._is_schema_allowed(schema):
            raise ValueError(f"Schema '{schema}' is not in allowlist")
        
        cache_key = self._get_cache_key("tables", schema)
        if cache_key in self._cache:
            return self._cache[cache_key]
        
        query = """
        SELECT 
            schemaname as schema_name,
            tablename as table_name,
            'table' as table_type,
            pg_catalog.obj_description(
                (quote_ident(schemaname) || '.' || quote_ident(tablename))::regclass, 
                'pg_class'
            ) as comment
        FROM pg_tables
        WHERE schemaname = $1
        
        UNION ALL
        
        SELECT 
            schemaname as schema_name,
            viewname as table_name,
            'view' as table_type,
            pg_catalog.obj_description(
                (quote_ident(schemaname) || '.' || quote_ident(viewname))::regclass, 
                'pg_class'
            ) as comment
        FROM pg_views
        WHERE schemaname = $1
        
        UNION ALL
        
        SELECT 
            schemaname as schema_name,
            matviewname as table_name,
            'materialized view' as table_type,
            pg_catalog.obj_description(
                (quote_ident(schemaname) || '.' || quote_ident(matviewname))::regclass, 
                'pg_class'
            ) as comment
        FROM pg_matviews
        WHERE schemaname = $1
        
        ORDER BY table_name;
        """
        
        rows = await self.db.execute(query, [schema])
        
        result = [
            TableInfo(
                schema_name=row["schema_name"],
                table_name=row["table_name"],
                table_type=row["table_type"],
                comment=row["comment"]
            )
            for row in rows
        ]
        
        self._cache[cache_key] = result
        return result
    
    async def describe_table(self, schema: str, table: str) -> TableDescription:
        """Get detailed table description with columns and constraints."""
        if not self._is_schema_allowed(schema):
            raise ValueError(f"Schema '{schema}' is not in allowlist")
        
        cache_key = self._get_cache_key("table_desc", schema, table)
        if cache_key in self._cache:
            return self._cache[cache_key]
        
        # Get columns
        columns_query = """
        SELECT 
            c.column_name,
            c.data_type,
            c.is_nullable = 'YES' as is_nullable,
            c.column_default,
            pg_catalog.col_description(
                (quote_ident(c.table_schema) || '.' || quote_ident(c.table_name))::regclass,
                c.ordinal_position
            ) as comment,
            EXISTS (
                SELECT 1 FROM information_schema.key_column_usage kcu
                JOIN information_schema.table_constraints tc 
                    ON kcu.constraint_name = tc.constraint_name
                    AND kcu.table_schema = tc.table_schema
                WHERE tc.constraint_type = 'PRIMARY KEY'
                AND kcu.table_schema = c.table_schema
                AND kcu.table_name = c.table_name
                AND kcu.column_name = c.column_name
            ) as is_primary_key,
            EXISTS (
                SELECT 1 FROM information_schema.key_column_usage kcu
                JOIN information_schema.table_constraints tc 
                    ON kcu.constraint_name = tc.constraint_name
                    AND kcu.table_schema = tc.table_schema
                WHERE tc.constraint_type = 'FOREIGN KEY'
                AND kcu.table_schema = c.table_schema
                AND kcu.table_name = c.table_name
                AND kcu.column_name = c.column_name
            ) as is_foreign_key
        FROM information_schema.columns c
        WHERE c.table_schema = $1 AND c.table_name = $2
        ORDER BY c.ordinal_position;
        """
        
        columns_rows = await self.db.execute(columns_query, [schema, table])
        
        columns = [
            ColumnInfo(
                name=row["column_name"],
                data_type=row["data_type"],
                is_nullable=row["is_nullable"],
                default_value=row["column_default"],
                comment=row["comment"],
                is_primary_key=row["is_primary_key"],
                is_foreign_key=row["is_foreign_key"]
            )
            for row in columns_rows
        ]
        
        # Get constraints
        constraints_query = """
        SELECT 
            tc.constraint_name,
            tc.constraint_type,
            array_agg(kcu.column_name ORDER BY kcu.ordinal_position) as columns,
            ccu.table_schema as ref_schema,
            ccu.table_name as ref_table,
            array_agg(DISTINCT ccu.column_name) FILTER (WHERE ccu.column_name IS NOT NULL) as ref_columns
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu 
            ON tc.constraint_name = kcu.constraint_name
            AND tc.table_schema = kcu.table_schema
        LEFT JOIN information_schema.constraint_column_usage ccu 
            ON tc.constraint_name = ccu.constraint_name
            AND tc.constraint_type = 'FOREIGN KEY'
        WHERE tc.table_schema = $1 AND tc.table_name = $2
        GROUP BY tc.constraint_name, tc.constraint_type, ccu.table_schema, ccu.table_name;
        """
        
        constraints_rows = await self.db.execute(constraints_query, [schema, table])
        
        constraints = [
            ConstraintInfo(
                name=row["constraint_name"],
                constraint_type=row["constraint_type"],
                columns=row["columns"],
                references_table=f"{row['ref_schema']}.{row['ref_table']}" if row["ref_table"] else None,
                references_columns=row["ref_columns"]
            )
            for row in constraints_rows
        ]
        
        # Get row estimate
        row_estimate_query = """
        SELECT reltuples::bigint as row_estimate
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = $1 AND c.relname = $2;
        """
        
        row_estimate = await self.db.fetchval(row_estimate_query, [schema, table])
        
        # Get table comment
        comment_query = """
        SELECT pg_catalog.obj_description(
            (quote_ident($1) || '.' || quote_ident($2))::regclass, 
            'pg_class'
        ) as comment;
        """
        
        table_comment = await self.db.fetchval(comment_query, [schema, table])
        
        result = TableDescription(
            schema_name=schema,
            table_name=table,
            comment=table_comment,
            columns=columns,
            constraints=constraints,
            row_estimate=row_estimate if row_estimate and row_estimate >= 0 else None,
            is_safe_to_query=True
        )
        
        self._cache[cache_key] = result
        return result
    
    async def list_relationships(self, schema: str) -> list[Relationship]:
        """List all foreign key relationships in a schema."""
        if not self._is_schema_allowed(schema):
            raise ValueError(f"Schema '{schema}' is not in allowlist")
        
        cache_key = self._get_cache_key("relationships", schema)
        if cache_key in self._cache:
            return self._cache[cache_key]
        
        query = """
        SELECT 
            tc.constraint_name,
            tc.table_schema as source_schema,
            tc.table_name as source_table,
            array_agg(kcu.column_name ORDER BY kcu.ordinal_position) as source_columns,
            ccu.table_schema as target_schema,
            ccu.table_name as target_table,
            array_agg(DISTINCT ccu.column_name) as target_columns
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu 
            ON tc.constraint_name = kcu.constraint_name
            AND tc.table_schema = kcu.table_schema
        JOIN information_schema.constraint_column_usage ccu 
            ON tc.constraint_name = ccu.constraint_name
        WHERE tc.constraint_type = 'FOREIGN KEY'
            AND tc.table_schema = $1
        GROUP BY tc.constraint_name, tc.table_schema, tc.table_name, 
                 ccu.table_schema, ccu.table_name
        ORDER BY tc.table_name;
        """
        
        rows = await self.db.execute(query, [schema])
        
        result = [
            Relationship(
                constraint_name=row["constraint_name"],
                source_schema=row["source_schema"],
                source_table=row["source_table"],
                source_columns=row["source_columns"],
                target_schema=row["target_schema"],
                target_table=row["target_table"],
                target_columns=row["target_columns"]
            )
            for row in rows
        ]
        
        self._cache[cache_key] = result
        return result
    
    async def get_schema_graph(self, schema: str) -> SchemaGraph:
        """Get schema as a graph with tables as nodes and FK as edges."""
        tables = await self.list_tables(schema)
        relationships = await self.list_relationships(schema)
        
        return SchemaGraph(
            schema_name=schema,
            nodes=tables,
            edges=relationships
        )
    
    async def get_sample_data(
        self,
        schema: str,
        table: str,
        limit: int | None = None
    ) -> SampleData:
        """Get sample data from a table."""
        if not self._is_schema_allowed(schema):
            raise ValueError(f"Schema '{schema}' is not in allowlist")
        
        max_limit = self._settings.database.max_limit
        default_limit = 20
        limit = min(limit or default_limit, max_limit)
        
        # Get columns first
        desc = await self.describe_table(schema, table)
        column_names = [col.name for col in desc.columns]
        
        # Safely quote identifiers
        query = f"""
        SELECT * FROM "{schema}"."{table}"
        LIMIT {limit};
        """
        
        rows = await self.db.execute(query)
        
        return SampleData(
            schema_name=schema,
            table_name=table,
            columns=column_names,
            rows=[[row[col] for col in column_names] for row in rows],
            total_sampled=len(rows),
            limit_applied=limit
        )
    
    async def build_mschema_context(
        self,
        schemas: list[str] | None = None,
        tables: list[str] | None = None,
        include_samples: bool = True,
        sample_limit: int = 3
    ) -> MSchemaContext:
        """
        Build MSchema context for NL→SQL prompting.
        
        This follows M-Schema format for structured schema representation.
        
        Args:
            schemas: List of schemas to include (defaults to allowlist)
            tables: Specific tables to include (format: "schema.table")
            include_samples: Whether to include sample values
            sample_limit: Number of sample values per column
            
        Returns:
            MSchemaContext ready for LLM prompting
        """
        schemas = schemas or self._settings.database.schemas_allowlist
        
        mschema_tables: list[MSchemaTable] = []
        all_relationships: list[Relationship] = []
        
        for schema in schemas:
            if not self._is_schema_allowed(schema):
                continue
            
            schema_tables = await self.list_tables(schema)
            relationships = await self.list_relationships(schema)
            all_relationships.extend(relationships)
            
            for table_info in schema_tables:
                table_key = f"{schema}.{table_info.table_name}"
                
                # Skip if tables filter is specified and this table isn't in it
                if tables and table_key not in tables:
                    continue
                
                desc = await self.describe_table(schema, table_info.table_name)
                
                # Get sample values if requested
                examples_map: dict[str, list[str]] = {}
                if include_samples:
                    try:
                        sample = await self.get_sample_data(schema, table_info.table_name, sample_limit)
                        for i, col in enumerate(sample.columns):
                            examples_map[col] = [
                                str(row[i]) for row in sample.rows 
                                if row[i] is not None
                            ][:sample_limit]
                    except Exception as e:
                        logger.warning("sample_fetch_failed", table=table_key, error=str(e))
                
                # Build MSchema columns
                mschema_columns = []
                pk_columns = []
                fk_info = []
                
                for col in desc.columns:
                    if col.is_primary_key:
                        pk_columns.append(col.name)
                    
                    # Find FK reference
                    fk_ref = None
                    if col.is_foreign_key:
                        for constraint in desc.constraints:
                            if (constraint.constraint_type == "FOREIGN KEY" and 
                                col.name in constraint.columns and
                                constraint.references_table):
                                fk_ref = constraint.references_table
                                fk_info.append({
                                    "column": col.name,
                                    "references": constraint.references_table,
                                    "ref_columns": constraint.references_columns
                                })
                                break
                    
                    mschema_columns.append(MSchemaColumn(
                        name=col.name,
                        type=col.data_type,
                        nullable=col.is_nullable,
                        comment=col.comment,
                        examples=examples_map.get(col.name, []),
                        is_pk=col.is_primary_key,
                        is_fk=col.is_foreign_key,
                        fk_ref=fk_ref
                    ))
                
                mschema_tables.append(MSchemaTable(
                    schema_name=schema,
                    table_name=table_info.table_name,
                    comment=desc.comment,
                    columns=mschema_columns,
                    primary_key=pk_columns,
                    foreign_keys=fk_info
                ))
        
        return MSchemaContext(
            dialect="postgresql",
            tables=mschema_tables,
            relationships=all_relationships
        )
    
    def clear_cache(self) -> None:
        """Clear the schema cache."""
        self._cache.clear()
        logger.info("schema_cache_cleared")

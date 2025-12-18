"""Database connection management with asyncpg pool."""

import asyncio
from datetime import datetime
from typing import Any

import asyncpg
import structlog

from ..config import DatabaseConfig, get_settings
from ..models import ConnectionResult, ConnectionStatus, DisconnectResult

logger = structlog.get_logger(__name__)


class DatabaseManager:
    """Manages PostgreSQL connection pool with read-only guarantees."""
    
    def __init__(self, config: DatabaseConfig | None = None):
        self.config = config or get_settings().database
        self._pool: asyncpg.Pool | None = None
        self._connected = False
        self._db_version: str | None = None
    
    @property
    def is_connected(self) -> bool:
        """Check if database is connected."""
        return self._connected and self._pool is not None
    
    @property
    def pool(self) -> asyncpg.Pool:
        """Get the connection pool (raises if not connected)."""
        if not self._pool:
            raise RuntimeError("Database not connected. Call connect() first.")
        return self._pool
    
    def _get_dsn(self) -> str:
        """Build PostgreSQL DSN from config."""
        return (
            f"postgresql://{self.config.user}:{self.config.password}"
            f"@{self.config.host}:{self.config.port}/{self.config.database}"
            f"?sslmode={self.config.sslmode}"
        )
    
    async def _init_connection(self, conn: asyncpg.Connection) -> None:
        """Initialize each connection with read-only settings."""
        # Set read-only transaction mode
        await conn.execute("SET default_transaction_read_only = ON;")
        # Set statement timeout
        timeout_ms = self.config.statement_timeout_ms
        await conn.execute(f"SET statement_timeout = '{timeout_ms}';")
        logger.debug("connection_initialized", timeout_ms=timeout_ms)
    
    async def connect(self) -> ConnectionResult:
        """
        Establish connection pool and verify connectivity.
        
        Returns:
            ConnectionResult with status and metadata
        """
        if self._connected and self._pool:
            return ConnectionResult(
                status=ConnectionStatus.CONNECTED,
                db_version=self._db_version,
                server_time=datetime.now(),
                allowed_schemas=self.config.schemas_allowlist,
                limits={
                    "statement_timeout_ms": self.config.statement_timeout_ms,
                    "default_limit": self.config.default_limit,
                    "max_limit": self.config.max_limit,
                }
            )
        
        try:
            logger.info(
                "connecting_to_database",
                host=self.config.host,
                database=self.config.database,
                user=self.config.user
            )
            
            self._pool = await asyncpg.create_pool(
                dsn=self._get_dsn(),
                min_size=self.config.min_pool_size,
                max_size=self.config.max_pool_size,
                init=self._init_connection,
                command_timeout=self.config.statement_timeout_ms / 1000,
            )
            
            # Verify connection and get metadata
            async with self._pool.acquire() as conn:
                # Get version
                version_row = await conn.fetchval("SELECT version();")
                self._db_version = version_row
                
                # Get server time
                server_time = await conn.fetchval("SELECT NOW();")
                
                # Verify read-only mode
                try:
                    await conn.execute("CREATE TEMP TABLE _ro_test (x int);")
                    await conn.execute("DROP TABLE _ro_test;")
                    logger.warning("read_only_not_enforced")
                except asyncpg.ReadOnlySQLTransactionError:
                    logger.info("read_only_verified")
                except Exception:
                    pass  # Other errors are fine
            
            self._connected = True
            
            logger.info(
                "database_connected",
                version=self._db_version[:50] if self._db_version else None,
                schemas=self.config.schemas_allowlist
            )
            
            return ConnectionResult(
                status=ConnectionStatus.CONNECTED,
                db_version=self._db_version,
                server_time=server_time,
                allowed_schemas=self.config.schemas_allowlist,
                limits={
                    "statement_timeout_ms": self.config.statement_timeout_ms,
                    "default_limit": self.config.default_limit,
                    "max_limit": self.config.max_limit,
                }
            )
            
        except Exception as e:
            logger.error("connection_failed", error=str(e))
            return ConnectionResult(
                status=ConnectionStatus.ERROR,
                error_message=str(e)
            )
    
    async def disconnect(self) -> DisconnectResult:
        """Close connection pool."""
        if self._pool:
            await self._pool.close()
            self._pool = None
        
        self._connected = False
        self._db_version = None
        
        logger.info("database_disconnected")
        
        return DisconnectResult(
            status=ConnectionStatus.DISCONNECTED,
            message="Connection pool closed successfully"
        )
    
    async def execute(
        self,
        query: str,
        params: list[Any] | None = None,
        timeout: float | None = None
    ) -> list[asyncpg.Record]:
        """
        Execute a query and return results.
        
        Args:
            query: SQL query string
            params: Query parameters (positional)
            timeout: Optional timeout override in seconds
            
        Returns:
            List of records
        """
        if not self.is_connected:
            raise RuntimeError("Database not connected")
        
        async with self._pool.acquire() as conn:
            if params:
                return await conn.fetch(query, *params, timeout=timeout)
            return await conn.fetch(query, timeout=timeout)
    
    async def fetchval(
        self,
        query: str,
        params: list[Any] | None = None,
        timeout: float | None = None
    ) -> Any:
        """Execute a query and return single value."""
        if not self.is_connected:
            raise RuntimeError("Database not connected")
        
        async with self._pool.acquire() as conn:
            if params:
                return await conn.fetchval(query, *params, timeout=timeout)
            return await conn.fetchval(query, timeout=timeout)
    
    async def __aenter__(self) -> "DatabaseManager":
        """Async context manager entry."""
        await self.connect()
        return self
    
    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Async context manager exit."""
        await self.disconnect()

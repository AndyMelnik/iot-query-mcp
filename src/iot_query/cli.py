"""CLI entry point for IoT Query MCP Server."""

import asyncio
import sys
from pathlib import Path

import click
import structlog


def setup_logging(level: str = "INFO") -> None:
    """Configure structured logging."""
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            structlog.stdlib.add_logger_name,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer()
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
    
    import logging
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stderr,
        level=getattr(logging, level.upper())
    )


@click.group()
@click.version_option(version="0.1.0", prog_name="iot-query")
def cli():
    """IoT Query MCP Server - PostgreSQL NL→SQL for IoT/Telematics databases."""
    pass


@cli.command()
@click.option(
    "--config", "-c",
    type=click.Path(exists=True, path_type=Path),
    help="Path to config YAML file"
)
@click.option(
    "--log-level", "-l",
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]),
    default="INFO",
    help="Log level"
)
def serve(config: Path | None, log_level: str):
    """Start the MCP server (STDIO transport)."""
    setup_logging(log_level)
    
    from .config import get_settings, reset_settings
    from .mcp import IoTQueryServer
    
    # Load settings
    reset_settings()
    settings = get_settings(config)
    
    # Create and run server
    server = IoTQueryServer(settings)
    
    try:
        asyncio.run(server.run())
    except KeyboardInterrupt:
        asyncio.run(server.shutdown())


@cli.command()
@click.option(
    "--config", "-c",
    type=click.Path(exists=True, path_type=Path),
    help="Path to config YAML file"
)
def validate_config(config: Path | None):
    """Validate configuration file."""
    from .config import Settings
    
    try:
        if config:
            settings = Settings.from_yaml(config)
        else:
            settings = Settings.load()
        
        click.echo("✓ Configuration is valid")
        click.echo(f"  Database: {settings.database.host}:{settings.database.port}/{settings.database.database}")
        click.echo(f"  Schemas: {', '.join(settings.database.schemas_allowlist)}")
        click.echo(f"  NL→SQL Model: {settings.models.nl_to_sql.name}")
        click.echo(f"  Transport: {settings.mcp.transport}")
        
    except Exception as e:
        click.echo(f"✗ Configuration error: {e}", err=True)
        sys.exit(1)


@cli.command()
@click.option(
    "--config", "-c",
    type=click.Path(exists=True, path_type=Path),
    help="Path to config YAML file"
)
def test_connection(config: Path | None):
    """Test database connection."""
    setup_logging("INFO")
    
    from .config import get_settings, reset_settings
    from .db import DatabaseManager
    
    reset_settings()
    settings = get_settings(config)
    
    async def test():
        db = DatabaseManager(settings.database)
        result = await db.connect()
        
        if result.status.value == "connected":
            click.echo("✓ Connected to database")
            click.echo(f"  Version: {result.db_version[:50] if result.db_version else 'N/A'}...")
            click.echo(f"  Schemas: {', '.join(result.allowed_schemas)}")
            await db.disconnect()
        else:
            click.echo(f"✗ Connection failed: {result.error_message}", err=True)
            sys.exit(1)
    
    asyncio.run(test())


@cli.command()
@click.argument("sql")
@click.option(
    "--config", "-c",
    type=click.Path(exists=True, path_type=Path),
    help="Path to config YAML file"
)
def check_sql(sql: str, config: Path | None):
    """Check SQL against firewall policy."""
    from .config import get_settings, reset_settings
    from .guardrails import SQLFirewall
    
    reset_settings()
    get_settings(config)
    
    firewall = SQLFirewall()
    result = firewall.check(sql)
    
    if result.action.value == "allow":
        click.echo("✓ SQL is allowed")
    elif result.action.value == "warn":
        click.echo("⚠ SQL allowed with warnings:")
        for warning in result.warnings:
            click.echo(f"  - {warning}")
    else:
        click.echo("✗ SQL is blocked:")
        for violation in result.violations:
            click.echo(f"  - {violation}")
        sys.exit(1)
    
    if result.tables_accessed:
        click.echo(f"  Tables: {', '.join(result.tables_accessed)}")
    if result.complexity_score:
        click.echo(f"  Complexity: {result.complexity_score}")


@cli.command()
@click.option(
    "--host", "-h",
    default="0.0.0.0",
    help="Host to bind to"
)
@click.option(
    "--port", "-p",
    default=8080,
    type=int,
    help="Port to bind to"
)
@click.option(
    "--log-level", "-l",
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]),
    default="INFO",
    help="Log level"
)
def web(host: str, port: int, log_level: str):
    """Start the web chat interface for testing."""
    setup_logging(log_level)
    
    click.echo(f"🚀 Starting IoT Query Web UI at http://{host}:{port}")
    click.echo(f"   Open http://localhost:{port} in your browser")
    click.echo(f"   Press Ctrl+C to stop")
    
    from .web import run_app
    run_app(host=host, port=port)


def main():
    """Main entry point."""
    cli()


if __name__ == "__main__":
    main()


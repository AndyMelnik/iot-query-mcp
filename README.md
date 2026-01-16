# IoT Query MCP Server

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![MCP](https://img.shields.io/badge/MCP-Compatible-green.svg)](https://modelcontextprotocol.io/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

A Model Context Protocol (MCP) server for safe, read-only natural language querying of Navixy IoT Query databases and designed for smooth data analysis.

Learn more anout [Navixy IoT Query](https://www.navixy.com/docs/analytics)!

> *Inspired by [XiYan-SQL](https://github.com/XGenerationLab/XiYan-SQL) Text-to-SQL research.*

## Features

- 🔒 **Read-Only by Design** - Only SELECT queries allowed, enforced at multiple layers
- 🛡️ **SQL Firewall** - AST-based query analysis with sqlglot for comprehensive security
- 🧠 **NL→SQL** - Natural language to SQL conversion using LLMs
- 🔄 **Auto SQL-Fix** - Automatic retry with error correction
- 📊 **Result Interpretation** - Human-readable analysis of query results
- 📝 **MSchema Format** - Structured schema representation for accurate SQL generation
- ⚡ **Connection Pooling** - Efficient async database access with asyncpg
- 🎯 **Guardrails** - Complexity limits, schema allowlists, automatic LIMIT injection

## Quick Start

### Installation

```bash
# Clone the repository
git clone https://github.com/your-org/iot-mcp.git
cd iot-mcp

# Create virtual environment
python -m venv venv
source venv/bin/activate  # or `venv\Scripts\activate` on Windows

# Install dependencies
pip install -e ".[dev]"
```

### Configuration

1. Copy the example config:
```bash
cp config/config.example.yaml config/config.yaml
```

2. Edit `config/config.yaml` with your database credentials:
```yaml
database:
  host: your-postgres-host.com
  port: 5432
  database: iot_db
  user: readonly_user
  password: ${PG_PASSWORD}  # Set via environment variable
  sslmode: require
  schemas_allowlist:
    - iot
    - analytics
```

3. Set environment variables:
```bash
export PG_PASSWORD="your-password"
export OPENAI_API_KEY="your-api-key"
```

### Running the Server

```bash
# Start the MCP server (STDIO mode)
iot-query serve

# With custom config
iot-query serve --config /path/to/config.yaml

# Test connection
iot-query test-connection

# Validate config
iot-query validate-config
```

### Web Chat Interface (Testing UI)

For testing and development, you can run a web-based chat interface:

```bash
# Start the web UI
iot-query web

# With custom host/port
iot-query web --host 0.0.0.0 --port 8080
```

Then open http://localhost:8080 in your browser.

**Features:**
- 🔗 Enter PostgreSQL DSN and OpenAI API key directly in the UI
- 💬 Chat interface for natural language queries
- 🔀 Two modes: **SQL Only** (generate SQL) or **Full Cycle** (NL→SQL→Execute→Interpret)
- 📊 Live results with interpretation
- 🎨 Modern dark theme UI
- 📦 Embeddable widget at `/embed`

![Web UI Screenshot](docs/web-ui.png)

### Claude Desktop Integration

Add to your Claude Desktop config (`~/Library/Application Support/Claude/claude_desktop_config.json`).

See [claude_desktop_config.example.json](claude_desktop_config.example.json) for a template:

```json
{
  "mcpServers": {
    "iot-query": {
      "command": "/path/to/venv/bin/python",
      "args": ["-m", "iot_query.cli", "serve", "--config", "/path/to/config.yaml"],
      "env": {
        "PG_PASSWORD": "your-password",
        "OPENAI_API_KEY": "your-api-key"
      }
    }
  }
}
```

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                     MCP Layer                                │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────────────┐ │
│  │   Tools     │  │  Resources  │  │   Typed Responses   │ │
│  └─────────────┘  └─────────────┘  └─────────────────────┘ │
└─────────────────────────────────────────────────────────────┘
                              │
┌─────────────────────────────────────────────────────────────┐
│                   Guardrails Layer                           │
│  ┌─────────────────┐  ┌───────────────┐  ┌───────────────┐ │
│  │  SQL Firewall   │  │    Policy     │  │    Limits     │ │
│  │  (AST parsing)  │  │  Enforcement  │  │ (rows/joins)  │ │
│  └─────────────────┘  └───────────────┘  └───────────────┘ │
└─────────────────────────────────────────────────────────────┘
                              │
┌─────────────────────────────────────────────────────────────┐
│                     LLM Layer                                │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────────────┐ │
│  │  NL→SQL     │  │  SQL Fixer  │  │    Interpreter      │ │
│  │  Generator  │  │  (3 retries)│  │   (Summarization)   │ │
│  └─────────────┘  └─────────────┘  └─────────────────────┘ │
└─────────────────────────────────────────────────────────────┘
                              │
┌─────────────────────────────────────────────────────────────┐
│                    Database Layer                            │
│  ┌─────────────────┐  ┌───────────────────────────────────┐ │
│  │ Connection Pool │  │      Schema Introspection         │ │
│  │    (asyncpg)    │  │  (tables/columns/FK/samples)      │ │
│  └─────────────────┘  └───────────────────────────────────┘ │
└─────────────────────────────────────────────────────────────┘
```

## MCP Tools

### System Tools

| Tool | Description |
|------|-------------|
| `db_connect` | Connect to PostgreSQL database |
| `db_disconnect` | Close database connection |
| `db_list_schemas` | List accessible schemas |
| `db_list_tables` | List tables in a schema |
| `db_describe_table` | Get table details (columns, types, constraints) |
| `db_list_relationships` | List foreign key relationships |
| `sql_execute` | Execute a validated SQL query |
| `sql_explain_error` | Get human-readable error explanation |

### Analytics Tools

| Tool | Description |
|------|-------------|
| `nl_to_sql` | Convert natural language to SQL (without executing) |
| `query` | End-to-end: NL→SQL→Execute→Interpret |
| `interpreter` | Interpret raw query results |

## MCP Resources

| Resource URI | Description |
|-------------|-------------|
| `postgresql://` | Database overview and policy |
| `postgresql://schema/{name}` | Schema tables and views |
| `postgresql://schema/{name}/graph` | Entity relationship graph |
| `postgresql://schema/{name}/table/{table}` | Table description |
| `postgresql://schema/{name}/table/{table}/sample` | Sample data |

## Security Features

### SQL Firewall

The firewall uses AST-based analysis (sqlglot) to validate queries:

- ✅ **Statement Type**: Only SELECT allowed (including WITH...SELECT)
- ✅ **Keyword Blocking**: INSERT, UPDATE, DELETE, DROP, etc.
- ✅ **Schema Access**: Allowlist-based access control
- ✅ **Complexity Limits**: Max joins, CTEs, subqueries
- ✅ **Auto-LIMIT**: Automatically adds LIMIT if missing
- ✅ **Multi-Statement**: Blocks multiple statements (SQL injection prevention)

### Configuration Example

```yaml
guardrails:
  deny_keywords:
    - insert
    - update
    - delete
    - drop
    - pg_sleep  # Prevent timing attacks
    - dblink    # Prevent lateral movement
  
  max_joins: 6
  max_cte: 5
  max_subqueries: 3
  
  require_limit: true
  block_select_star: false
  block_system_catalogs: true
```

## Key Patterns

1. **MSchema Format**: Structured schema representation for LLM prompting
2. **SQL Fix Loop**: Automatic retry with error correction (up to 3 attempts)
3. **Schema Context**: Rich context including column types, examples, and relationships
4. **Result Interpretation**: Human-readable analysis of query results
5. **IoT Domain Context**: Built-in knowledge of telematics data structures

## Development

### Running Tests

```bash
# Run all tests
pytest

# With coverage
pytest --cov=iot_query

# Run specific test file
pytest tests/test_firewall.py -v
```

### Check SQL Against Firewall

```bash
iot-query check-sql "SELECT * FROM iot.devices LIMIT 10"
```

### Project Structure

```
iot-mcp/
├── src/iot_query/
│   ├── __init__.py
│   ├── cli.py              # CLI entry point
│   ├── config.py           # Configuration management
│   ├── models.py           # Pydantic data models
│   ├── db/
│   │   ├── connection.py   # Database connection pool
│   │   ├── executor.py     # Query execution
│   │   └── introspection.py # Schema introspection
│   ├── guardrails/
│   │   ├── firewall.py     # SQL firewall (AST-based)
│   │   └── policy.py       # Security policies
│   ├── llm/
│   │   ├── client.py       # LLM API clients
│   │   ├── nl2sql.py       # NL→SQL generator
│   │   ├── sql_fixer.py    # SQL error fixer
│   │   ├── interpreter.py  # Result interpreter
│   │   └── prompts.py      # Prompt templates
│   └── mcp/
│       └── server.py       # MCP server implementation
├── config/
│   ├── config.yaml         # Main configuration
│   └── config.example.yaml # Example configuration
├── tests/
│   ├── test_firewall.py
│   ├── test_models.py
│   └── test_config.py
├── pyproject.toml
├── requirements.txt
└── README.md
```

## Configuration Reference

See [config/config.example.yaml](config/config.example.yaml) for full configuration options.

### Key Configuration Sections

| Section | Description |
|---------|-------------|
| `mcp` | Transport settings (stdio/sse) |
| `database` | PostgreSQL connection and limits |
| `guardrails` | SQL firewall and complexity limits |
| `models` | LLM configuration for NL→SQL |
| `observability` | Logging and metrics |
| `cache` | Schema caching settings |

## License

Apache License 2.0 - see [LICENSE](LICENSE) for details.

## References

- [Model Context Protocol](https://modelcontextprotocol.io/) - MCP Specification
- [XiYan-SQL](https://github.com/XGenerationLab/XiYan-SQL) - Inspiration for Text-to-SQL patterns


"""Security policy definitions for SQL firewall."""

from dataclasses import dataclass, field

from ..config import get_settings, GuardrailsConfig


@dataclass
class SecurityPolicy:
    """Security policy for SQL query validation."""
    
    # Blocked keywords (case-insensitive)
    deny_keywords: set[str] = field(default_factory=set)
    
    # Complexity limits
    max_joins: int = 6
    max_cte: int = 5
    max_subqueries: int = 3
    max_depth: int = 10
    
    # Query requirements
    require_limit: bool = True
    default_limit: int = 500
    max_limit: int = 5000
    
    # Safety policies
    block_select_star: bool = False
    require_schema_qualifier: bool = False
    block_system_catalogs: bool = True
    
    # Allowed schemas
    allowed_schemas: set[str] = field(default_factory=set)
    
    # Allowed system views (exceptions to block_system_catalogs)
    allowed_system_views: set[str] = field(default_factory=set)
    
    @classmethod
    def from_config(cls, config: GuardrailsConfig | None = None) -> "SecurityPolicy":
        """Create policy from configuration."""
        settings = get_settings()
        config = config or settings.guardrails
        db_config = settings.database
        
        return cls(
            deny_keywords=set(kw.lower() for kw in config.deny_keywords),
            max_joins=config.max_joins,
            max_cte=config.max_cte,
            max_subqueries=config.max_subqueries,
            max_depth=config.max_depth,
            require_limit=config.require_limit,
            default_limit=db_config.default_limit,
            max_limit=db_config.max_limit,
            block_select_star=config.block_select_star,
            require_schema_qualifier=config.require_schema_qualifier,
            block_system_catalogs=config.block_system_catalogs,
            allowed_schemas=set(db_config.schemas_allowlist),
            allowed_system_views=set(v.lower() for v in config.allowed_system_views)
        )
    
    def is_system_view_allowed(self, schema: str, table: str) -> bool:
        """Check if a system view is in the allowed list."""
        full_name = f"{schema}.{table}".lower()
        return full_name in self.allowed_system_views
    
    def is_schema_allowed(self, schema: str) -> bool:
        """Check if schema is in allowlist."""
        return schema.lower() in {s.lower() for s in self.allowed_schemas}

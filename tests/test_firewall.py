"""Tests for SQL Firewall."""

import pytest

from iot_query.guardrails.firewall import SQLFirewall
from iot_query.guardrails.policy import SecurityPolicy
from iot_query.models import PolicyAction


@pytest.fixture
def policy():
    """Create test security policy."""
    return SecurityPolicy(
        deny_keywords={"insert", "update", "delete", "drop", "alter", "create"},
        max_joins=3,
        max_cte=2,
        max_subqueries=2,
        max_depth=5,
        require_limit=True,
        default_limit=100,
        max_limit=1000,
        block_select_star=False,
        block_system_catalogs=True,
        allowed_schemas={"iot", "analytics", "public"},
        allowed_system_views={"information_schema.tables", "information_schema.columns"}
    )


@pytest.fixture
def firewall(policy):
    """Create firewall with test policy."""
    return SQLFirewall(policy)


class TestBasicQueries:
    """Test basic SELECT query handling."""
    
    def test_simple_select_allowed(self, firewall):
        """Simple SELECT should be allowed."""
        result = firewall.check("SELECT id, name FROM iot.devices LIMIT 10")
        assert result.action == PolicyAction.ALLOW
        assert not result.violations
    
    def test_select_with_where(self, firewall):
        """SELECT with WHERE clause should be allowed."""
        result = firewall.check(
            "SELECT * FROM iot.sensors WHERE status = 'active' LIMIT 50"
        )
        assert result.action in (PolicyAction.ALLOW, PolicyAction.WARN)
        assert not result.violations
    
    def test_select_with_join(self, firewall):
        """SELECT with JOIN should be allowed."""
        result = firewall.check("""
            SELECT d.name, s.value 
            FROM iot.devices d
            JOIN iot.sensors s ON d.id = s.device_id
            WHERE d.status = 'online'
            LIMIT 100
        """)
        assert result.action in (PolicyAction.ALLOW, PolicyAction.WARN)
        assert not result.violations


class TestBlockedStatements:
    """Test that dangerous statements are blocked."""
    
    def test_insert_blocked(self, firewall):
        """INSERT should be blocked."""
        result = firewall.check("INSERT INTO iot.devices (name) VALUES ('test')")
        assert result.action == PolicyAction.BLOCK
        assert any("insert" in v.lower() for v in result.violations)
    
    def test_update_blocked(self, firewall):
        """UPDATE should be blocked."""
        result = firewall.check("UPDATE iot.devices SET name = 'test' WHERE id = 1")
        assert result.action == PolicyAction.BLOCK
        assert any("update" in v.lower() for v in result.violations)
    
    def test_delete_blocked(self, firewall):
        """DELETE should be blocked."""
        result = firewall.check("DELETE FROM iot.devices WHERE id = 1")
        assert result.action == PolicyAction.BLOCK
        assert any("delete" in v.lower() for v in result.violations)
    
    def test_drop_blocked(self, firewall):
        """DROP should be blocked."""
        result = firewall.check("DROP TABLE iot.devices")
        assert result.action == PolicyAction.BLOCK
        assert any("drop" in v.lower() for v in result.violations)
    
    def test_alter_blocked(self, firewall):
        """ALTER should be blocked."""
        result = firewall.check("ALTER TABLE iot.devices ADD COLUMN test TEXT")
        assert result.action == PolicyAction.BLOCK
        assert any("alter" in v.lower() for v in result.violations)
    
    def test_create_blocked(self, firewall):
        """CREATE should be blocked."""
        result = firewall.check("CREATE TABLE test (id INT)")
        assert result.action == PolicyAction.BLOCK
        assert any("create" in v.lower() for v in result.violations)


class TestMultipleStatements:
    """Test that multiple statements are blocked."""
    
    def test_multiple_statements_blocked(self, firewall):
        """Multiple statements should be blocked."""
        result = firewall.check("SELECT 1; SELECT 2")
        assert result.action == PolicyAction.BLOCK
        assert any("multiple" in v.lower() for v in result.violations)
    
    def test_statement_with_injection_attempt(self, firewall):
        """SQL injection attempts should be blocked."""
        result = firewall.check("SELECT * FROM iot.devices; DROP TABLE iot.devices--")
        assert result.action == PolicyAction.BLOCK


class TestSchemaAccess:
    """Test schema access control."""
    
    def test_allowed_schema(self, firewall):
        """Queries to allowed schemas should pass."""
        result = firewall.check("SELECT * FROM iot.devices LIMIT 10")
        assert result.action in (PolicyAction.ALLOW, PolicyAction.WARN)
    
    def test_blocked_schema(self, firewall):
        """Queries to non-allowed schemas should be blocked."""
        result = firewall.check("SELECT * FROM secret.passwords LIMIT 10")
        assert result.action == PolicyAction.BLOCK
        assert any("schema" in v.lower() or "allowlist" in v.lower() for v in result.violations)
    
    def test_system_catalog_blocked(self, firewall):
        """System catalogs should be blocked by default."""
        result = firewall.check("SELECT * FROM pg_catalog.pg_tables LIMIT 10")
        assert result.action == PolicyAction.BLOCK
    
    def test_allowed_system_view(self, firewall):
        """Whitelisted system views should be allowed."""
        result = firewall.check(
            "SELECT * FROM information_schema.tables WHERE table_schema = 'iot' LIMIT 10"
        )
        # Should not block for system catalog reason
        blocked_for_catalog = any(
            "system" in v.lower() and "catalog" in v.lower() 
            for v in result.violations
        )
        assert not blocked_for_catalog or result.action != PolicyAction.BLOCK


class TestComplexity:
    """Test complexity limits."""
    
    def test_too_many_joins_blocked(self, firewall):
        """Queries with too many JOINs should be blocked."""
        result = firewall.check("""
            SELECT *
            FROM iot.t1
            JOIN iot.t2 ON t1.id = t2.t1_id
            JOIN iot.t3 ON t2.id = t3.t2_id
            JOIN iot.t4 ON t3.id = t4.t3_id
            JOIN iot.t5 ON t4.id = t5.t4_id
            LIMIT 10
        """)
        assert result.action == PolicyAction.BLOCK
        assert any("join" in v.lower() for v in result.violations)
    
    def test_acceptable_joins(self, firewall):
        """Queries with acceptable JOINs should pass."""
        result = firewall.check("""
            SELECT *
            FROM iot.t1
            JOIN iot.t2 ON t1.id = t2.t1_id
            JOIN iot.t3 ON t2.id = t3.t2_id
            LIMIT 10
        """)
        assert result.action in (PolicyAction.ALLOW, PolicyAction.WARN)


class TestLimitHandling:
    """Test LIMIT clause handling."""
    
    def test_auto_limit_added(self, firewall):
        """LIMIT should be auto-added when missing."""
        result = firewall.check("SELECT * FROM iot.devices")
        assert result.action in (PolicyAction.ALLOW, PolicyAction.WARN)
        if result.modified_sql:
            assert "LIMIT" in result.modified_sql.upper()
        assert any("limit" in w.lower() for w in result.warnings)
    
    def test_excessive_limit_reduced(self, firewall):
        """Excessive LIMIT should be reduced."""
        result = firewall.check("SELECT * FROM iot.devices LIMIT 10000")
        assert result.action in (PolicyAction.ALLOW, PolicyAction.WARN)
        if result.modified_sql:
            assert "1000" in result.modified_sql  # max_limit from policy


class TestCTE:
    """Test Common Table Expression handling."""
    
    def test_simple_cte_allowed(self, firewall):
        """Simple CTE should be allowed."""
        result = firewall.check("""
            WITH active_devices AS (
                SELECT * FROM iot.devices WHERE status = 'active'
            )
            SELECT * FROM active_devices LIMIT 10
        """)
        assert result.action in (PolicyAction.ALLOW, PolicyAction.WARN)
    
    def test_too_many_ctes_blocked(self, firewall):
        """Too many CTEs should be blocked."""
        result = firewall.check("""
            WITH cte1 AS (SELECT 1),
                 cte2 AS (SELECT 2),
                 cte3 AS (SELECT 3)
            SELECT * FROM cte1, cte2, cte3 LIMIT 10
        """)
        assert result.action == PolicyAction.BLOCK
        assert any("cte" in v.lower() for v in result.violations)


class TestValidateAndModify:
    """Test validate_and_modify method."""
    
    def test_returns_modified_sql(self, firewall):
        """Should return modified SQL when LIMIT is added."""
        sql = "SELECT * FROM iot.devices"
        modified, check = firewall.validate_and_modify(sql)
        
        if check.action != PolicyAction.BLOCK:
            # Modified SQL should have LIMIT
            assert "LIMIT" in modified.upper() or check.modified_sql is None
    
    def test_blocked_returns_original(self, firewall):
        """Should return original SQL when blocked."""
        sql = "DELETE FROM iot.devices"
        modified, check = firewall.validate_and_modify(sql)
        
        assert check.action == PolicyAction.BLOCK
        assert modified == sql


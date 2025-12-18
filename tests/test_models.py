"""Tests for data models."""

import pytest

from iot_query.models import (
    ColumnInfo,
    MSchemaColumn,
    MSchemaContext,
    MSchemaTable,
    Relationship,
    TableDescription,
)


class TestMSchemaContext:
    """Test MSchema context generation."""
    
    def test_empty_context(self):
        """Empty context should generate minimal output."""
        ctx = MSchemaContext()
        output = ctx.to_prompt_string()
        
        assert "postgresql" in output.lower()
        assert "Tables:" in output
    
    def test_single_table_context(self):
        """Single table context should include all column info."""
        ctx = MSchemaContext(
            tables=[
                MSchemaTable(
                    schema_name="iot",
                    table_name="devices",
                    comment="IoT devices table",
                    columns=[
                        MSchemaColumn(
                            name="id",
                            type="integer",
                            nullable=False,
                            is_pk=True
                        ),
                        MSchemaColumn(
                            name="name",
                            type="varchar(255)",
                            nullable=False,
                            comment="Device name"
                        ),
                        MSchemaColumn(
                            name="created_at",
                            type="timestamp",
                            nullable=False,
                            examples=["2024-01-01", "2024-01-02"]
                        )
                    ],
                    primary_key=["id"]
                )
            ]
        )
        
        output = ctx.to_prompt_string()
        
        assert "iot.devices" in output
        assert "IoT devices table" in output
        assert "id" in output
        assert "[PK]" in output
        assert "name" in output
        assert "Device name" in output
        assert "created_at" in output
        assert "examples:" in output
    
    def test_foreign_key_representation(self):
        """Foreign keys should be properly represented."""
        ctx = MSchemaContext(
            tables=[
                MSchemaTable(
                    schema_name="iot",
                    table_name="sensors",
                    columns=[
                        MSchemaColumn(
                            name="device_id",
                            type="integer",
                            is_fk=True,
                            fk_ref="iot.devices"
                        )
                    ]
                )
            ]
        )
        
        output = ctx.to_prompt_string()
        
        assert "[FK" in output
        assert "iot.devices" in output
    
    def test_relationships_section(self):
        """Relationships should be included when present."""
        ctx = MSchemaContext(
            tables=[
                MSchemaTable(schema_name="iot", table_name="sensors", columns=[])
            ],
            relationships=[
                Relationship(
                    constraint_name="fk_device",
                    source_schema="iot",
                    source_table="sensors",
                    source_columns=["device_id"],
                    target_schema="iot",
                    target_table="devices",
                    target_columns=["id"]
                )
            ]
        )
        
        output = ctx.to_prompt_string()
        
        assert "Relationships:" in output
        assert "sensors" in output
        assert "devices" in output


class TestTableDescription:
    """Test TableDescription model."""
    
    def test_column_info(self):
        """Column info should serialize correctly."""
        col = ColumnInfo(
            name="temperature",
            data_type="numeric(10,2)",
            is_nullable=True,
            default_value="0.0",
            comment="Temperature in Celsius",
            is_primary_key=False,
            is_foreign_key=False
        )
        
        data = col.model_dump()
        
        assert data["name"] == "temperature"
        assert data["data_type"] == "numeric(10,2)"
        assert data["is_nullable"] is True
        assert data["comment"] == "Temperature in Celsius"
    
    def test_table_description_full(self):
        """Full table description should include all components."""
        desc = TableDescription(
            schema_name="iot",
            table_name="readings",
            table_type="table",
            comment="Sensor readings",
            columns=[
                ColumnInfo(name="id", data_type="bigint", is_nullable=False, is_primary_key=True),
                ColumnInfo(name="value", data_type="numeric", is_nullable=True)
            ],
            row_estimate=1000000,
            is_safe_to_query=True
        )
        
        data = desc.model_dump()
        
        assert data["schema_name"] == "iot"
        assert data["table_name"] == "readings"
        assert len(data["columns"]) == 2
        assert data["row_estimate"] == 1000000


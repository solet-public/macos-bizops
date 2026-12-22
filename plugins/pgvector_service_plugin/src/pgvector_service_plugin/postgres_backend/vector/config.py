"""Configuration model for pgvector-backed plugins."""

from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator


def _get_default_schema() -> str:
    from ananta.core.config.environment_config import EnvironmentConfig

    return EnvironmentConfig.solet_name()


class PGVectorConfig(BaseModel):
    """Configuration for a pgvector-backed plugin.

    Attributes:
        host: PostgreSQL server host address
        port: PostgreSQL server port
        database: Database name
        user: Database user
        password: Database password
        db_schema: PostgreSQL schema for vector tables (defaults to SOLET_NAME)
        pool_size: Connection pool size
        hnsw_m: HNSW index parameter - max number of connections per layer
        hnsw_ef_construction: HNSW index parameter - size of dynamic candidate list
        hnsw_ef_search: hnsw.ef_search of the search pool - HNSW search candidate list size
        hnsw_iterative_scan: hnsw.iterative_scan of the search pool (pgvector 0.8.0 or later)
        hnsw_search_namespaces: Namespaces whose searches run on the search pool
        hnsw_search_seqscan_off: Whether the search pool also sets enable_seqscan=off
        hnsw_search_pool_size: Search pool size (at most pool_size)
    """

    host: str = Field(default="localhost", description="PostgreSQL host")
    port: int = Field(default=5432, ge=1, le=65535, description="PostgreSQL port")
    database: str = Field(default="ananta_db", description="Database name")
    user: str = Field(default="ananta_user", description="Database user")
    password: str = Field(default="change_me", description="Database password")
    db_schema: str | None = Field(
        default=None,
        description="Schema for vector tables (defaults to SOLET_NAME)",
    )

    @property
    def schema_name(self) -> str:
        """Get the schema name (guaranteed non-None after construction)."""
        if self.db_schema is None:
            raise RuntimeError("db_schema should be set by model_validator")
        return self.db_schema

    pool_size: int = Field(default=10, ge=1, description="Connection pool size")
    hnsw_m: int = Field(default=16, ge=1, description="HNSW max connections per layer")
    hnsw_ef_construction: int = Field(default=64, ge=1, description="HNSW construction candidate list size")
    hnsw_ef_search: int = Field(default=200, ge=1, le=1000, description="Search pool hnsw.ef_search")
    hnsw_iterative_scan: Literal["off", "strict_order", "relaxed_order"] = Field(default="strict_order", description="Search pool hnsw.iterative_scan")
    # The one namespace today is the memory recall table (MEMORY_VECTOR_NAMESPACE
    # in ananta.services.memory_service.actr.vector_schema; a smoke ties the two).
    hnsw_search_namespaces: list[str] = Field(
        default_factory=lambda: ["memory_vectors"],
        description="Namespaces whose searches run on the search pool",
    )
    hnsw_search_seqscan_off: bool = Field(default=True, description="Search pool sets enable_seqscan=off")
    hnsw_search_pool_size: int = Field(default=2, ge=1, description="Search pool size (at most pool_size)")

    @model_validator(mode="after")
    def set_schema_from_solet_name(self) -> Self:
        """Default db_schema to solet name if not explicitly set."""
        if self.db_schema is None:
            self.db_schema = _get_default_schema()
        return self

    @model_validator(mode="after")
    def check_search_pool_size(self) -> Self:
        """Refuse a search pool larger than the default pool."""
        if self.hnsw_search_pool_size > self.pool_size:
            raise ValueError(f"hnsw_search_pool_size {self.hnsw_search_pool_size} is above pool_size {self.pool_size}")
        return self

    def hnsw_search_settings(self) -> dict[str, str]:
        """The search pool's session settings, as Postgres setting name to value."""
        settings = {
            "hnsw.ef_search": str(self.hnsw_ef_search),
            "hnsw.iterative_scan": self.hnsw_iterative_scan,
        }
        if self.hnsw_search_seqscan_off:
            settings["enable_seqscan"] = "off"
        return settings

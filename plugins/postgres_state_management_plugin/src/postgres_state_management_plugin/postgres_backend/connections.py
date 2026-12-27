import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import PostgresConfig

logger = logging.getLogger(__name__.rpartition(".")[0] + ".provider")


class ConnectionSource:
    def __init__(
        self,
        config: PostgresConfig,
        pool_builder: Callable[..., ConnectionPool[Any]] | None,
    ) -> None:
        self.config = config
        self._pool: ConnectionPool[Any] | None = None
        self._initialized = False
        self._pool_builder = pool_builder

    @property
    def initialized(self) -> bool:
        return self._initialized

    @property
    def is_ready(self) -> bool:
        return self._initialized and bool(self._pool)

    def _get_connection_string(self) -> str:
        """
        Build PostgreSQL connection string.

        Returns:
            Connection string for psycopg
        """
        # Set search_path to include the configured schema so unqualified table references work
        search_path = f"{self.config.schema_name},public"
        return f"host={self.config.host} port={self.config.port} dbname={self.config.database} user={self.config.user} password={self.config.password} connect_timeout={self.config.connection_timeout} options=-csearch_path={search_path}"

    @contextmanager
    def initialize(self) -> Generator[bool]:
        """
        Initialize the connection pool.

        Raises:
            psycopg.OperationalError: If connection fails
        """
        logger.debug(f"PostgresProvider.initialize() called, current _initialized={self._initialized}")
        if self._initialized:
            yield False
            return

        try:
            # Create connection pool — via injected builder (RDS) or local conninfo
            try:
                if self._pool_builder is not None:
                    logger.debug("Building connection pool via injected pool_builder")
                    self._pool = self._pool_builder(self.config)
                else:
                    conninfo = self._get_connection_string()
                    logger.debug("Attempting to create connection pool")
                    self._pool = ConnectionPool(
                        conninfo=conninfo,
                        min_size=1,
                        max_size=self.config.pool_size,
                        timeout=self.config.connection_timeout,
                    )

                logger.debug(f"Connection pool created with size {self.config.pool_size}")

                # Mark as initialized BEFORE creating schema
                # (schema creation needs get_connection())
                self._initialized = True
                logger.debug("PostgresProvider marked as initialized before schema operations")

                yield True

                logger.debug("PostgresProvider initialization complete")

            except (psycopg.OperationalError, OSError) as conn_error:
                # FAIL FAST: Database connection is REQUIRED for platform operation
                error_msg = (
                    f"FATAL: Cannot connect to PostgreSQL database.\n"
                    f"  Host: {self.config.host}\n"
                    f"  Port: {self.config.port}\n"
                    f"  Database: {self.config.database}\n"
                    f"  Error: {conn_error}\n"
                    f"\n"
                    f"The Ananta platform CANNOT function without database access.\n"
                    f"Please verify:\n"
                    f"  1. PostgreSQL is running\n"
                    f"  2. Connection details are correct in config\n"
                    f"  3. Database exists and is accessible\n"
                    f"  4. User has necessary permissions\n"
                    f"\n"
                    f"Fix the issue and restart the platform."
                )
                logger.critical(error_msg)

                # FAIL FAST AND LOUDLY - DO NOT SUPPRESS
                raise RuntimeError(error_msg) from conn_error

        except Exception as e:
            logger.error(f"Failed to initialize PostgresProvider: {type(e).__name__}: {e}")
            raise

    @contextmanager
    def get_connection(self) -> Generator[psycopg.Connection[Any]]:
        """
        Get database connection from pool.

        Yields:
            Database connection with dict_row factory and autocommit enabled

        Raises:
            RuntimeError: If provider not initialized or pool not available
        """
        if not self._initialized:
            raise RuntimeError("PostgresProvider not initialized. Call initialize() first.")

        if not self._pool:
            raise RuntimeError("PostgreSQL connection pool not available. PostgreSQL server may not be running.")

        conn = self._pool.getconn()
        try:
            # CRITICAL FIX: Enable autocommit for immediate transaction visibility
            # This ensures all writes are immediately visible to other connections
            # matching SQLite's default behavior and preventing race conditions
            # in action queue polling and conversation history reads
            conn.autocommit = True

            # Set row factory to return dicts
            conn.row_factory = dict_row  # type: ignore[assignment]
            yield conn
        finally:
            self._pool.putconn(conn)

    @contextmanager
    def get_transactional_connection(self) -> Generator[psycopg.Connection[Any]]:
        """
        Get a database connection with autocommit DISABLED for atomic multi-statement work.

        Use this for the schema-lifecycle DDL+ownership-row apply path: every emitted
        DDL op plus its ownership-table updates must commit together or roll back together.
        On exit, commits if no exception was raised; rolls back otherwise.

        Yields:
            Database connection with autocommit=False and dict_row factory.

        Raises:
            RuntimeError: If provider not initialized or pool not available.
        """
        if not self._initialized:
            raise RuntimeError("PostgresProvider not initialized. Call initialize() first.")

        if not self._pool:
            raise RuntimeError("PostgreSQL connection pool not available. PostgreSQL server may not be running.")

        conn = self._pool.getconn()
        try:
            conn.autocommit = False
            conn.row_factory = dict_row  # type: ignore[assignment]
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            self._pool.putconn(conn)

    def close(self) -> None:
        """Close connection pool."""
        if self._pool:
            self._pool.close()
            logger.debug("Connection pool closed")

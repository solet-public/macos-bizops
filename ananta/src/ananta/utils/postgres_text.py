"""Text normalization shared by PostgreSQL write paths."""


def sanitize_postgres_text(value: str) -> str:
    """Remove actual NUL characters, which PostgreSQL text cannot store."""
    return value.replace("\x00", "")

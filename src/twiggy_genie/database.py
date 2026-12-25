"""Database access (Lecture 07/08 pattern).

One place owns connections: connect timeout 5s, statement timeout 5s, so a
stuck query can never hang the whole app. Callers always use %s placeholders
(psycopg binds values safely — never build SQL by string concatenation).
"""

import psycopg

from twiggy_genie.config import get_settings


def get_connection() -> psycopg.Connection:
    return psycopg.connect(
        get_settings().database_url,
        connect_timeout=5,
        options="-c statement_timeout=5000",
    )


def database_version() -> str:
    with get_connection() as conn:
        row = conn.execute("SELECT version()").fetchone()
    return row[0]

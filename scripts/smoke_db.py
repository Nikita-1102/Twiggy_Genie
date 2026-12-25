"""Step 2 smoke test: settings load + Postgres connection.

Run from project root:  uv run python scripts/smoke_db.py
(with Postgres up:      docker compose up -d --wait)
Prints PASS only if the DB really answered. Password is never printed.
"""

from urllib.parse import urlparse

from twiggy_genie.config import get_settings
from twiggy_genie.database import database_version


def main() -> None:
    settings = get_settings()
    parsed = urlparse(settings.database_url)
    print(
        f"[1] config loaded: db={parsed.path.lstrip('/')} "
        f"host={parsed.hostname} port={parsed.port} (password hidden)"
    )

    version = database_version()
    print(f"[2] connected: {version.split(' on ')[0]}")
    print("SMOKE PASS")


if __name__ == "__main__":
    main()

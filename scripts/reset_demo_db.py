"""Safely recreate only the project's disposable SQLite demo database."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy.engine import make_url


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEMO_CONFIG = PROJECT_ROOT / ".env.demo.example"
EXPECTED_DATABASE = (PROJECT_ROOT / "paysplit-demo.db").resolve()


def main() -> None:
    config = dotenv_values(DEMO_CONFIG)
    if config.get("DEMO_MODE", "").lower() != "true" or config.get("APP_ENV") != "development":
        raise SystemExit("Refusing reset: demo config is not explicitly in development DEMO_MODE")
    database_url = make_url(config.get("DATABASE_URL", ""))
    if database_url.get_backend_name() != "sqlite" or database_url.database in (None, ":memory:"):
        raise SystemExit("Refusing reset: only a file-backed SQLite demo database is allowed")
    database_path = Path(database_url.database)
    if not database_path.is_absolute():
        database_path = PROJECT_ROOT / database_path
    database_path = database_path.resolve()
    if database_path != EXPECTED_DATABASE:
        raise SystemExit(f"Refusing reset: database must be exactly {EXPECTED_DATABASE}")

    if database_path.exists():
        database_path.unlink()
    environment = os.environ.copy()
    environment.update({key: str(value) for key, value in config.items() if value is not None})
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                   cwd=PROJECT_ROOT, env=environment, check=True)
    print(f"Recreated disposable demo database: {database_path.name}")


if __name__ == "__main__":
    main()

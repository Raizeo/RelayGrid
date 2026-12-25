from pathlib import Path

import psycopg
from sqlalchemy.engine import make_url

from app.db.database import DATABASE_URL


def migrate() -> None:
    dsn = make_url(DATABASE_URL).set(drivername="postgresql").render_as_string(hide_password=False)
    migration_dir = Path(__file__).resolve().parents[2] / "migrations"
    for migration in sorted(migration_dir.glob("*.sql")):
        sql = migration.read_text(encoding="utf-8")
        statements = [statement.strip() for statement in sql.split(";") if statement.strip()]
        with psycopg.connect(dsn) as connection:
            for statement in statements:
                connection.execute(statement)
        print(f"Applied {migration.name}")


if __name__ == "__main__":
    migrate()

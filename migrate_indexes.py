"""Non-destructive database index migration script for CricScorer PostgreSQL (Neon) and SQLite.

Usage:
    python migrate_indexes.py --dry-run
    python migrate_indexes.py
"""

import argparse
import json
import os

# Load .env if present (mirrors app.py without touching config)
_env_path = os.path.join(os.path.dirname(__file__), ".env")
if os.path.isfile(_env_path):
    with open(_env_path, "r", encoding="utf-8") as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                _k = _k.strip()
                _v = _v.strip().strip("'\"")
                if _k and _k not in os.environ:
                    os.environ[_k] = _v

import postgres_db


def main():
    parser = argparse.ArgumentParser(description="Create non-destructive CricScorer performance indexes.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect existing indexes and print DDL without applying.")
    args = parser.parse_args()

    db_url = os.environ.get("DATABASE_URL", "").strip()
    if db_url:
        res = postgres_db.ensure_postgres_indexes(database_url=db_url, concurrently=True, dry_run=args.dry_run)
        print(json.dumps({"backend": "postgres", "dry_run": args.dry_run, **res}, indent=2))
    else:
        conn = postgres_db._get_sqlite_connection()
        postgres_db.ensure_postgres_schema(conn, commit=True)
        conn.close()
        print(json.dumps({
            "backend": "sqlite",
            "dry_run": args.dry_run,
            "indexes": [name for name, _, _ in postgres_db.PERFORMANCE_INDEX_DEFINITIONS],
        }, indent=2))


if __name__ == "__main__":
    main()

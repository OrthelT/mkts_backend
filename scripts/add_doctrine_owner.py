"""One-off: add ``fittings_doctrine.owner`` to the shared fittings database.

The owner is a record of who a doctrine belongs to. Existing doctrines get the
default owner, the first entry of ``[doctrines] owners`` in settings.toml.

The replica is pulled, altered through the sync-dialect engine, then pushed.
pyturso records ``ALTER TABLE ... ADD COLUMN`` in its change queue as that
statement, so the push replays it on Turso. (``ALTER TABLE ... RENAME`` is the
form that never reaches the remote.) Confirm the column on the remote after
the first run: this path has not been used against a Turso remote before.

Run it before using a ``fit-manager`` build that reads or writes ``owner``.

Dry-run by default. Pass --apply to write.
"""
from __future__ import annotations

import argparse
import sys

from sqlalchemy import text

from mkts_backend.config.db_config import DatabaseConfig
from mkts_backend.config.settings_service import SettingsService


def has_owner(db: DatabaseConfig) -> bool:
    with db.engine.connect() as conn:
        rows = conn.execute(text("PRAGMA table_info(fittings_doctrine)")).fetchall()
    return any(r.name == "owner" for r in rows)


def add_owner(*, apply: bool) -> bool:
    db = DatabaseConfig("fittings")
    print(f"=== {db.alias} ({db.path}) ===")
    db.pull()
    if has_owner(db):
        print("fittings_doctrine.owner already present.")
        return True
    default = SettingsService().doctrine_owners[0].replace("'", "''")
    ddl = f"ALTER TABLE fittings_doctrine ADD COLUMN owner TEXT NOT NULL DEFAULT '{default}'"
    print(ddl)
    if not apply:
        print("DRY RUN — pass --apply to execute.")
        return True
    with db.engine.begin() as conn:
        conn.execute(text(ddl))
    db.push()
    ok = has_owner(db)
    print("OK" if ok else "FAIL: fittings_doctrine.owner missing after ALTER")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write. Default is dry-run.")
    args = parser.parse_args()
    return 0 if add_owner(apply=args.apply) else 1


if __name__ == "__main__":
    sys.exit(main())

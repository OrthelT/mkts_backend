"""A doctrine's owner is a record on ``fittings_doctrine.owner``.

Owners come from ``[doctrines] owners`` in settings.toml. No market database
stores the owner and no report reads it.
"""
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import text

from mkts_backend.cli_tools import fit_update, market_args
from mkts_backend.config.market_context import MarketContext
from mkts_backend.config.settings_service import SettingsService
from mkts_backend.utils.parse_fits import create_doctrine, resolve_doctrine_owner

OWNERS = SettingsService().doctrine_owners
DEFAULT_OWNER = OWNERS[0]
OTHER_OWNER = OWNERS[-1]

FITTINGS_DOCTRINE_SQL = (
    "CREATE TABLE fittings_doctrine (id INTEGER PRIMARY KEY, name TEXT, icon_url TEXT, "
    "description TEXT, created TEXT, last_updated TEXT)"
)
OWNER_COLUMN_SQL = (
    f"ALTER TABLE fittings_doctrine ADD COLUMN owner TEXT NOT NULL DEFAULT '{DEFAULT_OWNER}'"
)


@pytest.fixture
def fittings(tmp_path, monkeypatch, fake_db_factory):
    """A fittings database with one doctrine, and no market database at all."""
    db = fake_db_factory(tmp_path / "fittings.db", alias="fittings")
    with db.engine.begin() as conn:
        conn.execute(text(FITTINGS_DOCTRINE_SQL))
        conn.execute(text(OWNER_COLUMN_SQL))
        conn.execute(text("INSERT INTO fittings_doctrine (id, name) VALUES (1, 'Alpha')"))

    def factory(alias=None, market_context=None):
        assert alias == "fittings", f"owner commands must not open {alias}"
        return db

    monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
    return db


def _owner(db, doctrine_id):
    with db.engine.connect() as conn:
        return conn.execute(
            text("SELECT owner FROM fittings_doctrine WHERE id = :id"), {"id": doctrine_id}
        ).scalar()


def test_settings_list_at_least_two_owners():
    assert len(set(OWNERS)) == len(OWNERS) >= 2


class TestResolveDoctrineOwner:
    def test_none_is_the_default_owner(self):
        assert resolve_doctrine_owner(None) == DEFAULT_OWNER

    def test_returns_the_configured_spelling(self):
        assert resolve_doctrine_owner(f" {OTHER_OWNER.lower()} ") == OTHER_OWNER

    def test_owner_not_in_settings_is_rejected(self):
        with pytest.raises(ValueError, match="NOBODY"):
            resolve_doctrine_owner("NOBODY")


class TestCreateDoctrine:
    def test_owner_is_stored(self, fittings):
        with fittings.engine.begin() as conn:
            create_doctrine(2, "Beta", conn=conn)
            create_doctrine(3, "Gamma", owner=OTHER_OWNER.lower(), conn=conn)

        assert _owner(fittings, 2) == DEFAULT_OWNER
        assert _owner(fittings, 3) == OTHER_OWNER

    def test_owner_not_in_settings_creates_nothing(self, fittings):
        with fittings.engine.begin() as conn, pytest.raises(ValueError):
            create_doctrine(4, "Delta", owner="NOBODY", conn=conn)

        assert _owner(fittings, 4) is None


class TestSetDoctrineOwner:
    def test_writes_fittings_only_and_pushes_it_once(self, fittings):
        assert fit_update.set_doctrine_owner_command(1, OTHER_OWNER.lower()) is True

        assert _owner(fittings, 1) == OTHER_OWNER
        assert fittings.pushes == 1

    def test_unchanged_owner_pushes_nothing(self, fittings):
        assert fit_update.set_doctrine_owner_command(1, DEFAULT_OWNER) is True

        assert fittings.pushes == 0

    def test_owner_not_in_settings_writes_and_pushes_nothing(self, fittings):
        assert fit_update.set_doctrine_owner_command(1, "NOBODY") is False

        assert _owner(fittings, 1) == DEFAULT_OWNER
        assert fittings.pushes == 0

    def test_unknown_doctrine_fails(self, fittings):
        assert fit_update.set_doctrine_owner_command(99, OTHER_OWNER) is False

        assert fittings.pushes == 0


class TestEveryMarketIsItsOwnSet:
    """No market stands in for another: a market selects its own database only."""

    def test_a_market_selects_only_its_own_database(self):
        for market in MarketContext.list_available():
            assert fit_update._configured_market_db_aliases(market) == [
                MarketContext.from_settings(market).database_alias
            ]

    def test_the_market_prompt_offers_every_configured_market_and_all(self, monkeypatch, capsys):
        from rich.prompt import Prompt

        markets = MarketContext.list_available()
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr(Prompt, "ask", lambda *a, **k: k["choices"][-2])

        assert market_args.resolve_market_alias_interactive() == markets[-1]

        out = capsys.readouterr().out
        assert all(f") {market}" in out for market in [*markets, "all"])


class TestAddDoctrineOwnerScript:
    """``scripts/add_doctrine_owner.py`` adds the column and pushes; a dry run writes nothing."""

    @pytest.fixture
    def script(self, tmp_path, monkeypatch, fake_db_factory):
        src = Path(__file__).resolve().parent.parent / "scripts" / "add_doctrine_owner.py"
        spec = importlib.util.spec_from_file_location("add_doctrine_owner", src)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        db = fake_db_factory(tmp_path / "fittings.db", alias="fittings")
        with db.engine.begin() as conn:
            conn.execute(text(FITTINGS_DOCTRINE_SQL))
            conn.execute(text("INSERT INTO fittings_doctrine (id, name) VALUES (1, 'Alpha')"))
        monkeypatch.setattr(module, "DatabaseConfig", lambda alias: db)
        return module, db

    def test_dry_run_writes_nothing(self, script):
        module, db = script

        assert module.add_owner(apply=False) is True

        assert module.has_owner(db) is False
        assert db.pushes == 0

    def test_apply_pulls_adds_the_column_and_pushes_once(self, script):
        module, db = script

        assert module.add_owner(apply=True) is True
        assert module.add_owner(apply=True) is True

        assert _owner(db, 1) == DEFAULT_OWNER
        assert db.pulls == 2
        assert db.pushes == 1

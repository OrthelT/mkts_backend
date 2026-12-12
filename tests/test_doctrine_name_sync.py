"""``fittings_doctrine.name`` is the one doctrine name; market tables hold copies.

``doctrine_fits`` and ``lead_ships`` store the name on every row. A copy is
written with its row and goes stale when the doctrine is renamed in fittings.
``sync_doctrine_names`` refreshes the copies, and the market pipeline calls it
on every run.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text

from mkts_backend.utils.doctrine_update import sync_doctrine_names


@pytest.fixture
def fittings(tmp_path, fake_db_factory):
    db = fake_db_factory(tmp_path / "fittings.db", alias="fittings")
    with db.engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE fittings_doctrine (id INTEGER PRIMARY KEY, name TEXT, last_updated TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO fittings_doctrine (id, name) VALUES (10, 'Alpha'), (20, ' Beta ')"
        ))
    return db


@pytest.fixture
def market(tmp_path, fake_db_factory):
    db = fake_db_factory(tmp_path / "market.db", alias="market")
    with db.engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE doctrine_fits (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "doctrine_name TEXT, doctrine_id INTEGER, fit_id INTEGER)"
        ))
        conn.execute(text(
            "CREATE TABLE lead_ships (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "doctrine_name TEXT, doctrine_id INTEGER, lead_ship INTEGER, fit_id INTEGER)"
        ))
    return db


def _insert(db, table: str, rows: list[tuple[int, str]]) -> None:
    with db.engine.begin() as conn:
        for doctrine_id, name in rows:
            conn.execute(
                text(f"INSERT INTO {table} (doctrine_id, doctrine_name) VALUES (:id, :name)"),
                {"id": doctrine_id, "name": name},
            )


def _names(db, table: str) -> list[tuple[int, str]]:
    with db.engine.connect() as conn:
        return [
            tuple(row)
            for row in conn.execute(
                text(f"SELECT doctrine_id, doctrine_name FROM {table} ORDER BY id")
            )
        ]


def _sync(market_db, fittings_db) -> int:
    with fittings_db.engine.connect() as fconn, market_db.engine.begin() as conn:
        return sync_doctrine_names(conn, fconn)


def test_rows_of_one_doctrine_with_different_names_all_get_the_fittings_name(market, fittings):
    _insert(market, "doctrine_fits", [(10, "Old Alpha"), (10, "alpha"), (10, "Alpha")])
    _insert(market, "lead_ships", [(10, "Older Alpha")])

    changed = _sync(market, fittings)

    assert _names(market, "doctrine_fits") == [(10, "Alpha")] * 3
    assert _names(market, "lead_ships") == [(10, "Alpha")]
    assert changed == 3


def test_fittings_name_is_trimmed(market, fittings):
    _insert(market, "doctrine_fits", [(20, " Beta ")])

    _sync(market, fittings)

    assert _names(market, "doctrine_fits") == [(20, "Beta")]


def test_doctrine_missing_from_fittings_keeps_its_stored_name(market, fittings):
    _insert(market, "doctrine_fits", [(99, "Market Only")])
    _insert(market, "lead_ships", [(99, "Market Only")])

    changed = _sync(market, fittings)

    assert _names(market, "doctrine_fits") == [(99, "Market Only")]
    assert _names(market, "lead_ships") == [(99, "Market Only")]
    assert changed == 0


def test_matching_names_change_no_rows(market, fittings):
    _insert(market, "doctrine_fits", [(10, "Alpha"), (20, "Beta")])
    _insert(market, "lead_ships", [(10, "Alpha")])

    assert _sync(market, fittings) == 0


class TestMarketPipeline:
    """The scheduled market run refreshes the names, so a rename needs no manual step."""

    def _patch_dbs(self, market, fittings):
        def factory(alias=None, market_context=None):
            return market if market_context is not None else {"fittings": fittings}[alias]

        return patch("mkts_backend.cli.DatabaseConfig", side_effect=factory)

    def test_rename_in_fittings_reaches_the_market_rows(self, market, fittings):
        from mkts_backend import cli

        _insert(market, "doctrine_fits", [(10, "Old Alpha")])
        _insert(market, "lead_ships", [(10, "Old Alpha")])

        with self._patch_dbs(market, fittings):
            assert cli.process_doctrine_names(MagicMock()) is True

        assert _names(market, "doctrine_fits") == [(10, "Alpha")]
        assert _names(market, "lead_ships") == [(10, "Alpha")]

    def test_unreadable_fittings_fails_the_step_without_stopping_the_run(self, market, fittings):
        from mkts_backend import cli

        _insert(market, "doctrine_fits", [(10, "Old Alpha")])
        with fittings.engine.begin() as conn:
            conn.execute(text("DROP TABLE fittings_doctrine"))

        with self._patch_dbs(market, fittings):
            assert cli.process_doctrine_names(MagicMock()) is False

        assert _names(market, "doctrine_fits") == [(10, "Old Alpha")]

    def test_pipeline_syncs_names_before_it_pushes(self):
        from mkts_backend import cli

        calls = []
        db = MagicMock()
        db.get_watchlist.return_value = [1]
        db.push.side_effect = lambda: calls.append("push")

        with (
            patch.object(cli, "ESIConfig"),
            patch.object(cli, "DatabaseConfig", return_value=db),
            patch.object(cli, "process_market_orders", return_value=True),
            patch.object(cli, "process_market_stats", return_value=True),
            patch.object(cli, "process_doctrine_stats", return_value=True),
            patch.object(cli, "update_google_sheets"),
            patch.object(
                cli,
                "process_doctrine_names",
                side_effect=lambda market_ctx: calls.append("names"),
            ),
        ):
            cli._run_market_pipeline(MagicMock())

        assert calls == ["names", "push"]


class TestRenameDoctrine:
    """``fit-manager rename-doctrine`` changes the fittings name and its market copies."""

    @pytest.fixture
    def dbs(self, market, fittings, monkeypatch):
        from mkts_backend.cli_tools import fit_update

        by_alias = {"fittings": fittings, "market": market}
        monkeypatch.setattr(
            fit_update, "DatabaseConfig", lambda alias=None, market_context=None: by_alias[alias]
        )
        monkeypatch.setattr(
            fit_update, "_configured_market_db_aliases", lambda market_flag=None: ["market"]
        )
        _insert(market, "doctrine_fits", [(10, "Alpha"), (10, "Alpha")])
        _insert(market, "lead_ships", [(10, "Alpha")])
        return by_alias

    def _fittings_name(self, fittings, doctrine_id: int) -> str:
        with fittings.engine.connect() as conn:
            return conn.execute(
                text("SELECT name FROM fittings_doctrine WHERE id = :id"), {"id": doctrine_id}
            ).scalar()

    def test_rename_changes_fittings_and_every_market_copy(self, dbs):
        from mkts_backend.cli_tools import fit_update

        assert fit_update.rename_doctrine_command(10, "  Alpha Fleet ") is True

        assert self._fittings_name(dbs["fittings"], 10) == "Alpha Fleet"
        with dbs["fittings"].engine.connect() as conn:
            assert conn.execute(
                text("SELECT last_updated FROM fittings_doctrine WHERE id = 10")
            ).scalar()
        assert _names(dbs["market"], "doctrine_fits") == [(10, "Alpha Fleet")] * 2
        assert _names(dbs["market"], "lead_ships") == [(10, "Alpha Fleet")]
        assert dbs["fittings"].pushes == 1
        assert dbs["market"].pushes == 1

    def test_unknown_doctrine_writes_and_pushes_nothing(self, dbs):
        from mkts_backend.cli_tools import fit_update

        assert fit_update.rename_doctrine_command(77, "Ghost") is False

        assert self._fittings_name(dbs["fittings"], 77) is None
        assert dbs["fittings"].pushes == 0
        assert dbs["market"].pushes == 0

    def test_blank_name_is_rejected(self, dbs):
        from mkts_backend.cli_tools import fit_update

        assert fit_update.rename_doctrine_command(10, "   ") is False

        assert self._fittings_name(dbs["fittings"], 10) == "Alpha"
        assert dbs["fittings"].pushes == 0

    def test_failed_market_fails_the_command_but_fittings_is_still_pushed(self, dbs):
        from mkts_backend.cli_tools import fit_update

        with dbs["market"].engine.begin() as conn:
            conn.execute(text("DROP TABLE lead_ships"))

        assert fit_update.rename_doctrine_command(10, "Alpha Fleet") is False

        assert self._fittings_name(dbs["fittings"], 10) == "Alpha Fleet"
        assert dbs["fittings"].pushes == 1
        assert _names(dbs["market"], "doctrine_fits") == [(10, "Alpha")] * 2
        assert dbs["market"].pushes == 0

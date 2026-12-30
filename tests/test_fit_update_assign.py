"""Market assignment: each market holds its own set of doctrine fits.

A fit is in a market for a doctrine exactly when that market's database holds
the ``doctrine_fits`` row. ``assign-market`` adds the row to the selected
market and ``unassign-market`` removes it; neither changes another market.
"""
from unittest.mock import patch

import pytest
from sqlalchemy import text

from mkts_backend.cli_tools import fit_update
from mkts_backend.cli_tools.fit_manager import handle_fit_manager

MARKETS = ["aliasA", "aliasB", "aliasC"]


class TestConfiguredMarketDbAliases:
    def test_dedupes_shared_database_alias(self):
        """If two markets resolve to the same DB alias, return one entry."""
        class FakeCtx:
            def __init__(self, alias): self.database_alias = alias
        with patch.object(fit_update.MarketContext, "list_available",
                          return_value=["primary", "deployment"]):
            with patch.object(fit_update.MarketContext, "from_settings",
                              side_effect=lambda m: FakeCtx("wcmktprod")):
                assert fit_update._configured_market_db_aliases() == ["wcmktprod"]

    def test_empty_list_available(self):
        """No markets configured -> empty alias list, no exception."""
        with patch.object(fit_update.MarketContext, "list_available", return_value=[]):
            assert fit_update._configured_market_db_aliases() == []

    def test_wraps_resolution_failure_with_context(self):
        """MarketContext errors get wrapped so the user sees which market broke."""
        with patch.object(fit_update.MarketContext, "list_available",
                          return_value=["broken"]):
            with patch.object(fit_update.MarketContext, "from_settings",
                              side_effect=KeyError("missing")):
                with pytest.raises(RuntimeError, match="broken"):
                    fit_update._configured_market_db_aliases()


def _row(doctrine_id: int = 20, fit_id: int = 500) -> dict:
    return {
        "doctrine_id": doctrine_id, "fit_id": fit_id, "doctrine_name": f"D{doctrine_id}",
        "fit_name": f"F{fit_id}", "ship_name": "Rifter", "ship_type_id": 587,
        "target": 10,
    }


class TestPlanMarketChanges:
    def _plan(self, rows_by_alias, targets, mode):
        (plan,) = fit_update._plan_market_changes(rows_by_alias, targets, mode)
        return plan

    def test_assign_adds_only_the_target_market_that_lacks_the_row(self):
        rows = {"aliasA": [_row()], "aliasB": [], "aliasC": [_row()]}

        plan = self._plan(rows, ["aliasB", "aliasC"], "assign")

        assert plan["present"] == {"aliasA", "aliasC"}
        assert plan["change"] == {"aliasB"}
        assert plan["heal"] == {"aliasC"}

    def test_unassign_removes_only_the_target_market_that_has_the_row(self):
        rows = {"aliasA": [_row()], "aliasB": [], "aliasC": [_row()]}

        plan = self._plan(rows, ["aliasA", "aliasB"], "unassign")

        assert plan["change"] == {"aliasA"}
        assert plan["heal"] == set()

    def test_one_plan_per_doctrine_fit_pair_across_markets(self):
        rows = {
            "aliasA": [_row(20, 500), _row(20, 500), _row(21, 500)],
            "aliasB": [_row(20, 501)],
            "aliasC": [],
        }

        plans = fit_update._plan_market_changes(rows, ["aliasC"], "assign")

        assert sorted((p["doctrine_id"], p["fit_id"]) for p in plans) == [
            (20, 500), (20, 501), (21, 500),
        ]
        assert all(p["change"] == {"aliasC"} for p in plans)


@pytest.fixture
def markets(tmp_path, monkeypatch, fake_db_factory):
    """Three market databases. Provisioning runs for real except the two
    steps that need the SDE (``doctrines`` rows and the watchlist)."""
    dbs = {}
    for alias in [*MARKETS, "fittings"]:
        db = fake_db_factory(tmp_path / f"{alias}.db", alias=alias)
        if alias != "fittings":
            with db.engine.begin() as conn:
                conn.execute(text(
                    "CREATE TABLE doctrine_fits (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "doctrine_name TEXT, fit_name TEXT, ship_type_id INTEGER, "
                    "doctrine_id INTEGER, fit_id INTEGER, ship_name TEXT, target INTEGER, "
                    "friendly_name TEXT)"
                ))
                conn.execute(text(
                    "CREATE TABLE doctrine_map (id INTEGER PRIMARY KEY, doctrine_id INTEGER, "
                    "fitting_id INTEGER)"
                ))
                conn.execute(text(
                    "CREATE TABLE ship_targets (fit_id INTEGER PRIMARY KEY, fit_name TEXT, "
                    "ship_id INTEGER, ship_name TEXT, ship_target INTEGER, created_at TEXT)"
                ))
                conn.execute(text("CREATE TABLE doctrines (fit_id INTEGER, type_id INTEGER)"))
                conn.execute(text(
                    "CREATE TABLE lead_ships (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "doctrine_name TEXT, doctrine_id INTEGER, lead_ship INTEGER, fit_id INTEGER)"
                ))
        dbs[alias] = db

    monkeypatch.setattr(
        fit_update, "DatabaseConfig", lambda alias=None, market_context=None: dbs[alias]
    )
    monkeypatch.setattr(
        fit_update, "_configured_market_db_aliases",
        lambda market=None: list(MARKETS) if market in (None, "all") else [market],
    )
    monkeypatch.setattr(fit_update, "_market_name_for_db_alias", lambda alias: alias)
    monkeypatch.setattr(fit_update, "_prepare_watchlist_for_fit", lambda *a, **k: None)
    monkeypatch.setattr(
        fit_update, "refresh_doctrines_for_fit",
        lambda conn, fit_id, *a, **k: conn.execute(
            text("INSERT INTO doctrines (fit_id, type_id) VALUES (:fit_id, 587)"),
            {"fit_id": fit_id},
        ),
    )
    monkeypatch.setattr(fit_update.Confirm, "ask", lambda *a, **k: True)
    return dbs


def _seed(db, doctrine_id: int = 20, fit_id: int = 500) -> None:
    """Put a fit in a market the way provisioning leaves it."""
    with db.engine.begin() as conn:
        fit_update._provision_fit_in_market(conn, _row(doctrine_id, fit_id), fittings_conn=None)


def _pairs(db) -> list[tuple[int, int]]:
    with db.engine.connect() as conn:
        return [
            tuple(row) for row in conn.execute(
                text("SELECT doctrine_id, fit_id FROM doctrine_fits ORDER BY doctrine_id, fit_id")
            )
        ]


def _count(db, table: str, fit_id: int = 500) -> int:
    with db.engine.connect() as conn:
        return conn.execute(
            text(f"SELECT COUNT(*) FROM {table} WHERE fit_id = :fit_id"), {"fit_id": fit_id}
        ).scalar()


class TestChangeMarketAssignment:
    def test_assign_adds_the_fit_to_the_target_market_and_changes_no_other(self, markets):
        _seed(markets["aliasA"])
        _seed(markets["aliasC"])

        assert fit_update.change_market_assignment("assign", "aliasB", fit_id=500) is True

        assert _pairs(markets["aliasB"]) == [(20, 500)]
        assert _count(markets["aliasB"], "ship_targets") == 1
        assert _count(markets["aliasB"], "doctrines") == 1
        assert markets["aliasB"].pushes == 1
        assert markets["aliasA"].pushes == 0
        assert markets["aliasC"].pushes == 0

    def test_assign_doctrine_adds_every_fit_any_market_has_in_it(self, markets):
        _seed(markets["aliasA"], fit_id=500)
        _seed(markets["aliasC"], fit_id=501)
        _seed(markets["aliasA"], doctrine_id=21, fit_id=502)

        assert fit_update.change_market_assignment("assign", "aliasB", doctrine_id=20) is True

        assert _pairs(markets["aliasB"]) == [(20, 500), (20, 501)]
        assert _pairs(markets["aliasA"]) == [(20, 500), (21, 502)]

    def test_assign_to_a_market_that_already_has_the_fit_changes_nothing(self, markets):
        _seed(markets["aliasA"])

        assert fit_update.change_market_assignment("assign", "aliasA", fit_id=500) is False

        assert _pairs(markets["aliasA"]) == [(20, 500)]

    def test_assign_fit_that_no_market_has_fails(self, markets):
        assert fit_update.change_market_assignment("assign", "aliasB", fit_id=500) is False

        assert all(markets[alias].pushes == 0 for alias in MARKETS)

    def test_unassign_removes_the_fit_from_the_target_market_only(self, markets):
        for alias in MARKETS:
            _seed(markets[alias])

        assert fit_update.change_market_assignment("unassign", "aliasC", fit_id=500) is True

        assert _pairs(markets["aliasC"]) == []
        assert _count(markets["aliasC"], "ship_targets") == 0
        assert _count(markets["aliasC"], "doctrines") == 0
        assert _pairs(markets["aliasA"]) == _pairs(markets["aliasB"]) == [(20, 500)]
        assert markets["aliasC"].pushes == 1
        assert markets["aliasA"].pushes == markets["aliasB"].pushes == 0

    def test_unassign_all_removes_the_fit_from_every_market_that_has_it(self, markets):
        _seed(markets["aliasA"])
        _seed(markets["aliasC"])

        assert fit_update.change_market_assignment("unassign", "all", fit_id=500) is True

        assert [_pairs(markets[alias]) for alias in MARKETS] == [[], [], []]
        assert markets["aliasB"].pushes == 0

    def test_unassign_doctrine_keeps_fit_data_while_another_doctrine_uses_the_fit(self, markets):
        _seed(markets["aliasA"], doctrine_id=20)
        _seed(markets["aliasA"], doctrine_id=21)

        assert fit_update.change_market_assignment("unassign", "aliasA", doctrine_id=20) is True

        assert _pairs(markets["aliasA"]) == [(21, 500)]
        assert _count(markets["aliasA"], "ship_targets") == 1
        assert _count(markets["aliasA"], "doctrines") == 2

    def test_unassign_from_a_market_without_the_fit_writes_nothing(self, markets):
        _seed(markets["aliasA"])

        assert fit_update.change_market_assignment("unassign", "aliasB", fit_id=500) is False

        assert _pairs(markets["aliasA"]) == [(20, 500)]
        assert all(markets[alias].pushes == 0 for alias in MARKETS)

    def test_unreadable_market_stops_the_command_before_any_write(self, markets):
        """An unreadable market must not look like a market the fit is absent from."""
        _seed(markets["aliasA"])
        with markets["aliasC"].engine.begin() as conn:
            conn.execute(text("DROP TABLE doctrine_fits"))

        assert fit_update.change_market_assignment("assign", "aliasB", fit_id=500) is False

        assert _pairs(markets["aliasB"]) == []
        assert all(markets[alias].pushes == 0 for alias in MARKETS)

    @pytest.mark.parametrize("market", ["all", "aliasA"])
    def test_confirm_prompt_is_valid_markup(self, markets, market):
        """Square brackets in a doctrine name must not break the Rich prompt."""
        from rich.text import Text

        with markets["aliasA"].engine.begin() as conn:
            fit_update._provision_fit_in_market(
                conn, {**_row(), "doctrine_name": "WC [shield] Fleet"}, fittings_conn=None
            )

        with patch.object(fit_update.Confirm, "ask", return_value=False) as ask:
            assert fit_update.change_market_assignment("unassign", market, doctrine_id=20) is False

        Text.from_markup(ask.call_args.args[0])
        assert _pairs(markets["aliasA"]) == [(20, 500)]


class TestListDoctrinesUsesMarketDb:
    """list-doctrines reads the market's doctrine_fits, not the fittings DB.

    unassign-market removes doctrine_fits rows but keeps fittings_doctrine,
    so only doctrine_fits reflects current market membership.
    """

    def _fake_db(self, tmp_path):
        from sqlalchemy import create_engine

        engine = create_engine(f"sqlite:///{tmp_path / 'market.db'}")
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE doctrine_fits (id INTEGER PRIMARY KEY, doctrine_name TEXT, "
                "fit_name TEXT, ship_type_id INTEGER, doctrine_id INTEGER, fit_id INTEGER, "
                "ship_name TEXT, target INTEGER, friendly_name TEXT)"
            ))
            conn.execute(text(
                "INSERT INTO doctrine_fits (doctrine_name, doctrine_id, fit_id) VALUES "
                "('Hurricanes ', 7, 101), ('Hurricanes', 7, 102), ('Ferox', 3, 201)"
            ))

        class FakeDb:
            def __init__(self, alias):
                self.alias = alias
                self.engine = engine

        return FakeDb

    def test_get_market_doctrines_groups_by_doctrine(self, tmp_path):
        with patch.object(fit_update, "DatabaseConfig", self._fake_db(tmp_path)):
            doctrines = fit_update.get_market_doctrines("wcmktprod")
        assert doctrines == [
            {"id": 3, "name": "Ferox", "fit_count": 1},
            {"id": 7, "name": "Hurricanes", "fit_count": 2},
        ]

    def test_subcommand_queries_target_market(self):
        with patch.object(fit_update, "get_market_doctrines", return_value=[]) as market, \
             patch.object(fit_update, "get_available_doctrines") as fittings:
            handle_fit_manager(
                ["list-doctrines", "--db-alias=wcmktnorth"], "primary",
            )
        market.assert_called_once_with(db_alias="wcmktnorth")
        fittings.assert_not_called()

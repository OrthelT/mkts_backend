"""Every management command must push its writes to Turso.

Under pyturso, DatabaseConfig.engine and DatabaseConfig.remote_engine are the
same local engine: a commit through either leaves the write in the local CDC
queue. Only push() sends it. These tests assert the local row AND the push,
because a test that checks only the row passes on a command whose writes never
leave the machine.

Audit mapping table (Phase 4 — "one push() per logical write transaction")
============================================================================
Built from
`rg -n "commit\\(|\\.begin\\(|\\.push\\(|push_or_log|remote_engine" src/mkts_backend`
on 2026-08-26 (final-migration worktree), re-run on 2026-09-02 after the CLI
push blocks collapsed onto ``cli_tools/push.py``'s ``push_or_log(alias)`` —
a writer with neither a ``push_or_log`` call nor a direct ``.push()`` is still
a finding. Line numbers drift; re-run the audit rather than trusting them.

| Public CLI (registry name)      | Final write location(s)                          | Touched aliases                     | Existing internal push()?              | Intended push boundary / status                  |
|----------------------------------|---------------------------------------------------|--------------------------------------|------------------------------------------|----------------------------------------------------|
| `add_watchlist`                  | `db_utils.add_missing_items_to_watchlist` (via `db.engine`, conn.commit()) | one market alias per invocation, e.g. `wcmktnewkeeptest` | none | **Task 7 (this task)**: push once per touched alias in `add_watchlist.py`'s market loop, after `process_add_watchlist()` succeeds |
| `equiv add` / `equiv remove`     | `equiv_handlers.py` (`db.engine.begin()`), then `sync_equiv_to_remote()` deletes+reinserts via `remote_engine` (no push) | every configured market (`_equiv_add_all` / `_equiv_remove_all`) | none (fake local-only "sync") | **Task 8 (this task)**: deleted `sync_equiv_to_remote` and its 3 call sites (`add_equiv_group` x2, `remove_equiv_group` x1); added a push after each market's write (`push_or_log(alias)` since Task 24) in all three loops that call `add_equiv_group`/`remove_equiv_group` — `_equiv_add_all` (`--all`/default), `_equiv_remove_all` (`--all`/default), and `_equiv_find`'s `--add` branch (single-market via `--market=` or default-all) — the third loop was not named in the brief but writes through the same handlers and was found by the `rg` audit below |
| `equiv find <id> --add`          | `equiv_handlers.py add_equiv_group` via `equiv_manager._equiv_find`'s `do_add` branch (`equiv_manager.py:270-280`) | target markets from `--market=` or all (same `_get_target_markets` default as add/remove) | none (same fake sync as above, now deleted) | **Task 8 (this task)**: single-market/all-market audit finding — pushes now added at this loop too |
| `fit-manager add` / `fit-manager update` (shared `fittings` writes via `update_fit_workflow`) | `parse_fits.py`'s `update_fit_workflow` (writes `fittings` + one market replica per call); also calls `add_missing_items_to_watchlist` | shared `fittings` + the resolved target market alias, once per CLI invocation | none | **Task 9 (this task)**: `update_fit_workflow` never pushes itself — it takes an optional `touched_aliases: set` accumulator and adds `"fittings"` and its resolved `target_alias` on success (never on a dry run). Every outer caller (`interactive_add_fit` in `fit_update.py` and `_write_fit` in `fit_manager.py`, which serves `add` and `update`) owns one set for its whole invocation, threads it through every workflow call, and pushes each distinct alias once at the end (skipped entirely on `--dry-run`; a push failure fails the command). Standalone `create_doctrine_command` pushes `"fittings"` once after `create_doctrine()` succeeds. A source-scan test (`TestUpdateFitWorkflowCallSiteCoverage`) asserts every `update_fit_workflow(` call site passes `touched_aliases=`. Two dead unreachable wrappers, `update_existing_fit`/`update_fit` in `parse_fits.py` (no callers anywhere in `src`/`tests`), were deleted rather than plumbed, per the "minimize codebase size" standing preference. |
| `fit-manager update-target` / `update-friendly-name` / `populate-friendly-names` / `remove` / `doctrine-remove-fit` | `fit_update.py` (many `engine.begin()` / session.commit() sites); also calls `add_missing_items_to_watchlist` at `fit_update.py:1086` (`_prepare_watchlist_for_fit`) | target market alias (`--market`/`--db-alias`) | none | Task 10 — not implemented here; `add_missing_items_to_watchlist`'s push stays at the *command* boundary, not inside the writer, so fit-update's own push (when added) must not double-push |
| `add_structure`                  | `build_cost_utils.upsert_structures(local_db.engine, ...)` | `buildcost` | **yes** — **Task 12 (this task)**: deleted the duplicate `remote_engine` call and the now-dead `--local`/`--remote-only` flags/branching; writes once via `local_db.engine`, then `local_db.push()` | Already compliant as of Task 12 |
| `build-watchlist add/remove/mirror` | `build_watchlist_cli.py` → `builder_costs/repository.py` (`upsert_build_watchlist`, `upsert_builder_costs`, ...) | `buildcost` | **yes** — `repository.py` calls `db.push()` at the end of every writer (`:125`, `:161`, `:193`, `:226`, `:252`); `build_watchlist_cli.py:121` also pushes directly | Already compliant — no action needed |
| `update-markets` (main pipeline) | `cli.py` (`db.push()` at `:379`, end of run) | all configured markets processed in the run | **yes** | Already compliant (earlier phase) |
| `scripts/seed_new_market.py --apply` | `seed_table()` (`dest.remote_engine.begin()`, once per reference table) | one destination market alias per invocation (`--dest`) | none | **Task 12b (this task)**: outside every Phase-4 task's file list; `main()` now calls `dest.push()` once after the seeding loop, gated on `--apply` and at least one table having actually written, not once per table; a push failure is reported and added to `failed` so the exit code stays non-zero even though the local writes already committed |

This table covers the writers visible in the Task 7 audit; Tasks 8-12b extend
this file and should re-audit before assuming a row above is still accurate.
"""
import importlib
import importlib.util
import json
import sys
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import text

from mkts_backend.cli_tools.fit_manager import handle_fit_manager


def _fake_type_info(type_id: int = 34, type_name: str = "Tritanium") -> pd.DataFrame:
    """Stand-in for db_utils.get_type_info's SDE lookup.

    ``get_type_info`` reads through the module-level ``sde_db = DatabaseConfig("sde")``
    bound at db_utils import time — a monkeypatch of the ``DatabaseConfig`` *class*
    inside db_utils does not affect that already-constructed instance, so without
    this patch these tests transitively hit the real local sdelitetest.db (present
    in this worktree but absent on a clean checkout/CI runner). Pattern matches
    tests/test_schema_integrity.py's ``test_add_missing_items_to_watchlist_skips_existing_type_id``.
    """
    return pd.DataFrame([{
        "type_id": type_id, "type_name": type_name, "group_id": 18,
        "group_name": "Mineral", "category_id": 4, "category_name": "Material",
    }])


def _import_add_watchlist_module():
    """Import the add_watchlist submodule itself, not the re-exported function.

    ``mkts_backend.cli_tools.__init__`` does
    ``from mkts_backend.cli_tools.add_watchlist import add_watchlist``, which
    clobbers the ``cli_tools.add_watchlist`` attribute with the function of
    the same name. Both ``from mkts_backend.cli_tools import add_watchlist``
    and ``import mkts_backend.cli_tools.add_watchlist as add_watchlist``
    resolve through that clobbered attribute and hand back the function, not
    the module — so ``monkeypatch.setattr(add_watchlist, "DatabaseConfig", ...)``
    fails with ``AttributeError: <function add_watchlist> has no attribute``.
    ``importlib.import_module`` reads straight from ``sys.modules`` and
    sidesteps the shadowing.
    """
    return importlib.import_module("mkts_backend.cli_tools.add_watchlist")


class TestWatchlistPush:
    def test_add_watchlist_pushes_after_insert(self, tmp_path, monkeypatch, fake_db_factory):
        add_watchlist = _import_add_watchlist_module()

        db = fake_db_factory(tmp_path / "market.db", alias="wcmktnewkeeptest")
        with db.engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE watchlist (type_id INTEGER PRIMARY KEY, "
                "type_name TEXT, group_id INTEGER, group_name TEXT, "
                "category_id INTEGER, category_name TEXT)"
            ))
        monkeypatch.setattr("mkts_backend.config.db_config.DatabaseConfig", lambda *a, **k: db)
        monkeypatch.setattr("mkts_backend.utils.db_utils.DatabaseConfig", lambda *a, **k: db)
        monkeypatch.setattr(
            "mkts_backend.utils.db_utils.get_type_info",
            lambda type_ids: _fake_type_info(),
        )
        mirror_calls: list[list[int]] = []
        monkeypatch.setattr(
            add_watchlist, "_mirror_to_build_watchlist",
            lambda type_ids: mirror_calls.append(type_ids),
        )

        assert add_watchlist.add_watchlist(["--type-id=34"], market_alias="primary")

        with db.engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM watchlist WHERE type_id = 34")
            ).scalar() == 1
        assert db.pushes == 1, "watchlist insert never reached Turso"
        assert mirror_calls == [[34]], (
            "build_watchlist mirror must run once every market write and push succeeded"
        )

    def test_push_failure_fails_the_command(self, tmp_path, monkeypatch, fake_db_factory, capsys):
        add_watchlist = _import_add_watchlist_module()

        db = fake_db_factory(tmp_path / "market.db", alias="wcmktnewkeeptest")
        with db.engine.begin() as conn:
            # Full column set so the insert genuinely succeeds inside
            # add_missing_items_to_watchlist and execution actually reaches
            # push() below — a one-column table makes the INSERT itself fail
            # first, leaving `db.push = boom` dead code.
            conn.execute(text(
                "CREATE TABLE watchlist (type_id INTEGER PRIMARY KEY, "
                "type_name TEXT, group_id INTEGER, group_name TEXT, "
                "category_id INTEGER, category_name TEXT)"
            ))

        def boom():
            raise RuntimeError("turso unreachable")

        db.push = boom
        monkeypatch.setattr("mkts_backend.config.db_config.DatabaseConfig", lambda *a, **k: db)
        monkeypatch.setattr("mkts_backend.utils.db_utils.DatabaseConfig", lambda *a, **k: db)
        monkeypatch.setattr(
            "mkts_backend.utils.db_utils.get_type_info",
            lambda type_ids: _fake_type_info(),
        )
        mirror_calls: list[list[int]] = []
        monkeypatch.setattr(
            add_watchlist, "_mirror_to_build_watchlist",
            lambda type_ids: mirror_calls.append(type_ids),
        )

        assert add_watchlist.add_watchlist(["--type-id=34"], market_alias="primary") is False

        # The row was written locally (the writer's job) before the push
        # that reports it failed.
        with db.engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM watchlist WHERE type_id = 34")
            ).scalar() == 1
        assert mirror_calls == [], (
            "mirror must not run when a market write's push failed"
        )
        captured = capsys.readouterr()
        assert "Push failed" in captured.out, (
            "push() must actually have been called and raised for this test to be meaningful"
        )


_EQUIV_TABLE_SQL = (
    "CREATE TABLE module_equivalents ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "equiv_group_id INTEGER, type_id INTEGER, type_name TEXT)"
)


def _equiv_dbs_factory(tmp_path, fake_db_factory, dbs):
    """Build a ``DatabaseConfig``-shaped factory keyed by database_alias.

    Both ``equiv_handlers._get_db`` (called with ``market_context=``) and
    ``push_or_log`` (called with the database alias) resolve to the SAME
    cached fake db per alias, so a write made through the handler and the
    push made through the command loop land on one in-memory sqlite file.
    """
    def factory(alias=None, market_context=None):
        key = alias or market_context.database_alias
        if key not in dbs:
            db = fake_db_factory(tmp_path / f"{key}.db", alias=key)
            with db.engine.begin() as conn:
                conn.execute(text(_EQUIV_TABLE_SQL))
            dbs[key] = db
        return dbs[key]
    return factory


class TestEquivPush:
    """``equiv add``/``equiv remove`` write module_equivalents through
    ``equiv_handlers`` and must push once per touched market from the
    command boundary in ``equiv_manager.py`` (Task 8).
    """

    def test_equiv_add_pushes_each_market(self, tmp_path, monkeypatch, fake_db_factory):
        from mkts_backend.cli_tools import equiv_manager
        from mkts_backend.db import equiv_handlers
        from mkts_backend.config.settings_service import get_all_market_contexts

        dbs = {}
        factory = _equiv_dbs_factory(tmp_path, fake_db_factory, dbs)

        monkeypatch.setattr("mkts_backend.config.db_config.DatabaseConfig", factory)
        monkeypatch.setattr(equiv_handlers, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr(equiv_handlers, "resolve_type_name", lambda tid: f"Module {tid}")
        monkeypatch.setattr(equiv_manager, "resolve_type_name", lambda tid: f"Module {tid}")

        assert equiv_manager.equiv_command(["add", "--type-ids=11269,11270"], "primary")

        expected = {c.database_alias for c in get_all_market_contexts().values()}
        assert set(dbs) == expected
        assert all(db.pushes == 1 for db in dbs.values()), {
            k: v.pushes for k, v in dbs.items()
        }

    def test_one_market_failure_does_not_abort_the_rest(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """equiv iterates every configured market; a single unreachable
        remote must not leave the others unwritten."""
        from mkts_backend.cli_tools import equiv_manager
        from mkts_backend.db import equiv_handlers
        from mkts_backend.config.market_context import MarketContext
        from mkts_backend.config.settings_service import get_all_market_contexts

        market_order = MarketContext.list_available()
        first_alias = MarketContext.from_settings(market_order[0]).database_alias

        dbs = {}
        factory = _equiv_dbs_factory(tmp_path, fake_db_factory, dbs)

        # Pre-seed the first market's db with a push that always raises,
        # before the command runs, so the loop hits it on its first market.
        broken = factory(market_context=MarketContext.from_settings(market_order[0]))

        def boom():
            raise RuntimeError("turso unreachable")
        broken.push = boom

        monkeypatch.setattr("mkts_backend.config.db_config.DatabaseConfig", factory)
        monkeypatch.setattr(equiv_handlers, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr(equiv_handlers, "resolve_type_name", lambda tid: f"Module {tid}")
        monkeypatch.setattr(equiv_manager, "resolve_type_name", lambda tid: f"Module {tid}")

        result = equiv_manager.equiv_command(["add", "--type-ids=11269,11270"], "primary")

        assert result is False
        expected = {c.database_alias for c in get_all_market_contexts().values()}
        assert set(dbs) == expected
        for alias, db in dbs.items():
            if alias == first_alias:
                assert db.pushes == 0, "the broken market's push raised; it must not be counted"
            else:
                assert db.pushes == 1, {k: v.pushes for k, v in dbs.items()}

    def test_equiv_find_add_pushes_the_single_target_market(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """``equiv find <id> --add --market=<alias>`` writes exactly one
        market and must push it too — the third call site found by the
        Task 8 audit (`equiv_manager.py`'s `_equiv_find` `do_add` branch).
        """
        from mkts_backend.cli_tools import equiv_manager
        from mkts_backend.db import equiv_handlers
        from mkts_backend.config.market_context import MarketContext

        primary_alias = MarketContext.from_settings("primary").database_alias

        dbs = {}
        factory = _equiv_dbs_factory(tmp_path, fake_db_factory, dbs)

        monkeypatch.setattr("mkts_backend.config.db_config.DatabaseConfig", factory)
        monkeypatch.setattr(equiv_handlers, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr(equiv_handlers, "resolve_type_name", lambda tid: f"Module {tid}")
        monkeypatch.setattr(equiv_manager, "resolve_type_name", lambda tid: f"Module {tid}")
        monkeypatch.setattr(
            equiv_manager, "find_equiv_by_attributes",
            lambda type_id: [
                {"typeID": type_id, "typeName": "Module A", "groupName": "g", "metaGroupName": "m"},
                {"typeID": type_id + 1, "typeName": "Module B", "groupName": "g", "metaGroupName": "m"},
            ],
        )

        assert equiv_manager.equiv_command(
            ["find", "11269", "--add", "--market=primary"], "primary"
        )

        assert set(dbs) == {primary_alias}
        assert dbs[primary_alias].pushes == 1

    def test_equiv_find_add_returns_false_when_push_fails(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """Mirrors ``TestWatchlistPush::test_push_failure_fails_the_command``:
        the Phase-4 rule is a push failure must fail the command, and
        ``equiv find --add`` is a write path like the other two loops."""
        from mkts_backend.cli_tools import equiv_manager
        from mkts_backend.db import equiv_handlers
        from mkts_backend.config.market_context import MarketContext

        primary_alias = MarketContext.from_settings("primary").database_alias

        dbs = {}
        factory = _equiv_dbs_factory(tmp_path, fake_db_factory, dbs)

        monkeypatch.setattr("mkts_backend.config.db_config.DatabaseConfig", factory)
        monkeypatch.setattr(equiv_handlers, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr(equiv_handlers, "resolve_type_name", lambda tid: f"Module {tid}")
        monkeypatch.setattr(equiv_manager, "resolve_type_name", lambda tid: f"Module {tid}")
        monkeypatch.setattr(
            equiv_manager, "find_equiv_by_attributes",
            lambda type_id: [
                {"typeID": type_id, "typeName": "Module A", "groupName": "g", "metaGroupName": "m"},
                {"typeID": type_id + 1, "typeName": "Module B", "groupName": "g", "metaGroupName": "m"},
            ],
        )

        # Pre-seed the db with a push that always raises.
        broken = factory(market_context=MarketContext.from_settings("primary"))

        def boom():
            raise RuntimeError("turso unreachable")
        broken.push = boom

        result = equiv_manager.equiv_command(
            ["find", "11269", "--add", "--market=primary"], "primary"
        )

        assert result is False
        assert set(dbs) == {primary_alias}

    def test_write_and_push_resolve_the_same_replica_in_development(self, monkeypatch):
        """equiv's write and its push must land on ONE file in every environment.

        The write goes through ``equiv_handlers._get_db(market_ctx)``; the push
        goes through ``push_or_log(ctx.database_alias)``. ``DatabaseConfig``'s
        alias branch redirects EVERY alias to ``[shared.testing]`` when
        ``environment == "development"``, while ``MarketContext.from_settings``
        redirects only the default market — so resolving the two through
        different constructors would make an ``equiv add/remove/find --add`` run
        in development write a market replica and push the testing one, with
        nothing reporting a failure.
        """
        from mkts_backend.config.db_config import DatabaseConfig
        from mkts_backend.config.market_context import MarketContext
        from mkts_backend.config.settings_service import SettingsService, clear_cache
        from mkts_backend.db import equiv_handlers

        default_market = SettingsService().default_market_alias
        non_default = [m for m in MarketContext.list_available() if m != default_market]
        assert non_default, "test requires a configured market other than the default"

        monkeypatch.setenv("MKTS_ENVIRONMENT", "development")
        clear_cache()  # env is read at load time; restored by _settings_cache_isolation

        for market in non_default:
            ctx = MarketContext.from_settings(market)
            write_db = equiv_handlers._get_db(ctx)
            push_db = DatabaseConfig(ctx.database_alias)  # what push_or_log builds
            assert write_db.path == push_db.path, (
                f"{market}: equiv writes {write_db.path} but pushes {push_db.path}"
            )


# ---------------------------------------------------------------------------
# TestFittingsPush (Task 9) — update_fit_workflow's touched_aliases design
# ---------------------------------------------------------------------------
#
# update_fit_workflow writes the shared `fittings` replica plus one market
# replica per call, and is called once per market by every outer command. It
# must NOT push itself (see module docstring's Task 9 row); instead it takes
# an optional `touched_aliases: set` accumulator and adds "fittings" and its
# resolved `target_alias` to it on success (never on a dry run). Every outer
# caller owns one accumulator for the whole CLI invocation and pushes each
# distinct alias once at the end.
#
# EFT text below is copied verbatim from
# tests/test_eft_parser.py::TestEFTParserString.test_parse_simple_fit (not
# importable as a fixture there — it's a local string inside that test
# method), per the brief's "use an existing EFT fixture" instruction.

_FITTINGS_EFT_TYPE_MAP = {
    "Hurricane Fleet Issue": 33157,
    "Damage Control II": 2048,
    "Gyrostabilizer II": 519,
    "Large Shield Extender II": 3841,
    "720mm Howitzer Artillery II": 2961,
    "Valkyrie II": 2446,
    "Nanite Repair Paste": 28668,
}

_FITTINGS_EFT_TEXT = """[Hurricane Fleet Issue, Test Fit]
Damage Control II
Gyrostabilizer II

Large Shield Extender II

720mm Howitzer Artillery II


Valkyrie II x5

Nanite Repair Paste x100
"""


def _create_fittings_schema(conn) -> None:
    conn.execute(text(
        "CREATE TABLE fittings_doctrine (id INTEGER PRIMARY KEY, name TEXT, "
        "icon_url TEXT, description TEXT, created TEXT, last_updated TEXT)"
    ))
    conn.execute(text(
        "CREATE TABLE watch_doctrines (id INTEGER PRIMARY KEY, name TEXT, "
        "icon_url TEXT, description TEXT, created TEXT, last_updated TEXT)"
    ))
    conn.execute(text(
        "CREATE TABLE fittings_fitting (id INTEGER PRIMARY KEY, description TEXT, "
        "name TEXT, ship_type_type_id INTEGER, ship_type_id INTEGER, "
        "created TEXT, last_updated TEXT)"
    ))
    conn.execute(text(
        "CREATE TABLE fittings_fittingitem (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "flag TEXT, quantity INTEGER, type_id INTEGER, fit_id INTEGER, type_fk_id INTEGER)"
    ))
    conn.execute(text(
        "CREATE TABLE fittings_doctrine_fittings (id INTEGER PRIMARY KEY, "
        "doctrine_id INTEGER, fitting_id INTEGER)"
    ))
    # The three parent tables ensure_fittings_types fills from the SDE before
    # any fit row is written. Start them empty: the workflow must populate them.
    conn.execute(text(
        "CREATE TABLE fittings_itemcategory (category_id INTEGER PRIMARY KEY, "
        "name TEXT NOT NULL, published INTEGER NOT NULL)"
    ))
    conn.execute(text(
        "CREATE TABLE fittings_itemgroup (group_id INTEGER PRIMARY KEY, "
        "name TEXT NOT NULL, published INTEGER NOT NULL, category_id INTEGER NOT NULL)"
    ))
    conn.execute(text(
        "CREATE TABLE fittings_type (type_name TEXT NOT NULL, type_id INTEGER PRIMARY KEY, "
        "published INTEGER NOT NULL, volume REAL, group_id INTEGER)"
    ))


def _create_fittings_market_schema(conn) -> None:
    conn.execute(text(
        "CREATE TABLE doctrine_fits (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "doctrine_name TEXT, fit_name TEXT, ship_type_id INTEGER, doctrine_id INTEGER, "
        "fit_id INTEGER, ship_name TEXT, target INTEGER, market_flag TEXT)"
    ))
    conn.execute(text(
        "CREATE TABLE doctrine_map (id INTEGER PRIMARY KEY, doctrine_id INTEGER, "
        "fitting_id INTEGER)"
    ))
    conn.execute(text(
        "CREATE TABLE ship_targets (fit_id INTEGER PRIMARY KEY, fit_name TEXT, "
        "ship_id INTEGER, ship_name TEXT, ship_target INTEGER, created_at TEXT)"
    ))
    conn.execute(text(
        "CREATE TABLE doctrines (id INTEGER PRIMARY KEY AUTOINCREMENT, fit_id INTEGER, "
        "ship_id INTEGER, ship_name TEXT, type_id INTEGER, type_name TEXT, "
        "fit_qty INTEGER, hulls INTEGER, fits_on_mkt REAL, total_stock INTEGER, "
        "price REAL, avg_vol REAL, days REAL, group_id INTEGER, group_name TEXT, "
        "category_id INTEGER, category_name TEXT, timestamp TEXT)"
    ))
    conn.execute(text(
        "CREATE TABLE marketstats (type_id INTEGER PRIMARY KEY, price REAL, "
        "avg_price REAL, avg_volume REAL, days_remaining REAL, total_volume_remain INTEGER)"
    ))
    conn.execute(text(
        "CREATE TABLE watchlist (type_id INTEGER PRIMARY KEY, type_name TEXT, "
        "group_id INTEGER, group_name TEXT, category_id INTEGER, category_name TEXT)"
    ))


def _create_fittings_sde_schema(conn) -> None:
    conn.execute(text(
        "CREATE TABLE sdetypes (typeID INTEGER PRIMARY KEY, typeName TEXT, "
        "groupID INTEGER, groupName TEXT, categoryID INTEGER, categoryName TEXT, "
        "volume REAL, metaGroupID INTEGER, metaGroupName TEXT, published INTEGER, "
        "repackagedVolume REAL)"
    ))
    for type_name, type_id in _FITTINGS_EFT_TYPE_MAP.items():
        conn.execute(
            text(
                "INSERT INTO sdetypes VALUES "
                "(:id, :name, 18, 'Group', 6, 'Category', 1.0, 1, 'Tech I', 1, NULL)"
            ),
            {"id": type_id, "name": type_name},
        )


def _fittings_workflow_dbs_factory(tmp_path, fake_db_factory, dbs):
    """Build a ``DatabaseConfig``-shaped factory keyed by database_alias.

    Every module under test (``parse_fits``, ``doctrine_update``,
    ``get_type_info``, ``db_utils``, ``fit_update``) resolves a *fresh*
    ``DatabaseConfig(alias)`` on every call rather than caching one, so a
    single alias-keyed cache here is shared correctly across every writer in
    the workflow, exactly like ``_equiv_dbs_factory`` above.
    """
    def factory(alias=None, market_context=None):
        key = alias or market_context.database_alias
        if key not in dbs:
            db = fake_db_factory(tmp_path / f"{key}.db", alias=key)
            with db.engine.begin() as conn:
                if key == "fittings":
                    _create_fittings_schema(conn)
                elif key == "sde":
                    _create_fittings_sde_schema(conn)
                else:
                    _create_fittings_market_schema(conn)
            dbs[key] = db
        return dbs[key]
    return factory


def _patch_fittings_workflow_dbs(monkeypatch, factory) -> None:
    """Point every module that resolves ``DatabaseConfig`` fresh at ``factory``.

    Each module below did ``from ... import DatabaseConfig`` at its own
    module top, so a class patch anywhere else does not reach an
    already-bound name in another module's namespace — each must be patched
    individually, same reasoning as ``TestEquivPush``'s
    equiv_handlers/push double-patch. ``cli_tools.push`` is where every CLI
    push now resolves its DatabaseConfig, so a fake patched only onto a
    writer module would leave the push unintercepted.
    """
    monkeypatch.setattr("mkts_backend.utils.parse_fits.DatabaseConfig", factory)
    monkeypatch.setattr("mkts_backend.utils.doctrine_update.DatabaseConfig", factory)
    monkeypatch.setattr("mkts_backend.utils.get_type_info.DatabaseConfig", factory)
    monkeypatch.setattr("mkts_backend.utils.db_utils.DatabaseConfig", factory)
    monkeypatch.setattr("mkts_backend.cli_tools.fit_update.DatabaseConfig", factory)
    monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
    monkeypatch.setattr("mkts_backend.config.db_config.DatabaseConfig", factory)


def _fake_multi_type_info(type_ids) -> pd.DataFrame:
    """Stand-in for db_utils.get_type_info's SDE lookup, multi-row version.

    Same rationale as ``_fake_type_info`` above: ``get_type_info`` reads
    through the module-level ``sde_db`` bound at ``db_utils`` import time,
    which a ``DatabaseConfig`` class patch does not reach.
    """
    return pd.DataFrame([
        {
            "type_id": tid, "type_name": f"Type {tid}", "group_id": 18,
            "group_name": "Group", "category_id": 6, "category_name": "Category",
        }
        for tid in type_ids
    ])


def _write_fittings_eft_fixture(tmp_path, suffix: str = ""):
    fit_file = tmp_path / f"fit{suffix}.txt"
    fit_file.write_text(_FITTINGS_EFT_TEXT)
    return fit_file


def _write_fittings_meta_fixture(tmp_path, fit_id: int, doctrine_id: int, suffix: str = ""):
    meta_file = tmp_path / f"meta{suffix}.json"
    meta_file.write_text(json.dumps({
        "fit_id": fit_id,
        "name": "Test HFI",
        "description": "test fit",
        "doctrine_id": doctrine_id,
        "target": 10,
    }))
    return meta_file


class TestFittingsPush:
    """Drives ``fit-manager add --meta-file`` — the highest-level PUBLIC,
    non-interactive entry point onto ``update_fit_workflow``. ``interactive_add_fit`` (``interactive=True``)
    prompts via ``rich.prompt`` and cannot be driven headlessly without
    extensively faking stdin, so per the brief's fallback instruction we use
    the non-interactive ``add`` subcommand instead and record that choice
    here.
    """

    def test_update_fit_workflow_pushes_fittings_db(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """update_fit_workflow writes the fittings replica and the market
        replica; both must push exactly once for a single-market add."""

        dbs = {}
        factory = _fittings_workflow_dbs_factory(tmp_path, fake_db_factory, dbs)
        _patch_fittings_workflow_dbs(monkeypatch, factory)
        monkeypatch.setattr(
            "mkts_backend.utils.db_utils.get_type_info",
            lambda type_ids, remote=False: _fake_multi_type_info(type_ids),
        )

        fit_file = _write_fittings_eft_fixture(tmp_path)
        meta_file = _write_fittings_meta_fixture(tmp_path, fit_id=99001, doctrine_id=501)

        assert handle_fit_manager(
            ["add", f"--file={fit_file}", f"--meta-file={meta_file}",
             "--db-alias=wcmktnewkeeptest"],
            "primary",
        )

        assert dbs["fittings"].pushes == 1, "fittings replica never reached Turso"
        assert dbs["wcmktnewkeeptest"].pushes == 1, "market replica never reached Turso"

        with dbs["fittings"].engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM fittings_fitting WHERE id = 99001")
            ).scalar() == 1
            # Every type the fit references must exist in fittings_type before
            # push, or Turso cloud rejects the item rows (FK enforced remotely).
            assert {
                r[0] for r in conn.execute(text("SELECT type_id FROM fittings_type"))
            } == set(_FITTINGS_EFT_TYPE_MAP.values())
        with dbs["wcmktnewkeeptest"].engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM doctrine_fits WHERE fit_id = 99001")
            ).scalar() == 1

    def test_multi_market_update_pushes_fittings_once(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """The workflow runs once per configured market, but fittings is
        shared; the outer CLI invocation must push it only once, while each
        market alias it touched pushes exactly once too."""
        from mkts_backend.config.market_context import MarketContext

        expected_markets = {
            MarketContext.from_settings(m).database_alias
            for m in MarketContext.list_available()
        }
        assert len(expected_markets) > 1, "test requires more than one configured market"

        dbs = {}
        factory = _fittings_workflow_dbs_factory(tmp_path, fake_db_factory, dbs)
        _patch_fittings_workflow_dbs(monkeypatch, factory)
        monkeypatch.setattr(
            "mkts_backend.utils.db_utils.get_type_info",
            lambda type_ids, remote=False: _fake_multi_type_info(type_ids),
        )

        fit_file = _write_fittings_eft_fixture(tmp_path, suffix="_multi")
        meta_file = _write_fittings_meta_fixture(
            tmp_path, fit_id=99002, doctrine_id=502, suffix="_multi"
        )

        assert handle_fit_manager(
            ["add", f"--file={fit_file}", f"--meta-file={meta_file}", "--market=all"],
            "all",
        )

        assert expected_markets <= set(dbs)
        assert dbs["fittings"].pushes == 1, "fittings must push exactly once per invocation"
        for alias in expected_markets:
            assert dbs[alias].pushes == 1, {a: d.pushes for a, d in dbs.items()}

    def test_add_fails_when_one_market_replica_cannot_be_opened(
        self, tmp_path, monkeypatch, fake_db_factory, capsys, caplog
    ):
        """A market replica that raises before its transaction starts (for
        example a remote mismatch) must fail the command. The fittings write
        and the healthy markets still push."""
        from mkts_backend.config.market_context import MarketContext

        markets = sorted(
            MarketContext.from_settings(m).database_alias
            for m in MarketContext.list_available()
        )
        assert len(markets) > 1, "test requires more than one configured market"
        broken = markets[-1]

        dbs = {}
        healthy_factory = _fittings_workflow_dbs_factory(tmp_path, fake_db_factory, dbs)

        def factory(alias=None, market_context=None):
            if (alias or market_context.database_alias) == broken:
                raise RuntimeError(f"{broken}: remote mismatch")
            return healthy_factory(alias, market_context)

        _patch_fittings_workflow_dbs(monkeypatch, factory)
        monkeypatch.setattr(
            "mkts_backend.utils.db_utils.get_type_info",
            lambda type_ids, remote=False: _fake_multi_type_info(type_ids),
        )

        fit_file = _write_fittings_eft_fixture(tmp_path, suffix="_broken")
        meta_file = _write_fittings_meta_fixture(
            tmp_path, fit_id=99003, doctrine_id=503, suffix="_broken"
        )

        assert handle_fit_manager(
            ["add", f"--file={fit_file}", f"--meta-file={meta_file}", "--market=all"],
            "all",
        ) is False

        out = capsys.readouterr().out
        assert "Saved fit" not in out
        assert f"not saved to: {broken}" in out
        assert "Completed fit update" not in caplog.text
        assert dbs["fittings"].pushes == 1
        for alias in markets[:-1]:
            assert dbs[alias].pushes == 1, {a: d.pushes for a, d in dbs.items()}


class TestCreateDoctrineCommandPush:
    """``create_doctrine_command`` calls ``create_doctrine`` exactly once
    (unlike ``update_fit_workflow``, which is invoked per-market) so it owns
    its own push directly rather than needing an accumulator."""

    def test_create_doctrine_command_pushes_fittings_once(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = _fittings_workflow_dbs_factory(tmp_path, fake_db_factory, dbs)
        _patch_fittings_workflow_dbs(monkeypatch, factory)

        assert fit_update.create_doctrine_command(
            name="Test Doctrine",
            description="desc",
            doctrine_id=777,
            interactive=False,
        )

        assert dbs["fittings"].pushes == 1
        with dbs["fittings"].engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM fittings_doctrine WHERE id = 777")
            ).scalar() == 1


class TestDoctrinePush:
    """Task 10 — ``update-target``, ``update-friendly-name``,
    ``populate-friendly-names``, ``remove``, and ``doctrine-remove-fit`` must
    each push their touched aliases; the friendly-name commands used to write
    ``db_alias`` twice under a local/remote split that no longer exists.
    """

    def _target_dbs_factory(self, tmp_path, fake_db_factory, dbs):
        """Alias-keyed factory with a doctrine_fits + ship_targets market schema.

        Used for the update-target tests, which only touch a single market
        database (no fittings/sde involved).
        """
        def factory(alias=None, market_context=None):
            key = alias or market_context.database_alias
            if key not in dbs:
                db = fake_db_factory(tmp_path / f"{key}.db", alias=key)
                with db.engine.begin() as conn:
                    conn.execute(text(
                        "CREATE TABLE doctrine_fits (fit_id INTEGER PRIMARY KEY, "
                        "fit_name TEXT, ship_type_id INTEGER, ship_name TEXT, "
                        "target INTEGER, market_flag TEXT)"
                    ))
                    conn.execute(text(
                        "CREATE TABLE ship_targets (fit_id INTEGER PRIMARY KEY, "
                        "fit_name TEXT, ship_id INTEGER, ship_name TEXT, "
                        "ship_target INTEGER, created_at TEXT)"
                    ))
                dbs[key] = db
            return dbs[key]
        return factory

    def test_update_target_pushes(self, tmp_path, monkeypatch, fake_db_factory):
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._target_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.doctrine_update.DatabaseConfig", factory)

        db = factory(alias="wcmktnewkeeptest")
        with db.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO doctrine_fits (fit_id, fit_name, ship_type_id, "
                "ship_name, target, market_flag) VALUES "
                "(39, 'Test Fit', 587, 'Rifter', 10, 'primary')"
            ))

        monkeypatch.setattr(fit_update, "_flag_to_aliases", lambda flag: {"wcmktnewkeeptest"})
        assert fit_update.update_target_command(
            fit_id=39, target=20, market_flag="primary",
            db_alias="wcmktnewkeeptest",
        )

        with db.engine.connect() as conn:
            target_row = conn.execute(
                text("SELECT target FROM doctrine_fits WHERE fit_id = 39")
            ).fetchone()
            assert target_row[0] == 20
            ship_target_row = conn.execute(
                text("SELECT ship_target FROM ship_targets WHERE fit_id = 39")
            ).fetchone()
            assert ship_target_row[0] == 20
        assert db.pushes == 1, "update-target never reached Turso"

    def test_update_target_push_failure_fails_the_command(
        self, tmp_path, monkeypatch, fake_db_factory, capsys
    ):
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._target_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.doctrine_update.DatabaseConfig", factory)

        db = factory(alias="wcmktnewkeeptest")
        with db.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO doctrine_fits (fit_id, fit_name, ship_type_id, "
                "ship_name, target, market_flag) VALUES "
                "(39, 'Test Fit', 587, 'Rifter', 10, 'primary')"
            ))

        def boom():
            raise RuntimeError("turso unreachable")
        db.push = boom

        monkeypatch.setattr(fit_update, "_flag_to_aliases", lambda flag: {"wcmktnewkeeptest"})
        result = fit_update.update_target_command(
            fit_id=39, target=20, market_flag="primary",
            db_alias="wcmktnewkeeptest",
        )

        assert result is False
        # The local write is the writer's job and happens before the push
        # that reports failure.
        with db.engine.connect() as conn:
            target_row = conn.execute(
                text("SELECT target FROM doctrine_fits WHERE fit_id = 39")
            ).fetchone()
            assert target_row[0] == 20
        captured = capsys.readouterr()
        assert "turso unreachable" in captured.out, (
            "push() must actually have been called and raised for this "
            "test to be meaningful"
        )

    def test_update_friendly_name_writes_once_and_pushes_once(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """The command used to write the same replica twice under a
        local/remote split that no longer exists."""
        from mkts_backend.cli_tools import fit_update
        from mkts_backend.config.market_context import MarketContext

        expected_markets = {
            MarketContext.from_settings(m).database_alias
            for m in MarketContext.list_available()
        }
        primary_alias = MarketContext.from_settings("primary").database_alias
        assert primary_alias in expected_markets

        dbs = {}

        def factory(alias=None, market_context=None):
            key = alias or market_context.database_alias
            if key not in dbs:
                db = fake_db_factory(tmp_path / f"{key}.db", alias=key)
                with db.engine.begin() as conn:
                    conn.execute(text(
                        "CREATE TABLE doctrine_fits (fit_id INTEGER PRIMARY KEY, "
                        "doctrine_id INTEGER, friendly_name TEXT)"
                    ))
                    conn.execute(text(
                        "INSERT INTO doctrine_fits (fit_id, doctrine_id) VALUES (1, 501)"
                    ))
                dbs[key] = db
            return dbs[key]

        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.doctrine_update.DatabaseConfig", factory)

        update_calls: list[int] = []
        original_update = fit_update.update_doctrine_friendly_name

        def counted_update(conn, doctrine_id, friendly_name):
            update_calls.append(doctrine_id)
            return original_update(conn, doctrine_id, friendly_name)

        monkeypatch.setattr(fit_update, "update_doctrine_friendly_name", counted_update)

        assert fit_update.update_friendly_name_command(
            doctrine_id=501, friendly_name="Test Doctrine", db_alias=primary_alias,
        )

        assert set(dbs) == expected_markets
        # Each configured market updated exactly once (no duplicate local/remote write).
        assert len(update_calls) == len(expected_markets), update_calls
        for alias in expected_markets:
            assert dbs[alias].pushes == 1, {a: d.pushes for a, d in dbs.items()}
            with dbs[alias].engine.connect() as conn:
                name = conn.execute(
                    text("SELECT friendly_name FROM doctrine_fits WHERE fit_id = 1")
                ).scalar()
                assert name == "Test Doctrine"

    def test_populate_friendly_names_pushes_each_configured_market(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """``sync_friendly_names_to_remote`` is gone; propagation now comes
        from calling ``populate_friendly_names_from_json`` once per
        configured market and pushing each one that actually updated rows."""
        import json as json_module
        from mkts_backend.cli_tools import fit_update
        from mkts_backend.config.market_context import MarketContext

        expected_markets = {
            MarketContext.from_settings(m).database_alias
            for m in MarketContext.list_available()
        }
        primary_alias = MarketContext.from_settings("primary").database_alias

        dbs = {}

        def factory(alias=None, market_context=None):
            key = alias or market_context.database_alias
            if key not in dbs:
                db = fake_db_factory(tmp_path / f"{key}.db", alias=key)
                with db.engine.begin() as conn:
                    conn.execute(text(
                        "CREATE TABLE doctrine_fits (fit_id INTEGER PRIMARY KEY, "
                        "doctrine_id INTEGER, friendly_name TEXT)"
                    ))
                    conn.execute(text(
                        "INSERT INTO doctrine_fits (fit_id, doctrine_id) VALUES (7, 900)"
                    ))
                dbs[key] = db
            return dbs[key]

        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.doctrine_update.DatabaseConfig", factory)

        json_path = tmp_path / "doctrine_names.json"
        json_path.write_text(json_module.dumps(
            [{"fit_id": 7, "doctrine_id": 900, "friendly_name": "Hurricane"}]
        ))

        assert fit_update.populate_friendly_names_command(
            json_path=str(json_path), db_alias=primary_alias,
        )

        assert set(dbs) == expected_markets
        for alias in expected_markets:
            assert dbs[alias].pushes == 1, {a: d.pushes for a, d in dbs.items()}
            with dbs[alias].engine.connect() as conn:
                name = conn.execute(
                    text("SELECT friendly_name FROM doctrine_fits WHERE fit_id = 7")
                ).scalar()
                assert name == "Hurricane"

    def _doctrine_remove_dbs_factory(self, tmp_path, fake_db_factory, dbs):
        """Alias-keyed factory for ``remove_fit_command``'s three DB roles."""
        def factory(alias=None, market_context=None):
            key = alias or market_context.database_alias
            if key not in dbs:
                db = fake_db_factory(tmp_path / f"{key}.db", alias=key)
                with db.engine.begin() as conn:
                    if key == "fittings":
                        conn.execute(text(
                            "CREATE TABLE fittings_fitting (id INTEGER PRIMARY KEY, "
                            "description TEXT, name TEXT, ship_type_id INTEGER)"
                        ))
                        conn.execute(text(
                            "CREATE TABLE fittings_doctrine (id INTEGER PRIMARY KEY, "
                            "name TEXT, description TEXT)"
                        ))
                        conn.execute(text(
                            "CREATE TABLE fittings_doctrine_fittings (id INTEGER "
                            "PRIMARY KEY, doctrine_id INTEGER, fitting_id INTEGER)"
                        ))
                    elif key == "sde":
                        conn.execute(text(
                            "CREATE TABLE sdetypes (typeID INTEGER PRIMARY KEY, "
                            "typeName TEXT)"
                        ))
                    else:
                        conn.execute(text(
                            "CREATE TABLE doctrines (fit_id INTEGER)"
                        ))
                        conn.execute(text(
                            "CREATE TABLE doctrine_map (fitting_id INTEGER, "
                            "doctrine_id INTEGER)"
                        ))
                        conn.execute(text(
                            "CREATE TABLE doctrine_fits (fit_id INTEGER, "
                            "doctrine_id INTEGER)"
                        ))
                        conn.execute(text(
                            "CREATE TABLE ship_targets (fit_id INTEGER PRIMARY KEY)"
                        ))
                dbs[key] = db
            return dbs[key]
        return factory

    def test_remove_fit_pushes_market_and_fittings(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._doctrine_remove_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.doctrine_update.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.parse_fits.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.fit_update.Confirm.ask", lambda *a, **k: True)

        market_alias = "wcmktnewkeeptest"
        fittings_db = factory(alias="fittings")
        with fittings_db.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO fittings_fitting (id, name, description, ship_type_id) "
                "VALUES (501, 'Test Fit', 'desc', 587)"
            ))
            conn.execute(text(
                "INSERT INTO fittings_doctrine (id, name, description) "
                "VALUES (10, 'Test Doctrine', '')"
            ))
            conn.execute(text(
                "INSERT INTO fittings_doctrine_fittings (id, doctrine_id, fitting_id) "
                "VALUES (1, 10, 501)"
            ))

        sde_db = factory(alias="sde")
        with sde_db.engine.begin() as conn:
            conn.execute(text("INSERT INTO sdetypes (typeID, typeName) VALUES (587, 'Rifter')"))

        market_db = factory(alias=market_alias)
        with market_db.engine.begin() as conn:
            conn.execute(text("INSERT INTO doctrines (fit_id) VALUES (501)"))
            conn.execute(text(
                "INSERT INTO doctrine_map (fitting_id, doctrine_id) VALUES (501, 10)"
            ))
            conn.execute(text("INSERT INTO doctrine_fits (fit_id) VALUES (501)"))
            conn.execute(text("INSERT INTO ship_targets (fit_id) VALUES (501)"))

        assert fit_update.remove_fit_command(
            fit_id=501, db_alias=market_alias,
        )

        assert dbs[market_alias].pushes == 1, "market replica never reached Turso"
        assert dbs["fittings"].pushes == 1, "fittings replica never reached Turso"

        with dbs[market_alias].engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM doctrines WHERE fit_id = 501")
            ).scalar() == 0
        with dbs["fittings"].engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM fittings_doctrine_fittings WHERE fitting_id = 501")
            ).scalar() == 0

    def test_remove_fit_push_failure_fails_the_command(
        self, tmp_path, monkeypatch, fake_db_factory, capsys
    ):
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._doctrine_remove_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.doctrine_update.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.parse_fits.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.fit_update.Confirm.ask", lambda *a, **k: True)

        market_alias = "wcmktnewkeeptest"
        fittings_db = factory(alias="fittings")
        with fittings_db.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO fittings_fitting (id, name, description, ship_type_id) "
                "VALUES (502, 'Test Fit 2', 'desc', 587)"
            ))
            conn.execute(text(
                "INSERT INTO fittings_doctrine (id, name, description) "
                "VALUES (11, 'Test Doctrine 2', '')"
            ))
            conn.execute(text(
                "INSERT INTO fittings_doctrine_fittings (id, doctrine_id, fitting_id) "
                "VALUES (2, 11, 502)"
            ))

        sde_db = factory(alias="sde")
        with sde_db.engine.begin() as conn:
            conn.execute(text("INSERT INTO sdetypes (typeID, typeName) VALUES (587, 'Rifter')"))

        market_db = factory(alias=market_alias)
        with market_db.engine.begin() as conn:
            conn.execute(text("INSERT INTO doctrines (fit_id) VALUES (502)"))
            conn.execute(text(
                "INSERT INTO doctrine_map (fitting_id, doctrine_id) VALUES (502, 11)"
            ))
            conn.execute(text("INSERT INTO doctrine_fits (fit_id) VALUES (502)"))
            conn.execute(text("INSERT INTO ship_targets (fit_id) VALUES (502)"))

        def boom():
            raise RuntimeError("turso unreachable")
        market_db.push = boom

        result = fit_update.remove_fit_command(
            fit_id=502, db_alias=market_alias,
        )

        assert result is False
        # The market-side deletes ran (the writer's job) before the failed push.
        with market_db.engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM doctrines WHERE fit_id = 502")
            ).scalar() == 0
        # ReplicaUnitOfWork pushes every committed alias independently so one
        # failed push never strands sibling writes, while still failing the command.
        assert dbs["fittings"].pushes == 1
        captured = capsys.readouterr()
        assert "turso unreachable" in captured.out

    def test_doctrine_remove_fit_pushes_market_and_fittings(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._doctrine_remove_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.doctrine_update.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.parse_fits.DatabaseConfig", factory)

        market_alias = "wcmktnewkeeptest"
        fittings_db = factory(alias="fittings")
        with fittings_db.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO fittings_fitting (id, name, description, ship_type_id) "
                "VALUES (503, 'Test Fit 3', 'desc', 587)"
            ))
            conn.execute(text(
                "INSERT INTO fittings_doctrine (id, name, description) "
                "VALUES (12, 'Test Doctrine 3', '')"
            ))
            conn.execute(text(
                "INSERT INTO fittings_doctrine_fittings (id, doctrine_id, fitting_id) "
                "VALUES (3, 12, 503)"
            ))

        market_db = factory(alias=market_alias)
        with market_db.engine.begin() as conn:
            conn.execute(text("INSERT INTO doctrine_map (fitting_id, doctrine_id) VALUES (503, 12)"))
            conn.execute(text(
                "INSERT INTO doctrine_fits (fit_id, doctrine_id) VALUES (503, 12)"
            ))

        assert fit_update.doctrine_remove_fit_command(
            doctrine_id=12, fit_ids=[503], interactive=False,
            db_alias=market_alias,
        )

        assert dbs[market_alias].pushes == 1, "market replica never reached Turso"
        assert dbs["fittings"].pushes == 1, "fittings replica never reached Turso"
        with dbs["fittings"].engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM fittings_doctrine_fittings WHERE fitting_id = 503")
            ).scalar() == 0

    def _seed_fit_in_doctrines(self, factory, market_alias, fit_id, doctrine_ids):
        """Seed one fit linked to several doctrines, with market rows and a ship target."""
        fittings_db = factory(alias="fittings")
        with fittings_db.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO fittings_fitting (id, name, description, ship_type_id) "
                "VALUES (:id, 'Shared Fit', 'desc', 587)"
            ), {"id": fit_id})
            for did in doctrine_ids:
                conn.execute(text(
                    "INSERT INTO fittings_doctrine (id, name, description) "
                    "VALUES (:did, 'Doctrine', '')"
                ), {"did": did})
                conn.execute(text(
                    "INSERT INTO fittings_doctrine_fittings (doctrine_id, fitting_id) "
                    "VALUES (:did, :fid)"
                ), {"did": did, "fid": fit_id})
        market_db = factory(alias=market_alias)
        with market_db.engine.begin() as conn:
            for did in doctrine_ids:
                conn.execute(text(
                    "INSERT INTO doctrine_map (fitting_id, doctrine_id) VALUES (:fid, :did)"
                ), {"fid": fit_id, "did": did})
                conn.execute(text(
                    "INSERT INTO doctrine_fits (fit_id, doctrine_id) VALUES (:fid, :did)"
                ), {"fid": fit_id, "did": did})
            conn.execute(text("INSERT INTO doctrines (fit_id) VALUES (:fid), (:fid)"), {"fid": fit_id})
            conn.execute(text("INSERT INTO ship_targets (fit_id) VALUES (:fid)"), {"fid": fit_id})
        return market_db

    def _count(self, db, sql):
        with db.engine.connect() as conn:
            return conn.execute(text(sql)).scalar()

    def _patch_remove_dbs(self, monkeypatch, factory):
        from mkts_backend.cli_tools import fit_update

        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.doctrine_update.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.parse_fits.DatabaseConfig", factory)

    def test_doctrine_remove_fit_keeps_market_rows_for_fit_in_another_doctrine(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """Unlinking a shared fit from one doctrine must not strip the other doctrine's data."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._doctrine_remove_dbs_factory(tmp_path, fake_db_factory, dbs)
        self._patch_remove_dbs(monkeypatch, factory)
        market_alias = "wcmktnewkeeptest"
        market_db = self._seed_fit_in_doctrines(factory, market_alias, 504, [13, 14])

        assert fit_update.doctrine_remove_fit_command(
            doctrine_id=13, fit_ids=[504], interactive=False,
            db_alias=market_alias,
        )

        assert self._count(market_db, "SELECT count(*) FROM doctrine_fits WHERE doctrine_id = 13") == 0
        assert self._count(market_db, "SELECT count(*) FROM doctrine_map WHERE doctrine_id = 13") == 0
        assert self._count(market_db, "SELECT count(*) FROM doctrine_fits WHERE doctrine_id = 14") == 1
        assert self._count(market_db, "SELECT count(*) FROM doctrines WHERE fit_id = 504") == 2
        assert self._count(market_db, "SELECT count(*) FROM ship_targets WHERE fit_id = 504") == 1

    def test_doctrine_remove_fit_clears_market_rows_for_orphaned_fit(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """Unlinking a fit from its last doctrine in a market drops its stock rows and target."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._doctrine_remove_dbs_factory(tmp_path, fake_db_factory, dbs)
        self._patch_remove_dbs(monkeypatch, factory)
        market_alias = "wcmktnewkeeptest"
        market_db = self._seed_fit_in_doctrines(factory, market_alias, 505, [15])

        assert fit_update.doctrine_remove_fit_command(
            doctrine_id=15, fit_ids=[505], interactive=False,
            db_alias=market_alias,
        )

        assert self._count(market_db, "SELECT count(*) FROM doctrine_fits WHERE fit_id = 505") == 0
        assert self._count(market_db, "SELECT count(*) FROM doctrines WHERE fit_id = 505") == 0
        assert self._count(market_db, "SELECT count(*) FROM ship_targets WHERE fit_id = 505") == 0


class TestUpdateFitWorkflowCallSiteCoverage:
    """Guard against a non-dry-run caller omitting ``uow=`` (which would push
    per-call rather than participating in the command's single unit of work)."""

    def test_every_write_call_site_passes_uow(self):
        import re
        from pathlib import Path

        src_root = Path(__file__).resolve().parent.parent / "src" / "mkts_backend"
        call_sites: list[tuple[str, int, str]] = []
        for path in src_root.rglob("*.py"):
            source = path.read_text()
            for match in re.finditer(r"\bupdate_fit_workflow\(", source):
                line_start = source.rfind("\n", 0, match.start()) + 1
                line_end = source.find("\n", match.start())
                line = source[line_start: line_end if line_end != -1 else len(source)]
                if line.lstrip().startswith("def "):
                    continue  # the function definition itself, not a call
                depth = 0
                end = match.end() - 1
                for idx in range(match.end() - 1, len(source)):
                    if source[idx] == "(":
                        depth += 1
                    elif source[idx] == ")":
                        depth -= 1
                        if depth == 0:
                            end = idx
                            break
                call_text = source[match.start(): end + 1]
                line_no = source.count("\n", 0, match.start()) + 1
                call_sites.append((str(path.relative_to(src_root.parent.parent)), line_no, call_text))

        assert call_sites, "expected at least one update_fit_workflow(...) call site"
        missing = [
            f"{path}:{line_no}" for path, line_no, call_text in call_sites
            if "dry_run=True" not in call_text and "uow=" not in call_text
        ]
        assert not missing, f"update_fit_workflow write call sites missing uow=: {missing}"


def test_update_fit_workflow_write_requires_a_unit_of_work():
    """Without a unit of work nothing would push the write."""
    from mkts_backend.utils.parse_fits import update_fit_workflow

    with pytest.raises(ValueError, match="uow"):
        update_fit_workflow(fit_id=1, fit_file="unused.txt", metadata_override={})


# ---------------------------------------------------------------------------
# TestMultiAliasPush (Task 11) — _execute_market_plan's two write loops
# ---------------------------------------------------------------------------
#
# _execute_market_plan (fit_update.py) buckets writes by (is_remote, alias)
# and applies each bucket in its own `engine.begin()` transaction (Phase 3),
# then runs a second orphan-cleanup pass over every configured alias for any
# fit that was fully removed (Phase 4) — which can add writes to an alias
# Phase 3 already processed. Both phases must push each distinct touched
# alias exactly once, after BOTH phases finish, skipping any alias whose
# bucket raised (rolled back, so nothing genuinely new landed from that
# bucket — see the docstring inside _execute_market_plan for why a rolled-
# back bucket's alias is excluded rather than force-pushed).
#
# ``_apply_step`` and the orphan-cleanup helpers (``_check_fit_orphaned``,
# ``remove_doctrines_for_fit``, ``remove_ship_target``) are monkeypatched to
# write a bare marker row through the caller's transaction rather than
# exercising the full provisioning machinery (upsert_doctrine_fits,
# upsert_lead_ship, etc.) — that machinery is already covered by
# TestFittingsPush/TestDoctrinePush above and by test_fit_update_assign.py.
# This keeps the fixture hermetic while still exercising a real
# engine.begin() transaction per bucket and a real (counted) push() per
# alias, which is what this task is actually about.

_MARKER_TABLE_SQL = (
    "CREATE TABLE marker (id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "alias TEXT, fit_id INTEGER)"
)


class TestMultiAliasPush:
    def _plan_dbs_factory(self, tmp_path, fake_db_factory, dbs):
        def factory(alias=None, market_context=None):
            key = alias or market_context.database_alias
            if key not in dbs:
                db = fake_db_factory(tmp_path / f"{key}.db", alias=key)
                with db.engine.begin() as conn:
                    conn.execute(text(_MARKER_TABLE_SQL))
                dbs[key] = db
            return dbs[key]
        return factory

    def _patch_flag_and_aliases(self, monkeypatch, fit_update, flag_map, configured):
        """Replace the two settings-derived helpers _execute_market_plan uses
        to turn a plan into (is_remote, alias) buckets, so a test plan's
        market_flag/new_flag strings map to whatever aliases it wants
        regardless of the real settings.toml market configuration."""
        monkeypatch.setattr(
            fit_update, "_configured_market_db_aliases",
            lambda market_flag=None: list(configured),
        )
        monkeypatch.setattr(
            fit_update, "_flag_to_aliases",
            lambda flag: set(flag_map.get(flag, ())),
        )

    def test_assign_market_pushes_each_touched_alias_once(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """Two markets touched, two pushes, one each — not one push for the
        first alias repeated, and not a push per step."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._plan_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        self._patch_flag_and_aliases(
            monkeypatch, fit_update,
            flag_map={"flagA": {"aliasA"}, "flagB": {"aliasB"}},
            configured=["aliasA", "aliasB"],
        )
        monkeypatch.setattr(fit_update, "_prepare_watchlist_for_fit", lambda *a, **k: None)

        applied: list[tuple[str, int]] = []

        def fake_apply_step(conn, step_type, p, arg, alias="", fittings_conn=None):
            conn.execute(
                text("INSERT INTO marker (alias, fit_id) VALUES (:a, :f)"),
                {"a": alias, "f": p["fit_id"]},
            )
            applied.append((alias, p["fit_id"]))
            return True

        monkeypatch.setattr(fit_update, "_apply_step", fake_apply_step)

        plans = [
            {"fit_id": 1, "doctrine_id": 10, "action": "update",
             "market_flag": "flagA", "new_flag": "flagA", "doctrine_name": "D"},
            {"fit_id": 2, "doctrine_id": 10, "action": "update",
             "market_flag": "flagB", "new_flag": "flagB", "doctrine_name": "D"},
        ]

        result = fit_update._execute_market_plan(plans, db_alias="aliasA")

        assert result["push_failed"] is False
        assert result["bucket_failures"] == 0
        assert set(dbs) == {"aliasA", "aliasB", "fittings"}
        assert dbs["fittings"].pushes == 0, "fittings was opened read-only for watchlist prep"
        assert dbs["aliasA"].pushes == 1, {a: d.pushes for a, d in dbs.items()}
        assert dbs["aliasB"].pushes == 1, {a: d.pushes for a, d in dbs.items()}
        assert sorted(applied) == [("aliasA", 1), ("aliasB", 2)]

    def test_alias_whose_bucket_raised_is_not_pushed(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """A failed bucket must not push a half-applied plan."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._plan_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        self._patch_flag_and_aliases(
            monkeypatch, fit_update,
            flag_map={"flagA": {"aliasA"}, "flagB": {"aliasB"}},
            configured=["aliasA", "aliasB"],
        )
        monkeypatch.setattr(fit_update, "_prepare_watchlist_for_fit", lambda *a, **k: None)

        def fake_apply_step(conn, step_type, p, arg, alias="", fittings_conn=None):
            if alias == "aliasB":
                # One of the four exception types _execute_market_plan's
                # bucket-level except actually catches (see the source);
                # anything else would be swallowed as a mere step failure
                # and would NOT roll back or fail the bucket.
                raise ConnectionError("simulated turso outage")
            conn.execute(
                text("INSERT INTO marker (alias, fit_id) VALUES (:a, :f)"),
                {"a": alias, "f": p["fit_id"]},
            )
            return True

        monkeypatch.setattr(fit_update, "_apply_step", fake_apply_step)

        plans = [
            {"fit_id": 1, "doctrine_id": 10, "action": "update",
             "market_flag": "flagA", "new_flag": "flagA", "doctrine_name": "D"},
            {"fit_id": 2, "doctrine_id": 10, "action": "update",
             "market_flag": "flagB", "new_flag": "flagB", "doctrine_name": "D"},
        ]

        result = fit_update._execute_market_plan(plans, db_alias="aliasA")

        assert result["bucket_failures"] == 1
        assert set(dbs) == {"aliasA", "aliasB", "fittings"}
        assert dbs["fittings"].pushes == 0, "fittings was opened read-only for watchlist prep"
        assert dbs["aliasA"].pushes == 1, "the healthy alias must still be pushed"
        assert dbs["aliasB"].pushes == 0, "a bucket that raised must not be pushed"
        with dbs["aliasB"].engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM marker")).scalar() == 0, (
                "the raised bucket's own write must have rolled back too"
            )

    def test_orphan_cleanup_writes_are_included_in_the_push(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """The second loop at fit_update.py:1415 adds writes after the first
        loop; a push placed inside the first loop would miss them."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._plan_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        self._patch_flag_and_aliases(
            monkeypatch, fit_update,
            flag_map={"flagA": {"aliasA"}},
            configured=["aliasA", "aliasB"],
        )
        monkeypatch.setattr(fit_update, "_prepare_watchlist_for_fit", lambda *a, **k: None)

        def fake_apply_step(conn, step_type, p, arg, alias="", fittings_conn=None):
            assert step_type == "remove_row"
            conn.execute(
                text("INSERT INTO marker (alias, fit_id) VALUES (:a, :f)"),
                {"a": alias, "f": p["fit_id"]},
            )
            return True

        monkeypatch.setattr(fit_update, "_apply_step", fake_apply_step)
        monkeypatch.setattr(fit_update, "_check_fit_orphaned", lambda conn, fid: True)

        def fake_remove_doctrines_for_fit(conn, fid):
            conn.execute(
                text("INSERT INTO marker (alias, fit_id) VALUES ('orphan-cleanup', :f)"),
                {"f": fid},
            )
            return 1

        monkeypatch.setattr(fit_update, "remove_doctrines_for_fit", fake_remove_doctrines_for_fit)
        monkeypatch.setattr(fit_update, "remove_ship_target", lambda conn, fid: 0)

        # A single "remove" plan whose flag covers only aliasA: Phase 3
        # writes aliasA alone. aliasB is untouched until Phase 4's
        # orphan-cleanup pass, which iterates every configured alias.
        plans = [
            {"fit_id": 3, "doctrine_id": 20, "action": "remove",
             "remove_flag": "flagA", "doctrine_name": "D"},
        ]

        result = fit_update._execute_market_plan(plans, db_alias="aliasA")

        assert result["bucket_failures"] == 0
        assert result["push_failed"] is False
        assert set(dbs) == {"aliasA", "aliasB"}
        # aliasA is written by BOTH loops but must push exactly once.
        assert dbs["aliasA"].pushes == 1, {a: d.pushes for a, d in dbs.items()}
        # aliasB is written ONLY by the orphan-cleanup pass; it must still
        # be covered by the single post-loop push, not missed because the
        # first loop never touched it.
        assert dbs["aliasB"].pushes == 1, {a: d.pushes for a, d in dbs.items()}
        with dbs["aliasA"].engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM marker WHERE fit_id = 3")
            ).scalar() == 2, "expected one row from Phase 3 and one from Phase 4 cleanup"
        with dbs["aliasB"].engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM marker WHERE fit_id = 3")
            ).scalar() == 1, "aliasB is only ever touched by the orphan-cleanup pass"

    def test_push_failure_does_not_abort_pushing_the_remaining_aliases(
        self, tmp_path, monkeypatch, fake_db_factory, capsys
    ):
        """A push failure on one alias must still be attempted for every
        other touched alias (matches the brief's pseudocode, which loops
        over ALL of sorted(touched - failed) rather than stopping at the
        first push exception), and must mark the result as failed."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._plan_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        self._patch_flag_and_aliases(
            monkeypatch, fit_update,
            flag_map={"flagA": {"aliasA"}, "flagB": {"aliasB"}},
            configured=["aliasA", "aliasB"],
        )
        monkeypatch.setattr(fit_update, "_prepare_watchlist_for_fit", lambda *a, **k: None)

        def fake_apply_step(conn, step_type, p, arg, alias="", fittings_conn=None):
            conn.execute(
                text("INSERT INTO marker (alias, fit_id) VALUES (:a, :f)"),
                {"a": alias, "f": p["fit_id"]},
            )
            return True

        monkeypatch.setattr(fit_update, "_apply_step", fake_apply_step)

        plans = [
            {"fit_id": 1, "doctrine_id": 10, "action": "update",
             "market_flag": "flagA", "new_flag": "flagA", "doctrine_name": "D"},
            {"fit_id": 2, "doctrine_id": 10, "action": "update",
             "market_flag": "flagB", "new_flag": "flagB", "doctrine_name": "D"},
        ]

        # aliasA sorts before aliasB, so this proves the push loop keeps
        # going past the first failure rather than returning early.
        broken = factory(alias="aliasA")

        def boom():
            raise RuntimeError("turso unreachable")
        broken.push = boom

        result = fit_update._execute_market_plan(plans, db_alias="aliasA")

        assert result["push_failed"] is True
        assert result["bucket_failures"] == 0
        assert dbs["aliasB"].pushes == 1, (
            "a push failure on one alias must not skip pushing the rest"
        )
        captured = capsys.readouterr()
        assert "Push failed for aliasA" in captured.out

    def test_step_failure_does_not_block_the_alias_push_but_is_visible_in_counters(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """Controller ruling (item 3): a per-step non-fatal exception is
        swallowed by _apply_step's inner try/except as a step failure and
        does NOT roll back the bucket (see the `continue` at fit_update.py's
        Phase 3 inner handler) — the bucket's other, already-applied work is
        genuine local truth, so it is still pushed; the CDC queue converges.
        But the failure must remain visible via counters["step_failures"] so
        a consumer can still fail the command (see
        TestAssignMarketDispatcherPushGate's step-failure tests below)."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._plan_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        self._patch_flag_and_aliases(
            monkeypatch, fit_update,
            flag_map={"flagA": {"aliasA"}},
            configured=["aliasA"],
        )
        monkeypatch.setattr(fit_update, "_prepare_watchlist_for_fit", lambda *a, **k: None)

        def fake_apply_step(conn, step_type, p, arg, alias="", fittings_conn=None):
            # A generic (non-DB) exception — hits the inner "step failure"
            # except, not the outer bucket-level except.
            raise RuntimeError("non-fatal step error")

        monkeypatch.setattr(fit_update, "_apply_step", fake_apply_step)

        plans = [
            {"fit_id": 1, "doctrine_id": 10, "action": "update",
             "market_flag": "flagA", "new_flag": "flagA", "doctrine_name": "D"},
        ]

        result = fit_update._execute_market_plan(plans, db_alias="aliasA")

        assert result["step_failures"] == 1
        assert result["bucket_failures"] == 0
        assert result["push_failed"] is False
        assert dbs["aliasA"].pushes == 1, (
            "the bucket did not roll back, so its alias must still be pushed"
        )

    def test_provisioning_reuses_the_open_fittings_connection(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._plan_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        self._patch_flag_and_aliases(
            monkeypatch, fit_update,
            flag_map={"flagB": {"aliasB"}},
            configured=["aliasA", "aliasB"],
        )
        prep_conns, provision_conns = [], []
        monkeypatch.setattr(
            fit_update, "_prepare_watchlist_for_fit",
            lambda p, alias, *, conn=None, fittings_conn=None: prep_conns.append(fittings_conn),
        )
        monkeypatch.setattr(
            fit_update, "_provision_fit_in_market",
            lambda conn, p, market_flag, fittings_conn=None: provision_conns.append(fittings_conn),
        )

        # No alias holds the fit yet, so aliasB gets one "provision" step.
        plans = [
            {"fit_id": 1, "doctrine_id": 10, "action": "update",
             "market_flag": "unassigned", "new_flag": "flagB", "doctrine_name": "D"},
        ]

        fit_update._execute_market_plan(plans, db_alias="aliasA")

        assert len(provision_conns) == 1
        assert provision_conns[0] is not None
        assert provision_conns[0] is prep_conns[0]

    def test_failed_step_rolls_back_its_own_writes(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """A step that writes and then raises a non-DB error must not leave
        its partial writes in the bucket that is committed and pushed."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._plan_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        self._patch_flag_and_aliases(
            monkeypatch, fit_update,
            flag_map={"flagA": {"aliasA"}},
            configured=["aliasA"],
        )
        monkeypatch.setattr(fit_update, "_prepare_watchlist_for_fit", lambda *a, **k: None)

        def fake_apply_step(conn, step_type, p, arg, alias="", fittings_conn=None):
            conn.execute(
                text("INSERT INTO marker (alias, fit_id) VALUES (:a, :f)"),
                {"a": alias, "f": p["fit_id"]},
            )
            if p["fit_id"] == 1:
                raise ValueError("type_id missing from sdetypes")
            return True

        monkeypatch.setattr(fit_update, "_apply_step", fake_apply_step)

        plans = [
            {"fit_id": fid, "doctrine_id": 10, "action": "update",
             "market_flag": "flagA", "new_flag": "flagA", "doctrine_name": "D"}
            for fid in (1, 2)
        ]

        result = fit_update._execute_market_plan(plans, db_alias="aliasA")

        assert result["step_failures"] == 1
        assert dbs["aliasA"].pushes == 1
        with dbs["aliasA"].engine.connect() as conn:
            assert conn.execute(text("SELECT fit_id FROM marker")).fetchall() == [(2,)]

    def test_failed_watchlist_prep_rolls_back_and_counts_as_step_failure(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        factory = self._plan_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        self._patch_flag_and_aliases(
            monkeypatch, fit_update,
            flag_map={"flagA": {"aliasA"}},
            configured=["aliasA"],
        )

        def fake_prepare_watchlist(p, alias, *, conn=None, fittings_conn=None):
            conn.execute(
                text("INSERT INTO marker (alias, fit_id) VALUES ('watchlist', :f)"),
                {"f": p["fit_id"]},
            )
            raise ValueError("no SDE type info")

        monkeypatch.setattr(fit_update, "_prepare_watchlist_for_fit", fake_prepare_watchlist)
        monkeypatch.setattr(
            fit_update, "_apply_step", lambda conn, step_type, p, arg, alias="", fittings_conn=None: True
        )

        plans = [
            {"fit_id": 1, "doctrine_id": 10, "action": "update",
             "market_flag": "flagA", "new_flag": "flagA", "doctrine_name": "D"},
        ]

        result = fit_update._execute_market_plan(plans, db_alias="aliasA")

        assert result["step_failures"] == 1
        with dbs["aliasA"].engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM marker")).scalar() == 0


class TestUnassignRemovesRowWhereItLives:
    """``unassign-market`` must delete the ``doctrine_fits`` row from every
    market database that holds it, not only from the selected market's."""

    _FLAGS = {
        "primary": {"aliasA", "aliasC"},
        "deployment": {"aliasB"},
        "all": {"aliasA", "aliasB", "aliasC"},
    }

    def _setup(self, tmp_path, monkeypatch, fake_db_factory, rows):
        """Create three market DBs and seed ``rows`` as {alias: market_flag}."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        for alias in ("aliasA", "aliasB", "aliasC"):
            db = fake_db_factory(tmp_path / f"{alias}.db", alias=alias)
            with db.engine.begin() as conn:
                conn.execute(text(
                    "CREATE TABLE doctrine_fits (doctrine_id INTEGER, fit_id INTEGER, "
                    "market_flag TEXT, doctrine_name TEXT, fit_name TEXT, ship_name TEXT, "
                    "ship_type_id INTEGER, target INTEGER)"
                ))
                conn.execute(text(
                    "CREATE TABLE doctrine_map (doctrine_id INTEGER, fitting_id INTEGER)"
                ))
                conn.execute(text("CREATE TABLE doctrines (fit_id INTEGER)"))
                conn.execute(text("CREATE TABLE ship_targets (fit_id INTEGER)"))
                if alias in rows:
                    conn.execute(
                        text(
                            "INSERT INTO doctrine_fits VALUES "
                            "(20, 500, :flag, 'D', 'F', 'Rifter', 587, 10)"
                        ),
                        {"flag": rows[alias]},
                    )
                    conn.execute(text("INSERT INTO doctrine_map VALUES (20, 500)"))
            dbs[alias] = db

        monkeypatch.setattr(
            fit_update, "DatabaseConfig",
            lambda alias=None, market_context=None: dbs[alias],
        )
        monkeypatch.setattr(
            fit_update, "_configured_market_db_aliases",
            lambda market_flag=None: ["aliasA", "aliasB", "aliasC"],
        )
        monkeypatch.setattr(
            fit_update, "_flag_to_aliases", lambda flag: set(self._FLAGS.get(flag, ()))
        )
        return fit_update, dbs

    @staticmethod
    def _aliases_holding_row(dbs):
        held = set()
        for alias, db in dbs.items():
            with db.engine.connect() as conn:
                if conn.execute(text("SELECT COUNT(*) FROM doctrine_fits")).scalar():
                    held.add(alias)
        return held

    def test_unassign_all_removes_row_found_only_in_another_market(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        fit_update, dbs = self._setup(
            tmp_path, monkeypatch, fake_db_factory, {"aliasB": "deployment"}
        )

        result = fit_update.unassign_market_command(
            500, "all", db_alias="aliasA", skip_confirm=True
        )

        assert result["deleted"] == 1
        assert self._aliases_holding_row(dbs) == set()
        assert dbs["aliasB"].pushes == 1

    def test_unassign_one_market_removes_row_from_every_db_its_flag_covers(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        fit_update, dbs = self._setup(
            tmp_path, monkeypatch, fake_db_factory,
            {"aliasA": "primary", "aliasB": "deployment", "aliasC": "primary"},
        )

        fit_update.unassign_market_command(
            500, "primary", db_alias="aliasA", skip_confirm=True
        )

        assert self._aliases_holding_row(dbs) == {"aliasB"}

    def test_unassign_removes_row_from_the_db_it_was_found_in(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """A row flagged ``primary`` but stored in the deployment database is
        found through the fallback lookup and must be deleted there."""
        fit_update, dbs = self._setup(
            tmp_path, monkeypatch, fake_db_factory, {"aliasB": "primary"}
        )

        fit_update.unassign_market_command(
            500, "primary", db_alias="aliasA", skip_confirm=True
        )

        assert self._aliases_holding_row(dbs) == set()


class TestDoctrineAddFitPush:
    """``doctrine_add_fit_command``'s Stage 3 loop (one transaction per
    target market alias) had no push at all before Task 11. DoctrineFit's
    real constructor does DB lookups against the fittings DB, so it is
    monkeypatched to a plain stand-in here to keep the fixture hermetic —
    Stage 3's provisioning itself (_provision_fit_in_market) is already
    covered by TestFittingsPush/TestDoctrinePush elsewhere in this file.
    """

    def _bare_dbs_factory(self, tmp_path, fake_db_factory, dbs):
        def factory(alias=None, market_context=None):
            key = alias or market_context.database_alias
            if key not in dbs:
                dbs[key] = fake_db_factory(tmp_path / f"{key}.db", alias=key)
            return dbs[key]
        return factory

    def _patch_common(self, monkeypatch, fit_update, dbs, tmp_path, fake_db_factory):
        factory = self._bare_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr(
            fit_update, "_configured_market_db_aliases",
            lambda *a, **k: ["aliasA", "aliasB"],
        )
        monkeypatch.setattr(fit_update, "get_doctrine_fits_from_market", lambda *a, **k: [])
        monkeypatch.setattr(
            fit_update, "get_available_doctrines",
            lambda: [{"id": 10, "name": "Test Doctrine"}],
        )
        monkeypatch.setattr(
            fit_update, "get_fit_info",
            lambda fid: {
                "fit_id": fid, "fit_name": "Test Fit", "ship_name": "Rifter",
                "ship_type_id": 587,
            },
        )
        monkeypatch.setattr(fit_update, "_lookup_fit_target", lambda *a, **k: None)
        monkeypatch.setattr(fit_update, "ensure_doctrine_link", lambda *a, **k: None)
        monkeypatch.setattr(fit_update, "_prepare_watchlist_for_fit", lambda *a, **k: None)

        class _FakeDoctrineFit:
            def __init__(self, doctrine_id, fit_id, target):
                self.doctrine_id = doctrine_id
                self.fit_id = fit_id
                self.target = target
                self.doctrine_name = "Test Doctrine"
                self.fit_name = "Test Fit"
                self.ship_type_id = 587
                self.ship_name = "Rifter"

            @classmethod
            def from_connections(cls, fconn, sconn, doctrine_id, fit_id, target):
                assert fconn is not None and sconn is not None
                return cls(doctrine_id, fit_id, target)

        monkeypatch.setattr(fit_update, "DoctrineFit", _FakeDoctrineFit)

    def test_pushes_each_touched_alias_once(self, tmp_path, monkeypatch, fake_db_factory):
        """Two target aliases plus fittings, one push each (sde is read-only)."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        self._patch_common(monkeypatch, fit_update, dbs, tmp_path, fake_db_factory)
        provision_conns = []

        def fake_provision(conn, p, market_flag, fittings_conn=None):
            provision_conns.append(fittings_conn)
            return False

        monkeypatch.setattr(fit_update, "_provision_fit_in_market", fake_provision)

        result = fit_update.doctrine_add_fit_command(
            doctrine_id=10, fit_ids=[1], target=100, market_flag="all",
            interactive=False, db_alias="aliasA",
        )

        assert result is True
        assert provision_conns and None not in provision_conns, (
            "provisioning must reuse the unit of work's fittings connection"
        )
        assert set(dbs) == {"fittings", "sde", "aliasA", "aliasB"}
        assert dbs["sde"].pushes == 0, "sde is read-only"
        assert dbs["fittings"].pushes == 1, {a: d.pushes for a, d in dbs.items()}
        assert dbs["aliasA"].pushes == 1, {a: d.pushes for a, d in dbs.items()}
        assert dbs["aliasB"].pushes == 1, {a: d.pushes for a, d in dbs.items()}

    def test_alias_whose_bucket_raised_is_not_pushed_and_command_fails(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """A raised bucket must not be pushed, and — per the fix for item 1
        — a doctrine_add_fit_command run with any failed bucket must return
        False even though the other alias's partial success still counts
        toward success_count under this command's pre-existing partial-
        success semantics."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        self._patch_common(monkeypatch, fit_update, dbs, tmp_path, fake_db_factory)

        calls: list[int] = []

        def fake_provision(conn, p, market_flag, fittings_conn=None):
            calls.append(p["fit_id"])
            if len(calls) == 2:
                # aliasA (first in the deterministic ["aliasA", "aliasB"]
                # order) succeeds; aliasB's bucket raises.
                raise ConnectionError("simulated turso outage")
            return False

        monkeypatch.setattr(fit_update, "_provision_fit_in_market", fake_provision)

        result = fit_update.doctrine_add_fit_command(
            doctrine_id=10, fit_ids=[1], target=100, market_flag="all",
            interactive=False, db_alias="aliasA",
        )

        assert result is False
        assert set(dbs) == {"fittings", "sde", "aliasA", "aliasB"}
        assert dbs["sde"].pushes == 0, "sde is read-only"
        assert dbs["fittings"].pushes == 1, "fittings link committed cleanly"
        assert dbs["aliasA"].pushes == 1, "the healthy alias must still be pushed"
        assert dbs["aliasB"].pushes == 0, "a bucket that raised must not be pushed"


class TestUpdateLeadShipPush:
    """``update_lead_ship_command``'s per-alias loop had no push at all
    before Task 11. Unlike ``_execute_market_plan``, its bucket-level
    exception handling has TWO except clauses — the specific DB-error tuple
    and a generic ``except Exception`` catch-all — both of which must add
    the alias to ``failed`` and both are exercised below.
    """

    def _bare_dbs_factory(self, tmp_path, fake_db_factory, dbs):
        def factory(alias=None, market_context=None):
            key = alias or market_context.database_alias
            if key not in dbs:
                dbs[key] = fake_db_factory(tmp_path / f"{key}.db", alias=key)
            return dbs[key]
        return factory

    def _patch_common(self, monkeypatch, fit_update, dbs, tmp_path, fake_db_factory):
        factory = self._bare_dbs_factory(tmp_path, fake_db_factory, dbs)
        monkeypatch.setattr(fit_update, "DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.cli_tools.push.DatabaseConfig", factory)
        monkeypatch.setattr(
            fit_update, "_configured_market_db_aliases",
            lambda *a, **k: ["aliasA", "aliasB"],
        )
        monkeypatch.setattr(
            fit_update, "get_available_doctrines",
            lambda: [{"id": 10, "name": "Test Doctrine"}],
        )
        monkeypatch.setattr(
            fit_update, "get_fit_info",
            lambda fid: {
                "fit_id": fid, "fit_name": "Test Fit", "ship_name": "Rifter",
                "ship_type_id": 587,
            },
        )
        monkeypatch.setattr("mkts_backend.cli_tools.fit_update.Confirm.ask", lambda *a, **k: True)

    def test_pushes_each_touched_alias_once(self, tmp_path, monkeypatch, fake_db_factory):
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        self._patch_common(monkeypatch, fit_update, dbs, tmp_path, fake_db_factory)
        monkeypatch.setattr(fit_update, "set_lead_ship", lambda *a, **k: None)

        result = fit_update.update_lead_ship_command(
            doctrine_id=10, fit_id=1, market_flag="all",
        )

        assert result is True
        assert set(dbs) == {"aliasA", "aliasB"}
        assert dbs["aliasA"].pushes == 1, {a: d.pushes for a, d in dbs.items()}
        assert dbs["aliasB"].pushes == 1, {a: d.pushes for a, d in dbs.items()}

    def test_alias_whose_bucket_raised_a_db_error_is_not_pushed(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        self._patch_common(monkeypatch, fit_update, dbs, tmp_path, fake_db_factory)

        calls: list[dict] = []

        def fake_set_lead_ship(conn, **kwargs):
            calls.append(kwargs)
            if len(calls) == 2:
                raise ConnectionError("simulated turso outage")

        monkeypatch.setattr(fit_update, "set_lead_ship", fake_set_lead_ship)

        result = fit_update.update_lead_ship_command(
            doctrine_id=10, fit_id=1, market_flag="all",
        )

        assert result is False
        assert dbs["aliasA"].pushes == 1, "the healthy alias must still be pushed"
        assert dbs["aliasB"].pushes == 0, "a bucket that raised must not be pushed"

    def test_alias_whose_bucket_raised_a_generic_exception_is_not_pushed(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """Covers the second (generic ``except Exception``) branch, which
        ``ConnectionError`` above does not exercise."""
        from mkts_backend.cli_tools import fit_update

        dbs = {}
        self._patch_common(monkeypatch, fit_update, dbs, tmp_path, fake_db_factory)

        calls: list[dict] = []

        def fake_set_lead_ship(conn, **kwargs):
            calls.append(kwargs)
            if len(calls) == 2:
                raise RuntimeError("unexpected error")

        monkeypatch.setattr(fit_update, "set_lead_ship", fake_set_lead_ship)

        result = fit_update.update_lead_ship_command(
            doctrine_id=10, fit_id=1, market_flag="all",
        )

        assert result is False
        assert dbs["aliasA"].pushes == 1, "the healthy alias must still be pushed"
        assert dbs["aliasB"].pushes == 0, "a bucket that raised must not be pushed"


class TestAssignMarketDispatcherPushGate:
    """The ``assign-market``/``unassign-market`` CLI dispatch branches in
    ``fit_manager.py`` must treat a push failure, a bucket failure, or a
    non-fatal step failure reported by ``_execute_market_plan`` (via
    ``assign_market_command``/``unassign_market_command``) as command
    failure — ``updated > 0`` alone is not enough, since a later bucket, its
    push, or an individual step within an otherwise-successful bucket can
    still have failed. Exercised here by mocking the command functions
    directly so the dispatcher's own boolean composition is what's under
    test, independent of the plan-execution internals covered by
    ``TestMultiAliasPush`` above.
    """

    def _base_result(self, **overrides):
        result = {
            "updated": 1, "deleted": 0, "skipped": 0, "step_failures": 0,
            "push_failed": False, "bucket_failures": 0,
        }
        result.update(overrides)
        return result

    def test_push_failure_fails_the_dispatched_command(self, monkeypatch):
        from mkts_backend.cli_tools import fit_update

        monkeypatch.setattr(
            fit_update, "assign_market_command",
            lambda *a, **k: self._base_result(push_failed=True),
        )
        assert handle_fit_manager(
            ["assign-market", "--fit-id=1", "--market=primary"], "primary",
        ) is False

    def test_bucket_failure_fails_the_dispatched_command(self, monkeypatch):
        from mkts_backend.cli_tools import fit_update

        monkeypatch.setattr(
            fit_update, "assign_market_command",
            lambda *a, **k: self._base_result(bucket_failures=1),
        )
        assert handle_fit_manager(
            ["assign-market", "--fit-id=1", "--market=primary"], "primary",
        ) is False

    def test_step_failures_fail_the_dispatched_assign_command(self, monkeypatch):
        """Controller ruling (item 3): a non-fatal per-step failure still
        pushes the alias (see TestMultiAliasPush's step-failure test), but
        the command result must be False, not just a printed warning."""
        from mkts_backend.cli_tools import fit_update

        monkeypatch.setattr(
            fit_update, "assign_market_command",
            lambda *a, **k: self._base_result(step_failures=1),
        )
        assert handle_fit_manager(
            ["assign-market", "--fit-id=1", "--market=primary"], "primary",
        ) is False

    def test_step_failures_fail_the_dispatched_unassign_command(self, monkeypatch):
        from mkts_backend.cli_tools import fit_update

        monkeypatch.setattr(
            fit_update, "unassign_market_command",
            lambda *a, **k: self._base_result(step_failures=1),
        )
        assert handle_fit_manager(
            ["unassign-market", "--fit-id=1", "--market=primary"], "primary",
        ) is False

    def test_clean_result_still_succeeds(self, monkeypatch):
        from mkts_backend.cli_tools import fit_update

        monkeypatch.setattr(
            fit_update, "assign_market_command",
            lambda *a, **k: self._base_result(),
        )
        assert handle_fit_manager(
            ["assign-market", "--fit-id=1", "--market=primary"], "primary",
        ) is True


# ---------------------------------------------------------------------------
# TestStructureAndBuildcostSeams (Task 12) — the last three writers flagged
# by the Task 7 audit table above: add_structure's remote_engine/engine
# double-write (the audit row for `add_structure` said "Not yet assigned a
# task brief... flagged gap, out of scope here" — this task closes it), the
# watchlist mirror's wrong-direction sync() pull, and init_buildcost_tables's
# missing push.
# ---------------------------------------------------------------------------

def _seed_buildcost_structures_schema(conn) -> None:
    """Minimal buildcost.db schema for add_structure's enrichment + upsert."""
    from mkts_backend.db.build_cost_models import BuildCostBase, Rig, Structure

    BuildCostBase.metadata.create_all(conn, tables=[Structure.__table__, Rig.__table__])
    conn.execute(text(
        "INSERT INTO rigs VALUES (37146, 'Standup M-Set Basic Medium Ship "
        "Manufacturing Material Efficiency I', 21729)"
    ))


class TestStructureAndBuildcostSeams:
    def test_add_structure_writes_once_and_pushes(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """upsert_structures used to run twice against the same replica —
        once via db.remote_engine, once via db.engine — which are identical
        under pyturso, so the row landed twice and push() never ran."""
        from mkts_backend.cli_tools import add_structure as mod

        db = fake_db_factory(tmp_path / "buildcost.db", alias="buildcost")
        with db.engine.begin() as conn:
            _seed_buildcost_structures_schema(conn)

        monkeypatch.setattr(mod, "DatabaseConfig", lambda *a, **k: db)
        monkeypatch.setattr(mod, "_ensure_buildcost_ready", lambda db: True)

        calls: list[object] = []
        real_upsert = mod.upsert_structures

        def spy_upsert(engine, rows):
            calls.append(engine)
            return real_upsert(engine, rows)

        monkeypatch.setattr(mod, "upsert_structures", spy_upsert)

        csv_path = tmp_path / "structures.csv"
        pd.DataFrame([{
            "structure_id": 1040000000001,
            "structure": "4-HWWF - Test Azbel",
            "system": "4-HWWF",
            "structure_type": "Azbel",
            "tax": 0.005,
            "rig_1": "Standup M-Set Basic Medium Ship Manufacturing Material Efficiency I",
            "rig_2": "", "rig_3": "",
            "system_id": 30000240,
            "region": "Vale of the Silent",
            "region_id": 10000003,
            "has_manufacturing_plant": True,
            "has_capital_shipyard": False,
            "has_supercapital_shipyard": False,
            "is_open": True,
        }]).to_csv(csv_path, index=False)

        result = mod.add_structure([f"--file={csv_path}", "--yes"])

        assert result is True
        assert len(calls) == 1, "upsert_structures must run exactly once"
        assert calls[0] is db.engine
        assert db.pushes == 1, "the surviving write must reach Turso via push()"
        with db.engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM structures WHERE structure_id = 1040000000001")
            ).scalar() == 1

    def test_mirror_does_not_pull_after_writing(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """add_watchlist.py:136 called sync() — a pull — where a push was
        meant; the pull overwrote freshly pushed local state. Assert BOTH
        pulls==0 and syncs==0: FakeDatabaseConfig.sync() increments `syncs`,
        not `pulls`, so asserting pulls alone can't fail before the fix."""
        add_watchlist = _import_add_watchlist_module()

        buildcost_db = fake_db_factory(tmp_path / "buildcost.db", alias="buildcost")
        with buildcost_db.engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE build_watchlist (type_id INTEGER PRIMARY KEY, "
                "type_name TEXT, group_name TEXT, category_id INTEGER, "
                "added_at TEXT, last_seen_at TEXT)"
            ))

        sde_db = fake_db_factory(tmp_path / "sde.db", alias="sde")
        with sde_db.engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE sdetypes (typeID INTEGER PRIMARY KEY, typeName TEXT, "
                "groupID INTEGER, groupName TEXT, categoryID INTEGER, categoryName TEXT)"
            ))
            conn.execute(text(
                "INSERT INTO sdetypes VALUES (34, 'Tritanium', 18, 'Mineral', 4, 'Material')"
            ))

        dbs = {"buildcost": buildcost_db, "sde": sde_db}

        def factory(alias=None, market_context=None):
            return dbs[alias]

        # _mirror_to_build_watchlist does a LOCAL `from
        # mkts_backend.config.db_config import DatabaseConfig` inside its own
        # try block, shadowing add_watchlist's module-level import — patching
        # add_watchlist.DatabaseConfig would not reach it.
        monkeypatch.setattr("mkts_backend.config.db_config.DatabaseConfig", factory)
        monkeypatch.setattr(
            "mkts_backend.builder_costs.watchlist_sync.filter_buildable",
            lambda type_ids, engine: set(type_ids),
        )

        add_watchlist._mirror_to_build_watchlist([34])

        assert buildcost_db.pulls == 0, "sync() pulls, undoing the push the writer just did"
        assert buildcost_db.syncs == 0, "no pull-direction call belongs after a successful mirror write"
        assert buildcost_db.pushes == 1, "upsert_build_watchlist's own push must still run"
        with buildcost_db.engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM build_watchlist WHERE type_id = 34")
            ).scalar() == 1

    def test_mirror_failure_does_not_fail_the_market_write(
        self, tmp_path, monkeypatch, fake_db_factory, capsys
    ):
        """buildcost is optional: a broken mirror must not fail the command
        whose market-side write already succeeded."""
        add_watchlist = _import_add_watchlist_module()

        market_db = fake_db_factory(tmp_path / "market.db", alias="wcmktnewkeeptest")
        with market_db.engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE watchlist (type_id INTEGER PRIMARY KEY, "
                "type_name TEXT, group_id INTEGER, group_name TEXT, "
                "category_id INTEGER, category_name TEXT)"
            ))
        def factory(alias=None, *a, **k):
            if alias == "buildcost":
                raise RuntimeError("buildcost unreachable")
            return market_db

        # Exercise the real _mirror_to_build_watchlist (not stubbed out, as
        # in TestWatchlistPush above) so its own try/except is what's tested.
        monkeypatch.setattr("mkts_backend.config.db_config.DatabaseConfig", factory)
        monkeypatch.setattr("mkts_backend.utils.db_utils.DatabaseConfig", factory)
        monkeypatch.setattr(
            "mkts_backend.utils.db_utils.get_type_info",
            lambda type_ids: _fake_type_info(),
        )

        result = add_watchlist.add_watchlist(["--type-id=34"], market_alias="primary")

        assert result is True, "buildcost mirror failure must not fail the market write"
        captured = capsys.readouterr()
        assert "build_watchlist mirror failed" in captured.out
        with market_db.engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM watchlist WHERE type_id = 34")
            ).scalar() == 1

    def test_init_buildcost_tables_pushes_schema(self, tmp_path, fake_db_factory):
        from mkts_backend.builder_costs import repository

        db = fake_db_factory(tmp_path / "buildcost.db", alias="buildcost")
        repository.init_buildcost_tables(db)

        assert db.pushes == 1
        with db.engine.connect() as conn:
            tables = {
                row[0] for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                ).fetchall()
            }
        assert {"build_watchlist", "builder_costs", "updatelog"} <= tables

    def test_existing_buildcost_schema_does_not_push(self, tmp_path, fake_db_factory):
        from mkts_backend.builder_costs import repository

        db = fake_db_factory(tmp_path / "buildcost.db", alias="buildcost")
        repository.init_buildcost_tables(db)
        assert db.pushes == 1
        db.pushes = 0

        repository.init_buildcost_tables(db)

        assert db.pushes == 0, "a no-op schema init (nothing missing) must not push"


# ---------------------------------------------------------------------------
# TestSeedNewMarketPush (Task 12b) — scripts/seed_new_market.py was outside
# every Phase-4 task's file list. Under pyturso `dest.remote_engine` IS
# `dest.engine` (the local replica), so every write `seed_table()` made
# stayed in the local CDC queue and never reached Turso.
# ---------------------------------------------------------------------------

def _load_seed_new_market_module():
    """Load scripts/seed_new_market.py as a module without scripts being a
    package."""
    src = Path(__file__).resolve().parent.parent / "scripts" / "seed_new_market.py"
    spec = importlib.util.spec_from_file_location("seed_new_market", src)
    module = importlib.util.module_from_spec(spec)
    sys.modules["seed_new_market"] = module
    spec.loader.exec_module(module)
    return module


def _seed_watchlist_schema(engine) -> None:
    from mkts_backend.db.models import Base, Watchlist
    Base.metadata.create_all(engine, tables=[Watchlist.__table__])


def _seed_ship_targets_schema(engine) -> None:
    from mkts_backend.db.models import Base, ShipTargets
    Base.metadata.create_all(engine, tables=[ShipTargets.__table__])


_INSERT_WATCHLIST_ROW = text(
    "INSERT INTO watchlist (type_id, group_id, type_name, group_name, "
    "category_id, category_name) VALUES (:type_id, :group_id, :type_name, "
    ":group_name, :category_id, :category_name)"
)

_INSERT_SHIP_TARGETS_ROW = text(
    "INSERT INTO ship_targets (fit_id, fit_name, ship_id, ship_name, "
    "ship_target, created_at) VALUES (:fit_id, :fit_name, :ship_id, "
    ":ship_name, :ship_target, :created_at)"
)


class TestSeedNewMarketPush:
    """Drives the real ``main()`` against real SQLite files standing in for
    the source and destination markets, with ``DatabaseConfig`` swapped for
    the ``fake_db_factory`` fixture's push-counting stand-in — the same
    pattern ``TestStructureAndBuildcostSeams`` above uses for add_structure.
    """

    def _run(self, module, monkeypatch, tmp_path, argv, dbs):
        monkeypatch.setattr(module, "DatabaseConfig", lambda alias=None, market_context=None: dbs[alias])
        # Redirect the CSV backup dir so a test that happens to hit a
        # non-empty destination table doesn't write into the real repo tree.
        monkeypatch.setattr(module, "BACKUP_DIR", tmp_path / "migration_backups")
        monkeypatch.setattr(sys, "argv", ["seed_new_market.py", *argv])
        return module.main()

    def test_apply_run_pushes_destination_once(self, tmp_path, monkeypatch, fake_db_factory):
        module = _load_seed_new_market_module()

        src = fake_db_factory(tmp_path / "src.db", alias="src")
        dest = fake_db_factory(tmp_path / "dest.db", alias="dest")
        _seed_watchlist_schema(src.engine)
        _seed_ship_targets_schema(src.engine)
        with src.engine.begin() as conn:
            conn.execute(_INSERT_WATCHLIST_ROW, {
                "type_id": 34, "group_id": 18, "type_name": "Tritanium",
                "group_name": "Mineral", "category_id": 4, "category_name": "Material",
            })
            conn.execute(_INSERT_SHIP_TARGETS_ROW, {
                "fit_id": 1, "fit_name": "Test Fit", "ship_id": 24698,
                "ship_name": "Drake", "ship_target": 20,
                "created_at": "2026-01-01T00:00:00",
            })

        # TWO tables, deliberately: with one table `pushes == 1` holds whether
        # the push is once-per-run or once-per-table, so the test could not
        # detect the push being moved back inside the per-table loop.
        rc = self._run(
            module, monkeypatch, tmp_path,
            ["--source=src", "--dest=dest", "--only=watchlist",
             "--only=ship_targets", "--apply"],
            {"src": src, "dest": dest},
        )

        assert rc == 0
        assert dest.pushes == 1, (
            "the destination write must reach Turso via exactly one push() for "
            "the whole run, not one per seeded table"
        )
        with dest.engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM watchlist WHERE type_id = 34")
            ).scalar() == 1
            assert conn.execute(
                text("SELECT count(*) FROM ship_targets WHERE fit_id = 1")
            ).scalar() == 1

    def test_dry_run_does_not_push(self, tmp_path, monkeypatch, fake_db_factory):
        module = _load_seed_new_market_module()

        src = fake_db_factory(tmp_path / "src.db", alias="src")
        dest = fake_db_factory(tmp_path / "dest.db", alias="dest")
        _seed_watchlist_schema(src.engine)
        with src.engine.begin() as conn:
            conn.execute(_INSERT_WATCHLIST_ROW, {
                "type_id": 34, "group_id": 18, "type_name": "Tritanium",
                "group_name": "Mineral", "category_id": 4, "category_name": "Material",
            })

        rc = self._run(
            module, monkeypatch, tmp_path,
            ["--source=src", "--dest=dest", "--only=watchlist"],  # no --apply
            {"src": src, "dest": dest},
        )

        assert rc == 0
        assert dest.pushes == 0, "a dry run must never push"

    def test_partial_failure_still_pushes_and_exits_nonzero(
        self, tmp_path, monkeypatch, fake_db_factory
    ):
        """watchlist commits a real row; ship_targets fails with a genuine
        SQL error (the destination's pre-existing ship_targets table is
        missing the `created_at` column). Task 11's step-failure ruling:
        committed partial work is local truth and the queue converges, so
        the command still pushes what committed — but it must still fail."""
        module = _load_seed_new_market_module()

        src = fake_db_factory(tmp_path / "src.db", alias="src")
        dest = fake_db_factory(tmp_path / "dest.db", alias="dest")

        _seed_watchlist_schema(src.engine)
        with src.engine.begin() as conn:
            conn.execute(_INSERT_WATCHLIST_ROW, {
                "type_id": 34, "group_id": 18, "type_name": "Tritanium",
                "group_name": "Mineral", "category_id": 4, "category_name": "Material",
            })

        _seed_ship_targets_schema(src.engine)
        with src.engine.begin() as conn:
            conn.execute(_INSERT_SHIP_TARGETS_ROW, {
                "fit_id": 1, "fit_name": "Test Fit", "ship_id": 1,
                "ship_name": "Test Ship", "ship_target": 5,
                "created_at": "2026-01-01T00:00:00",
            })

        # Pre-create a real destination ship_targets table with a schema
        # that's missing `created_at`. create_all's checkfirst leaves an
        # existing table alone, so this survives into the run, and the
        # INSERT genuinely fails against real SQL rather than a mock.
        with dest.engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE ship_targets (fit_id INTEGER PRIMARY KEY, "
                "fit_name TEXT, ship_id INTEGER, ship_name TEXT, "
                "ship_target INTEGER)"
            ))

        rc = self._run(
            module, monkeypatch, tmp_path,
            ["--source=src", "--dest=dest", "--only=watchlist",
             "--only=ship_targets", "--apply"],
            {"src": src, "dest": dest},
        )

        assert rc == 1, "a run with a failed table must return non-zero"
        assert dest.pushes == 1, "watchlist's committed write must still reach Turso"
        with dest.engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM watchlist WHERE type_id = 34")
            ).scalar() == 1
            assert conn.execute(
                text("SELECT count(*) FROM ship_targets")
            ).scalar() == 0, "the failed table's transaction must have rolled back"

    def test_every_table_refused_does_not_push(self, tmp_path, monkeypatch, fake_db_factory):
        """Source empty, destination already populated, for every requested
        table: the wrong-source safety guard refuses each one, nothing is
        written, so push must not run even though --apply was set."""
        module = _load_seed_new_market_module()

        src = fake_db_factory(tmp_path / "src.db", alias="src")
        dest = fake_db_factory(tmp_path / "dest.db", alias="dest")

        _seed_watchlist_schema(src.engine)      # empty
        _seed_ship_targets_schema(src.engine)   # empty

        _seed_watchlist_schema(dest.engine)
        _seed_ship_targets_schema(dest.engine)
        with dest.engine.begin() as conn:
            conn.execute(_INSERT_WATCHLIST_ROW, {
                "type_id": 99, "group_id": 18, "type_name": "Existing",
                "group_name": "Mineral", "category_id": 4, "category_name": "Material",
            })
            conn.execute(_INSERT_SHIP_TARGETS_ROW, {
                "fit_id": 1, "fit_name": "Existing Fit", "ship_id": 1,
                "ship_name": "Existing Ship", "ship_target": 3,
                "created_at": "2026-01-01T00:00:00",
            })

        rc = self._run(
            module, monkeypatch, tmp_path,
            ["--source=src", "--dest=dest", "--only=watchlist",
             "--only=ship_targets", "--apply"],
            {"src": src, "dest": dest},
        )

        assert rc == 1, "every table refused must still fail the command"
        assert dest.pushes == 0, "nothing was written, so nothing may push"
        with dest.engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM watchlist")).scalar() == 1
            assert conn.execute(text("SELECT count(*) FROM ship_targets")).scalar() == 1

    def test_unknown_only_table_returns_error_and_never_touches_a_db(self, monkeypatch):
        """--only naming no real table is rejected before DatabaseConfig is
        even constructed, so leaving DatabaseConfig unpatched here is itself
        the assertion that nothing was written or pushed."""
        module = _load_seed_new_market_module()
        monkeypatch.setattr(sys, "argv", [
            "seed_new_market.py", "--source=src", "--dest=dest",
            "--only=not_a_real_table", "--apply",
        ])

        rc = module.main()

        assert rc == 2

    def test_push_failure_fails_the_command(self, tmp_path, monkeypatch, fake_db_factory, capsys):
        module = _load_seed_new_market_module()

        src = fake_db_factory(tmp_path / "src.db", alias="src")
        dest = fake_db_factory(tmp_path / "dest.db", alias="dest")
        _seed_watchlist_schema(src.engine)
        with src.engine.begin() as conn:
            conn.execute(_INSERT_WATCHLIST_ROW, {
                "type_id": 34, "group_id": 18, "type_name": "Tritanium",
                "group_name": "Mineral", "category_id": 4, "category_name": "Material",
            })

        def boom():
            raise RuntimeError("turso unreachable")
        dest.push = boom

        rc = self._run(
            module, monkeypatch, tmp_path,
            ["--source=src", "--dest=dest", "--only=watchlist", "--apply"],
            {"src": src, "dest": dest},
        )

        assert rc == 1, "a push failure must fail the command"
        captured = capsys.readouterr()
        assert "PUSH FAILED" in captured.out, (
            "push() must actually have been called and raised for this test to be meaningful"
        )
        # The local write already committed before the push that reports failure.
        with dest.engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM watchlist WHERE type_id = 34")
            ).scalar() == 1

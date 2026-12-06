"""Tests for ``fitcheck module --list-all``."""
import csv
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import text

from mkts_backend.cli_tools import fit_check_module


def _seed(db):
    with db.engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE doctrines (fit_id INT, type_id INT, type_name TEXT, "
            "category_id INT, fit_qty INT, total_stock INT)"
        ))
        conn.execute(text("CREATE TABLE ship_targets (fit_id INT, ship_target INT)"))
        conn.execute(text("INSERT INTO ship_targets VALUES (1, 10), (2, 10)"))
        conn.execute(text(
            "INSERT INTO doctrines VALUES "
            # Shared module: fits need 20 and 30 from one pool of 25.
            "(1, 100, 'Shared Module', 7, 2, 25), (2, 100, 'Shared Module', 7, 3, 25), "
            # Covered by an equivalent module's stock.
            "(1, 200, 'Faction Module', 7, 1, 4), "
            # Fully stocked.
            "(2, 300, 'Stocked Module', 7, 1, 50)"
        ))


def _run(db, equivs):
    ctx = SimpleNamespace(database_alias="test", name="Test")
    with patch.object(fit_check_module, "DatabaseConfig", return_value=db), \
         patch("mkts_backend.cli_tools.fit_check.get_equiv_stock", return_value=equivs):
        return fit_check_module._query_low_stock_modules(ctx)


def test_shortfall_is_largest_single_fit_deficit(tmp_path, fake_db_factory):
    db = fake_db_factory(tmp_path / "mkt.db")
    _seed(db)
    result = _run(db, {})
    assert result == [
        {"type_id": 200, "type_name": "Faction Module", "category_id": 7,
         "target": 10, "in_market": 4, "needed": 6},
        {"type_id": 100, "type_name": "Shared Module", "category_id": 7,
         "target": 30, "in_market": 25, "needed": 5},
    ]


def test_equivalent_stock_reduces_shortfall(tmp_path, fake_db_factory):
    db = fake_db_factory(tmp_path / "mkt.db")
    _seed(db)
    result = _run(db, {200: [{"type_id": 201, "type_name": "Alt", "stock": 6}]})
    assert result == [
        {"type_id": 100, "type_name": "Shared Module", "category_id": 7,
         "target": 30, "in_market": 25, "needed": 5},
    ]


def test_list_all_expands_all_markets():
    with patch.object(fit_check_module, "MarketContext") as mc, \
         patch.object(fit_check_module, "_query_low_stock_modules", return_value=[]) as q:
        assert fit_check_module.list_low_stock_command("all")
    called = [c.args[0] for c in mc.from_settings.call_args_list]
    assert "all" not in called
    assert called == fit_check_module.expand_market_alias("all")
    assert q.call_count == len(called)


def _item(type_name, category_id, needed, type_id=1):
    return {"type_id": type_id, "type_name": type_name,
            "category_id": category_id, "needed": needed}


def test_markdown_groups_by_category():
    items = [
        _item("Deimos", 6, 82),
        _item("Hurricane Fleet Issue", 6, 47),
        _item("Hail L", 8, 12000),
        _item("Damage Control II", 7, 5),
        _item("Nanite Repair Paste", 17, 3),
        _item("Unknown", None, 1),
    ]
    md = fit_check_module.format_low_stock_markdown(
        "4-HWWF - WinterCo. Central Station", items)
    assert md == (
        "# 4-HWWF - WinterCo. Central Station\n"
        "\n## Ship\n- Deimos - 82\n- Hurricane Fleet Issue - 47\n"
        "\n## Module\n- Damage Control II - 5\n"
        "\n## Charge\n- Hail L - 12,000\n"
        "\n## Other\n- Nanite Repair Paste - 3\n- Unknown - 1"
    )


def test_markdown_empty_market():
    md = fit_check_module.format_low_stock_markdown("Test", [])
    assert md == "# Test\n\nNo items needed."


def test_csv_export(tmp_path):
    path = fit_check_module.write_low_stock_csv(
        str(tmp_path / "out.csv"), [_item("Deimos", 6, 82, type_id=12023)])
    with open(path, newline="") as f:
        assert list(csv.reader(f)) == [
            ["type_id", "type_name", "category", "needed"],
            ["12023", "Deimos", "Ship", "82"],
        ]


def test_handle_module_passes_output_format():
    with patch.object(fit_check_module, "list_low_stock_command") as cmd:
        fit_check_module.handle_module(["--list-all", "--output=markdown"])
        cmd.assert_called_once_with("primary", "markdown", "all")
        cmd.reset_mock()
        fit_check_module.handle_module(["--list-all"])
        cmd.assert_called_once_with("primary", "multibuy", "all")
        cmd.reset_mock()
        fit_check_module.handle_module(["--list-all=build"])
        cmd.assert_called_once_with("primary", "multibuy", "build")
        cmd.reset_mock()
        fit_check_module.handle_module(["--list-all=Import", "--output=csv"])
        cmd.assert_called_once_with("primary", "csv", "import")


def test_handle_module_rejects_bad_output():
    with patch.object(fit_check_module, "list_low_stock_command") as cmd:
        fit_check_module.handle_module(["--list-all", "--output=pdf"])
        fit_check_module.handle_module(["--id=11269", "--output=markdown"])
        fit_check_module.handle_module(["--list-all=buy"])
    cmd.assert_not_called()


def _seed_sde(db):
    with db.engine.begin() as conn:
        conn.execute(text("CREATE TABLE sdetypes (typeID INT, is_buildable INT)"))
        conn.execute(text("INSERT INTO sdetypes VALUES (1, 1), (2, 0), (3, NULL)"))


def test_filter_by_source(tmp_path, fake_db_factory):
    db = fake_db_factory(tmp_path / "sde.db")
    _seed_sde(db)
    # type_id 4 is missing from the SDE, so it counts as import.
    items = [_item(f"T{i}", 7, 1, type_id=i) for i in (1, 2, 3, 4)]
    with patch.object(fit_check_module, "DatabaseConfig", return_value=db):
        build = fit_check_module._filter_by_source(items, "build")
        imported = fit_check_module._filter_by_source(items, "import")
    assert [i["type_id"] for i in build] == [1]
    assert [i["type_id"] for i in imported] == [2, 3, 4]
    assert fit_check_module._filter_by_source(items, "all") is items


def test_csv_filename_names_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with patch.object(fit_check_module, "MarketContext") as mc, \
         patch.object(fit_check_module, "_query_low_stock_modules", return_value=[]), \
         patch.object(fit_check_module, "_filter_by_source", return_value=[]) as f:
        mc.from_settings.return_value.name = "Test"
        assert fit_check_module.list_low_stock_command("primary", "csv", "build")
    f.assert_called_once_with([], "build")
    assert (tmp_path / "primary_low_stock_build.csv").exists()


def test_update_stock_sheets_writes_low_stock_and_all():
    ctx = SimpleNamespace(gsheets_worksheets={
        "low_stock": "deployment_low_stock", "all": "deployment_all",
    })
    items = [
        {"type_id": 100, "type_name": "Shared Module", "category_id": 7,
         "target": 30, "in_market": 25, "needed": 5},
        {"type_id": 300, "type_name": "Stocked Module", "category_id": 7,
         "target": 10, "in_market": 50, "needed": 0},
    ]
    with patch.object(fit_check_module, "_query_module_stock", return_value=items), \
         patch("mkts_backend.config.gsheets_config.GoogleSheetConfig") as gsc:
        gsc.return_value.update_sheet.return_value = True
        assert fit_check_module.update_stock_sheets(ctx)
    writes = {c.kwargs["sheet_name"]: c.args[0]
              for c in gsc.return_value.update_sheet.call_args_list}

    low = writes["deployment_low_stock"]
    assert list(low.columns) == [
        "type_id", "type_name", "category", "needed", "in_market", "last_update",
    ]
    assert low["type_name"].tolist() == ["Shared Module"]

    all_items = writes["deployment_all"]
    assert list(all_items.columns) == [
        "type_id", "type_name", "category", "target", "in_market",
        "stock_level", "stock_pct", "last_update",
    ]
    assert all_items[["type_name", "target", "in_market", "stock_level", "stock_pct"]] \
        .values.tolist() == [
            ["Shared Module", 30, 25, -5, "83%"],
            ["Stocked Module", 10, 50, 40, "500%"],
        ]


def test_query_module_stock_includes_stocked_items(tmp_path, fake_db_factory):
    db = fake_db_factory(tmp_path / "mkt.db")
    _seed(db)
    ctx = SimpleNamespace(database_alias="test", name="Test")
    with patch.object(fit_check_module, "DatabaseConfig", return_value=db), \
         patch("mkts_backend.cli_tools.fit_check.get_equiv_stock", return_value={}):
        result = fit_check_module._query_module_stock(ctx)
    assert {r["type_name"]: r["needed"] for r in result} == {
        "Faction Module": 6, "Shared Module": 5, "Stocked Module": 0,
    }


def _sheets_calls(alias, **settings):
    from mkts_backend import cli
    cfg = SimpleNamespace(**{"gsheets_enabled": True, "environment": "production",
                             "gsheets_deployment_enabled": True, **settings})
    with patch.object(cli, "SettingsService", return_value=cfg), \
         patch.object(cli, "google_sheets_update_workflow") as primary, \
         patch.object(fit_check_module, "update_stock_sheets", return_value=True) as low:
        cli.update_google_sheets(SimpleNamespace(alias=alias))
    return primary.called, low.called


def test_deployment_leg_writes_low_stock_sheet():
    assert _sheets_calls("deployment") == (False, True)
    assert _sheets_calls("primary") == (True, False)
    assert _sheets_calls("market3") == (False, False)


def test_deployment_sheet_respects_switches():
    assert _sheets_calls("deployment", gsheets_deployment_enabled=False) == (False, False)
    assert _sheets_calls("deployment", gsheets_enabled=False) == (False, False)
    assert _sheets_calls("deployment", environment="development") == (False, False)


def test_update_stock_sheets_sorts_by_category_then_name():
    ctx = SimpleNamespace(gsheets_worksheets={})
    items = [
        {"type_id": i, "type_name": name, "category_id": cat,
         "target": 10, "in_market": 0, "needed": 10}
        for i, (name, cat) in enumerate([
            ("b module", 7), ("Scourge", 8), ("A Module", 7), ("Zealot", 6), ("Odd", 99),
        ])
    ]
    with patch.object(fit_check_module, "_query_module_stock", return_value=items), \
         patch("mkts_backend.config.gsheets_config.GoogleSheetConfig") as gsc:
        fit_check_module.update_stock_sheets(ctx)
    expected = ["Zealot", "A Module", "b module", "Scourge", "Odd"]
    for call in gsc.return_value.update_sheet.call_args_list:
        assert call.args[0]["type_name"].tolist() == expected

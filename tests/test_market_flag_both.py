"""``both`` is the stored market_flag for "every market"; the frontend does not read ``all``."""

from __future__ import annotations

from mkts_backend.cli_tools import fit_update
from mkts_backend.utils.doctrine_update import normalize_market_flag


def _row(flag: str) -> dict:
    return {
        "doctrine_id": 10, "fit_id": 1, "market_flag": flag,
        "doctrine_name": "D", "fit_name": "F", "ship_name": "Rifter",
        "ship_type_id": 587, "target": 10,
    }


def test_normalize_market_flag_maps_all_to_both():
    assert normalize_market_flag("all") == "both"
    assert normalize_market_flag("both") == "both"
    assert normalize_market_flag("primary") == "primary"
    assert normalize_market_flag("deployment") == "deployment"


def test_assign_all_to_a_both_row_is_a_skip():
    plan = fit_update._plan_market_action(_row("both"), "all", mode="assign")
    assert plan["action"] == "skip"
    assert plan["new_flag"] == "both"


def test_assign_all_plans_both_as_new_flag():
    plan = fit_update._plan_market_action(_row("primary"), "all", mode="assign")
    assert plan["action"] == "update"
    assert plan["new_flag"] == "both"
    assert "'both'" in plan["reason"]
    assert "'all'" not in plan["reason"]


def test_unassign_skip_writes_nothing(tmp_path, monkeypatch, fake_db_factory):
    """A fit not on the unassigned market is left alone, not provisioned elsewhere."""
    calls = []
    db = fake_db_factory(tmp_path / "aliasA.db", alias="aliasA")
    monkeypatch.setattr(fit_update, "DatabaseConfig", lambda *a, **k: db)
    monkeypatch.setattr(
        fit_update, "_configured_market_db_aliases", lambda market_flag=None: ["aliasA"]
    )
    monkeypatch.setattr(fit_update, "_flag_to_aliases", lambda flag: {"aliasA"})
    monkeypatch.setattr(
        fit_update, "_apply_step", lambda *a, **k: calls.append(a[1]) or True
    )

    plan = fit_update._plan_market_action(_row("primary"), "deployment", mode="unassign")
    assert plan["action"] == "skip"

    result = fit_update._execute_market_plan([plan], db_alias="aliasA")

    assert calls == []
    assert result["skipped"] == 1
    assert result["updated"] == 0
    assert db.pushes == 0

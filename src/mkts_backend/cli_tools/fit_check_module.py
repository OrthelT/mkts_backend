"""``fit-check module`` subcommand.

Resolves a module by ID or name and shows which doctrine fits use it,
along with per-market stock counts. Extracted from ``fit_check.py`` for
clarity — this feature has no shared helpers with the main fit-status
display.
"""

import csv
from pathlib import Path
from typing import Dict, List, Optional

from sqlalchemy import bindparam, text

from mkts_backend.cli_tools.arg_utils import ArgError, ParsedArgs
from mkts_backend.cli_tools.market_args import expand_market_alias, parse_market_args
from mkts_backend.cli_tools.rich_display import (
    console,
    create_module_usage_table,
    print_markdown_export,
)
from mkts_backend.config import DatabaseConfig
from mkts_backend.config.market_context import MarketContext


def _resolve_module_identity(
    type_id: Optional[int] = None,
    type_name: Optional[str] = None,
) -> tuple[int, str]:
    """Resolve a module to ``(type_id, type_name)`` via SDE."""
    sde_db = DatabaseConfig("sde")

    if type_id is not None:
        with sde_db.engine.connect() as conn:
            query = text("SELECT typeName FROM sdetypes WHERE typeID = :type_id")
            result = conn.execute(query, {"type_id": type_id}).fetchone()
            if result:
                return type_id, result[0]
            raise ValueError(f"No item found with typeID={type_id}")

    if type_name is not None:
        with sde_db.engine.connect() as conn:
            query = text("SELECT typeID, typeName FROM sdetypes WHERE typeName = :name")
            result = conn.execute(query, {"name": type_name}).fetchone()
            if result:
                return result[0], result[1]

            query = text(
                "SELECT typeID, typeName FROM sdetypes "
                "WHERE typeName LIKE :pattern ORDER BY typeName LIMIT 10"
            )
            rows = conn.execute(query, {"pattern": f"%{type_name}%"}).fetchall()
            if len(rows) == 1:
                return rows[0][0], rows[0][1]
            if len(rows) > 1:
                names = "\n  ".join(f"{r[0]}: {r[1]}" for r in rows)
                raise ValueError(f"Ambiguous name '{type_name}'. Matches:\n  {names}")
            raise ValueError(f"No item found matching '{type_name}'")

    raise ValueError("Either --id or --name is required")


def _query_module_usage(
    type_id: int,
    market_ctx: Optional[MarketContext] = None,
) -> List[Dict]:
    """Return per-fit usage and market stock for the given module."""
    db_alias = market_ctx.database_alias if market_ctx else "wcmkt"
    db = DatabaseConfig(db_alias)

    results = []
    with db.engine.connect() as conn:
        query = text("""
            SELECT
                d.fit_id,
                df.fit_name,
                df.ship_name,
                df.doctrine_name,
                d.fit_qty,
                df.target,
                d.total_stock,
                d.fits_on_mkt,
                d.price
            FROM doctrines d
            JOIN doctrine_fits df ON d.fit_id = df.fit_id
            WHERE d.type_id = :type_id
            ORDER BY df.doctrine_name, df.fit_name
        """)
        rows = conn.execute(query, {"type_id": type_id}).fetchall()

        for row in rows:
            fits = row.fits_on_mkt or 0
            target = row.target or 0
            fit_qty = row.fit_qty or 1
            qty_needed = (
                max(0, int((target - fits) * fit_qty)) if fits < target else 0
            )

            results.append({
                "fit_id": row.fit_id,
                "fit_name": row.fit_name,
                "ship_name": row.ship_name,
                "doctrine_name": row.doctrine_name,
                "fit_qty": fit_qty,
                "target": target,
                "total_stock": row.total_stock or 0,
                "fits_on_mkt": fits,
                "qty_needed": qty_needed,
                "price": row.price,
            })

    return results

def _query_module_stock(market_ctx: MarketContext) -> List[Dict]:
    """Return every targeted doctrine item with its target, stock, and shortfall.

    ``target`` is the largest single-fit requirement,
    ``MAX(ship_target * fit_qty)``, not the combined need of all fits.
    ``in_market`` includes equivalent modules, matching ``fitcheck needed``.
    ``needed`` is ``target - in_market``, floored at 0.
    """
    # Lazy import — see fit_check_needed._query_needed_data.
    from mkts_backend.cli_tools.fit_check import get_equiv_stock

    db = DatabaseConfig(market_ctx.database_alias)
    with db.engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT
                d.type_id,
                d.type_name,
                MAX(d.category_id) AS category_id,
                MAX(t.ship_target * d.fit_qty) AS target,
                MAX(d.total_stock) AS total_stock
            FROM doctrines AS d
            JOIN ship_targets AS t ON d.fit_id = t.fit_id
            GROUP BY d.type_id, d.type_name
        """)).fetchall()

    equiv_stock = get_equiv_stock([row.type_id for row in rows], market_ctx)

    results = []
    for row in rows:
        stock = (row.total_stock or 0) + sum(
            e["stock"] for e in equiv_stock.get(row.type_id, [])
        )
        results.append({
            "type_id": row.type_id,
            "type_name": row.type_name,
            "category_id": row.category_id,
            "target": int(row.target),
            "in_market": int(stock),
            "needed": max(int(row.target - stock), 0),
        })

    return sorted(results, key=lambda r: r["type_name"])


def _query_low_stock_modules(market_ctx: MarketContext) -> List[Dict]:
    """Return the items from ``_query_module_stock`` that are below target."""
    return [item for item in _query_module_stock(market_ctx) if item["needed"] > 0]


LIST_ALL_OUTPUTS = ("multibuy", "markdown", "csv")

# ``--list-all=<source>``: "build" keeps items with sdetypes.is_buildable = 1;
# "import" keeps the rest (is_buildable 0, NULL, or missing from the SDE).
LIST_ALL_SOURCES = ("all", "build", "import")


def _filter_by_source(items: List[Dict], source: str) -> List[Dict]:
    """Keep the items that match *source* by ``sdetypes.is_buildable``."""
    if source == "all" or not items:
        return items
    with DatabaseConfig("sde").engine.connect() as conn:
        buildable = {
            row[0] for row in conn.execute(
                text(
                    "SELECT typeID FROM sdetypes "
                    "WHERE is_buildable = 1 AND typeID IN :ids"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": [item["type_id"] for item in items]},
            )
        }
    want_buildable = source == "build"
    return [i for i in items if (i["type_id"] in buildable) == want_buildable]

# SDE category IDs shown as their own markdown section; others go under "Other".
CATEGORY_HEADINGS = {6: "Ship", 7: "Module", 8: "Charge"}


def _category_heading(category_id: Optional[int]) -> str:
    return CATEGORY_HEADINGS.get(category_id, "Other")


def format_low_stock_markdown(market_name: str, items: List[Dict]) -> str:
    """Format low-stock items as Discord markdown, grouped by category."""
    groups: Dict[str, List[Dict]] = {
        heading: [] for heading in (*CATEGORY_HEADINGS.values(), "Other")
    }
    for item in items:
        groups[_category_heading(item["category_id"])].append(item)

    lines = [f"# {market_name}"]
    for heading, group in groups.items():
        if group:
            lines += ["", f"## {heading}"]
            lines += [f"- {item['type_name']} - {item['needed']:,}" for item in group]
    if not items:
        lines += ["", "No items needed."]
    return "\n".join(lines)


def write_low_stock_csv(file_path: str, items: List[Dict]) -> str:
    """Write low-stock items to a CSV file and return its absolute path."""
    path = Path(file_path)
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["type_id", "type_name", "category", "needed"])
        for item in items:
            writer.writerow([
                item["type_id"],
                item["type_name"],
                _category_heading(item["category_id"]),
                item["needed"],
            ])
    return str(path.absolute())


def update_stock_sheets(market_ctx: MarketContext) -> bool:
    """Write *market_ctx*'s ``low_stock`` and ``all`` worksheets.

    ``low_stock`` holds the ``module --list-all`` items; ``all`` holds every
    targeted item, including those at or above target, with ``stock_level``
    (``in_market - target``; negative means short) and ``stock_pct``
    (``in_market / target``). Returns False if either write fails.
    """
    # Lazy imports keep gspread/pandas out of the fitcheck CLI's import path.
    from datetime import datetime, timezone

    import pandas as pd

    from mkts_backend.config.gsheets_config import GoogleSheetConfig

    items = _query_module_stock(market_ctx)
    df = pd.DataFrame(
        [
            {
                "type_id": item["type_id"],
                "type_name": item["type_name"],
                "category": _category_heading(item["category_id"]),
                "target": item["target"],
                "in_market": item["in_market"],
                "needed": item["needed"],
                "stock_level": item["in_market"] - item["target"],
                # Text like "85%" is parsed by Sheets (USER_ENTERED) as a percent.
                "stock_pct": (
                    f"{item['in_market'] / item['target']:.0%}" if item["target"] else ""
                ),
            }
            for item in items
        ],
        columns=["type_id", "type_name", "category", "target", "in_market",
                 "needed", "stock_level", "stock_pct"],
    )
    df["last_update"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    # Category in markdown-export order (Ship, Module, Charge, Other), then name.
    category_order = [*CATEGORY_HEADINGS.values(), "Other"]
    df = df.sort_values(
        ["category", "type_name"],
        key=lambda col: (
            col.map(category_order.index) if col.name == "category" else col.str.lower()
        ),
        kind="stable",
    )

    low_stock = df.loc[df["needed"] > 0, ["type_id", "type_name", "category",
                                          "needed", "in_market", "last_update"]]
    df = df.drop(columns="needed")  # stock_level carries the shortfall as a negative
    worksheets = market_ctx.gsheets_worksheets
    sheets = GoogleSheetConfig(market_context=market_ctx)
    low_ok = sheets.update_sheet(low_stock, sheet_name=worksheets.get("low_stock", "low_stock"))
    all_ok = sheets.update_sheet(df, sheet_name=worksheets.get("all", "all"))
    return low_ok and all_ok


def _print_low_stock_multibuy(title: str, items: List[Dict], multi: bool) -> None:
    if multi:
        console.print(f"\n[bold]{title}[/bold]\n")
    console.print("\n")
    console.print("Copy items below to JEve Assets stockpile or in-game multi-buy")
    console.print("-------------------------------\n")
    for item in items:
        print(f"{item['type_name']} {item['needed']}")
    console.print("\n")
    console.print("-------------------------------")
    console.print(f"[bold]{len(items)} found for {title}")
    console.print("-------------------------------\n")


def list_low_stock_command(
    market_alias: str = "primary",
    output_format: str = "multibuy",
    source: str = "all",
) -> bool:
    """Print or export low-stock modules for each selected market.

    *source* is one of ``LIST_ALL_SOURCES``; see ``_filter_by_source``.
    """
    suffix = "" if source == "all" else f" ({source})"
    markets = expand_market_alias(market_alias)
    markdown_blocks = []
    for alias in markets:
        try:
            market_ctx = MarketContext.from_settings(alias)
        except ValueError as e:
            console.print(f"[red]Error: {e}[/red]")
            console.print(f"Available markets: {', '.join(MarketContext.list_available())}")
            return False
        items = _filter_by_source(_query_low_stock_modules(market_ctx), source)
        title = f"{market_ctx.name}{suffix}"
        if output_format == "markdown":
            markdown_blocks.append(format_low_stock_markdown(title, items))
        elif output_format == "csv":
            file_suffix = "" if source == "all" else f"_{source}"
            csv_path = write_low_stock_csv(f"{alias}_low_stock{file_suffix}.csv", items)
            console.print(
                f"[green]{len(items)} items for {title} exported to:[/green] {csv_path}"
            )
        else:
            _print_low_stock_multibuy(title, items, multi=len(markets) > 1)

    if markdown_blocks:
        print_markdown_export("\n\n".join(markdown_blocks))
    return True


def module_command(
    type_id: Optional[int] = None,
    type_name: Optional[str] = None,
    market_alias: str = "primary",
) -> bool:
    """Display which fits use a module and their market availability."""
    try:
        resolved_id, resolved_name = _resolve_module_identity(type_id, type_name)
    except ValueError as e:
        console.print(f"[red]Error: {e}[/red]")
        return False

    show_both = market_alias in ("both", "all")

    if show_both:
        try:
            primary_ctx = MarketContext.from_settings("primary")
            deploy_ctx = MarketContext.from_settings("deployment")
        except ValueError as e:
            console.print(f"[red]Error: {e}[/red]")
            return False

        primary_data = _query_module_usage(resolved_id, primary_ctx)
        deploy_data = _query_module_usage(resolved_id, deploy_ctx)

        if not primary_data and not deploy_data:
            console.print(
                f"[yellow]Module '{resolved_name}' (ID: {resolved_id}) "
                f"is not used in any tracked fits.[/yellow]"
            )
            return True

        deploy_by_fit = {r["fit_id"]: r for r in deploy_data}
        merged = []
        seen_fit_ids = set()

        for row in primary_data:
            fid = row["fit_id"]
            seen_fit_ids.add(fid)
            d_row = deploy_by_fit.get(fid, {})
            merged.append({
                "fit_id": fid,
                "fit_name": row["fit_name"],
                "ship_name": row["ship_name"],
                "doctrine_name": row["doctrine_name"],
                "fit_qty": row["fit_qty"],
                "target": row["target"],
                "price": row["price"],
                "p_stock": row["total_stock"],
                "p_fits": row["fits_on_mkt"],
                "p_need": row["qty_needed"],
                "d_stock": d_row.get("total_stock", 0),
                "d_fits": d_row.get("fits_on_mkt", 0),
                "d_need": d_row.get("qty_needed", 0),
            })

        for fid, d_row in deploy_by_fit.items():
            if fid not in seen_fit_ids:
                merged.append({
                    "fit_id": fid,
                    "fit_name": d_row["fit_name"],
                    "ship_name": d_row["ship_name"],
                    "doctrine_name": d_row["doctrine_name"],
                    "fit_qty": d_row["fit_qty"],
                    "target": d_row["target"],
                    "price": d_row["price"],
                    "p_stock": 0,
                    "p_fits": 0,
                    "p_need": 0,
                    "d_stock": d_row["total_stock"],
                    "d_fits": d_row["fits_on_mkt"],
                    "d_need": d_row["qty_needed"],
                })

        table = create_module_usage_table(resolved_name, resolved_id, merged, show_both=True)
        console.print(table)
        console.print(f"\n[dim]Total: {len(merged)} fit(s) using this module[/dim]")
        # The side-by-side view is a primary-vs-deployment comparison (two column
        # groups). Any other configured markets aren't in it — say so explicitly
        # rather than silently dropping them from an "--all" request.
        omitted = [m for m in expand_market_alias("all") if m not in ("primary", "deployment")]
        if omitted:
            console.print(
                f"[dim]Comparison covers primary vs deployment only. "
                f"Not shown: {', '.join(omitted)} — query individually with "
                f"`fitcheck module --id={resolved_id} --market=<name>`.[/dim]"
            )
        return True

    try:
        market_ctx = MarketContext.from_settings(market_alias)
    except ValueError as e:
        console.print(f"[red]Error: {e}[/red]")
        console.print(f"Available markets: {', '.join(MarketContext.list_available())}")
        return False

    data = _query_module_usage(resolved_id, market_ctx)

    if not data:
        console.print(
            f"[yellow]Module '{resolved_name}' (ID: {resolved_id}) "
            f"is not used in any tracked fits on {market_ctx.name}.[/yellow]"
        )
        return True

    table = create_module_usage_table(resolved_name, resolved_id, data, show_both=False)
    console.print(table)
    console.print(
        f"\n[dim]Total: {len(data)} fit(s) using this module "
        f"on {market_ctx.name}[/dim]"
    )
    return True


def handle_module(sub_args: List[str]) -> None:
    """CLI dispatcher for ``fitcheck module``."""
    p = ParsedArgs(sub_args)
    market_alias = parse_market_args(sub_args)

    try:
        output_format = p.get_choice("output", choices=LIST_ALL_OUTPUTS)
        source = p.get_choice("list-all", choices=LIST_ALL_SOURCES)
    except ArgError as e:
        console.print(f"[red]Error: {e}[/red]")
        return

    if source or p.has_flag("list-all"):
        list_low_stock_command(market_alias, output_format or "multibuy", source or "all")
        return

    if output_format:
        console.print("[red]Error: --output requires --list-all[/red]")
        return

    try:
        type_id = p.get_int("id")
    except ArgError as e:
        console.print(f"[red]Error: {e}[/red]")
        return

    type_name = p.get_string("name")

    if type_id is None and type_name is None:
        console.print("[red]Error: --id=<type_id> or --name=<name> is required[/red]")
        console.print("Usage: fitcheck module --id=11269")
        console.print('       fitcheck module --name="Multispectrum Energized Membrane II"')
        return

    module_command(type_id=type_id, type_name=type_name, market_alias=market_alias)

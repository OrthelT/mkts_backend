import sys
import json
import time
import os
from typing import Optional, cast

from mkts_backend.config.logging_config import configure_logging
from mkts_backend.db.db_queries import get_table_length, get_update_age
from mkts_backend.db.db_handlers import (
    upsert_database,
    update_history,
    update_market_orders,
    log_update,
)
from mkts_backend.db.models import MarketStats, Doctrines, JitaPrices
from mkts_backend.utils.utils import (
    validate_columns,
    convert_datetime_columns,
    init_databases,
)
from mkts_backend.processing.data_processing import (
    calculate_market_stats,
    calculate_doctrine_stats,
)
from mkts_backend.config.esi_config import ESIConfig
from mkts_backend.esi.esi_requests import (
    fetch_market_orders,
    FetchMarketOrdersSuccess,
)
from mkts_backend.esi.async_history import run_async_history
from mkts_backend.utils.validation import validate_all
from mkts_backend.config.db_config import DatabaseConfig
from mkts_backend.config.settings_service import SettingsService
from mkts_backend.cli_tools.args_parser import parse_args
from mkts_backend.config.gsheets_config import GoogleSheetConfig
from mkts_backend.config.market_context import MarketContext
from mkts_backend.utils.doctrine_update import sync_doctrine_names

# Check if terminal output (progress prints) should be suppressed.
QUIET = os.environ.get("MKTS_QUIET", "0") == "1"

logger = configure_logging(__name__)


def process_market_orders(
    esi: ESIConfig,
    order_type: str = "all",
    test_mode: bool = False,
    market_ctx: Optional[MarketContext] = None,
) -> bool:
    """Fetches market orders from ESI and updates the database.

    Uses two-layer caching:
    1. Expires header — skip fetch entirely if within ESI cache window
    2. Per-page etags — skip DB write if all pages return 304
    """
    from mkts_backend.db.db_handlers import load_orders_cache, save_orders_cache
    from datetime import datetime, timezone
    from email.utils import parsedate_to_datetime

    structure_id = market_ctx.structure_id if market_ctx else esi.structure_id
    cache = load_orders_cache(structure_id, market_ctx=market_ctx)

    # Layer 1: Expires check — skip fetch entirely if within cache window
    expires_str = cache.get("expires")
    if expires_str:
        try:
            expires_dt = parsedate_to_datetime(expires_str)
            if datetime.now(timezone.utc) < expires_dt:
                logger.info(
                    f"Market orders cache valid until {expires_str}, skipping fetch"
                )
                return True
        except (ValueError, TypeError) as e:
            logger.warning(
                f"Invalid Expires value in orders cache: {expires_str!r} ({e}), proceeding with fetch"
            )

    # Layer 2: Per-page etag check
    page_etags = cache.get("pages", {})
    result = fetch_market_orders(
        esi,
        order_type=order_type,
        page_etags=page_etags if page_etags else None,
        test_mode=test_mode,
    )

    if result is None:
        logger.error("no data returned from ESI call.")
        return False

    if result["status"] == 304:
        logger.info("Market orders unchanged (all pages 304), skipping DB update")
        return True

    # 200 — process new data
    success_result = cast(FetchMarketOrdersSuccess, result)
    data = success_result["data"]
    save_path = "data/market_orders_new.json"
    if data:
        with open(save_path, "w") as f:
            json.dump(data, f)
        logger.info(f"ESI returned {len(data)} market orders. Saved to {save_path}")
        status = update_market_orders(data, market_ctx=market_ctx)
        if status:
            log_update("marketorders", market_ctx=market_ctx)
            logger.info(
                f"Orders updated:{get_table_length('marketorders', market_ctx=market_ctx)} items"
            )
            # Save new cache entries
            save_orders_cache(
                structure_id,
                expires=success_result["expires"],
                page_etags=success_result["page_etags"],
                market_ctx=market_ctx,
            )
            return True
        else:
            logger.error(
                "Failed to update market orders. ESI call succeeded but something went wrong updating the database"
            )
            return False
    else:
        logger.error("no data returned from ESI call.")
        return False


def process_history(market_ctx: Optional[MarketContext] = None) -> bool:
    logger.info("History mode enabled")
    logger.info("Processing history")
    data = run_async_history(market_ctx=market_ctx)
    if data:
        # Only write results with actual data to the debug JSON file
        data_with_content = [r for r in data if r and r.get("data") is not None]
        if data_with_content:
            with open("data/market_history_new.json", "w") as f:
                json.dump(data_with_content, f)
        status = update_history(data, market_ctx=market_ctx)
        if status:
            log_update("market_history", market_ctx=market_ctx)
            logger.info(
                f"History updated:{get_table_length('market_history', market_ctx=market_ctx)} items"
            )
            return True
        else:
            logger.error("Failed to update market history")
            return False


def process_market_stats(market_ctx: Optional[MarketContext] = None) -> bool:
    logger.info("Calculating market stats")
    try:
        market_stats_df = calculate_market_stats(market_ctx=market_ctx)
        if len(market_stats_df) > 0:
            logger.info(f"Market stats calculated: {len(market_stats_df)} items")
        else:
            logger.error("Failed to calculate market stats")
            return False
    except (TypeError, ValueError):
        # Dtype-contract breach or non-coercible numeric — fail loudly rather
        # than upserting corrupted data. See data_processing.calculate_market_stats.
        raise
    except Exception as e:
        logger.error(f"Failed to calculate market stats: {e}")
        return False
    try:
        logger.info("Validating market stats columns")
        valid_market_stats_columns = MarketStats.__table__.columns.keys()
        market_stats_df = validate_columns(market_stats_df, valid_market_stats_columns)
        if len(market_stats_df) > 0:
            logger.info(f"Market stats validated: {len(market_stats_df)} items")
        else:
            logger.error("Failed to validate market stats")
            return False
    except Exception as e:
        logger.error(f"Failed to get market stats columns: {e}")
        return False
    try:
        logger.info("Updating market stats in database")
        status = upsert_database(MarketStats, market_stats_df, market_ctx=market_ctx)
        if status:
            log_update("marketstats", market_ctx=market_ctx)
            logger.info(
                f"Market stats updated:{get_table_length('marketstats', market_ctx=market_ctx)} items"
            )
            return True
        else:
            logger.error("Failed to update market stats")
            return False
    except Exception as e:
        logger.error(f"Failed to update market stats: {e}")
        return False

def process_doctrine_stats(market_ctx: Optional[MarketContext] = None) -> bool:
    logger.info("Calculating doctrines stats")
    doctrine_stats_df = calculate_doctrine_stats(market_ctx=market_ctx)
    doctrine_stats_df = convert_datetime_columns(doctrine_stats_df, ["timestamp"])
    status = upsert_database(Doctrines, doctrine_stats_df, market_ctx=market_ctx)
    if status:
        log_update("doctrines", market_ctx=market_ctx)
        logger.info(
            f"Doctrines updated:{get_table_length('doctrines', market_ctx=market_ctx)} items"
        )
        return True
    else:
        logger.error("Failed to update doctrines")
        return False


def process_doctrine_names(market_ctx: MarketContext) -> bool:
    """Refresh the doctrine names stored in this market from ``fittings_doctrine``.

    A failure leaves the stored names as they were and must not stop the run:
    the market data collected so far still has to be pushed.
    """
    try:
        with (
            DatabaseConfig("fittings").engine.connect() as fittings_conn,
            DatabaseConfig(market_context=market_ctx).engine.begin() as conn,
        ):
            sync_doctrine_names(conn, fittings_conn)
        return True
    except Exception:
        logger.exception(f"Failed to sync doctrine names for {market_ctx.alias}")
        return False


def google_sheets_update_workflow(market_ctx: MarketContext) -> None:
    """Update Google Sheets with market data for the given market context."""
    google_sheet_config = GoogleSheetConfig(market_context=market_ctx)
    worksheets = market_ctx.gsheets_worksheets

    market_orders_sheet = worksheets.get("market_orders", "market_orders")
    update_google_sheet(
        google_sheet_config,
        sheet_name=market_orders_sheet,
        table_name="marketorders",
        market_ctx=market_ctx,
    )

    market_data_sheet = worksheets.get("market_data", "market_data")
    update_google_sheet(
        google_sheet_config,
        sheet_name=market_data_sheet,
        table_name="marketstats",
        market_ctx=market_ctx,
    )

    doctrines_sheet = worksheets.get("doctrines", "doctrines")
    update_google_sheet(
        google_sheet_config,
        sheet_name=doctrines_sheet,
        table_name="doctrines",
        market_ctx=market_ctx,
    )


def update_google_sheet(
    google_sheet_config: GoogleSheetConfig,
    sheet_name: str,
    table_name: str,
    market_ctx: Optional[MarketContext] = None,
) -> None:
    import pandas as pd
    from sqlalchemy import text

    db = (
        DatabaseConfig(market_context=market_ctx)
        if market_ctx
        else DatabaseConfig("wcmkt")
    )
    engine = db.engine
    with engine.connect() as conn:
        df = pd.read_sql_table(table_name, conn)
        if table_name == "marketorders":
            # marketorders has no time column; updatelog records its last write.
            df["last_update"] = conn.execute(
                text("SELECT timestamp FROM updatelog WHERE table_name = :t"),
                {"t": "marketorders"},
            ).scalar()
        # Sheets use one name for the update time; the DB column (doctrines.timestamp)
        # stays as-is because the frontend reads it.
        df = df.rename(columns={"timestamp": "last_update"})
        google_sheet_config.update_sheet(df, sheet_name=sheet_name)
        logger.info(f"Updated Google Sheet with {len(df)} rows of data")


def _ensure_jita_prices_table(market_ctx: MarketContext) -> None:
    """Create the jita_prices table on the local DB if it doesn't exist."""
    db = DatabaseConfig(market_context=market_ctx)
    JitaPrices.__table__.create(db.engine, checkfirst=True) # pyright: ignore[reportAttributeAccessIssue]


def process_jita_prices(
    market_contexts: list[MarketContext], refresh: bool = False
) -> bool:
    """Fetch Jita prices once, write to every market that needs them.

    Freshness is checked per market against its own ``updatelog`` row: a market
    whose ``jita_prices`` is under the TTL is left alone, and the fetch is
    skipped entirely when every requested market is fresh. So a manual re-run
    within the hour costs nothing, while a market whose write failed on the
    previous run — or one added or wiped since — is still refilled, because its
    ``updatelog`` row is missing or stale. ``refresh=True`` bypasses the check
    (used by tests and internal callers; there is no CLI flag for it).
    """
    import pandas as pd
    from sqlalchemy.exc import SQLAlchemyError
    from mkts_backend.utils.jita import fetch_jita_price_data
    from mkts_backend.db.db_queries import get_watchlist_ids

    if not market_contexts:
        logger.warning("No market contexts supplied for Jita price fetch")
        return False

    if refresh:
        stale_contexts = list(market_contexts)
    else:
        ttl = SettingsService().jita_cache_ttl
        stale_contexts = []
        for ctx in market_contexts:
            age = get_update_age("jita_prices", ctx)
            if age is None or age >= ttl:
                stale_contexts.append(ctx)
            else:
                logger.info(
                    f"Jita prices for {ctx.alias} updated {age} ago, skipping"
                )
        if not stale_contexts:
            logger.info("Jita prices fresh for every market, skipping fetch")
            return True

    # Union watchlist type_ids from all market databases
    all_type_ids = set()
    for ctx in market_contexts:
        try:
            ids = get_watchlist_ids(market_ctx=ctx)
            all_type_ids.update(ids)
        except SQLAlchemyError as e:
            logger.warning(f"Failed to get watchlist for {ctx.alias} (DB error): {e}")

    if not all_type_ids:
        logger.warning("No watchlist items found for Jita price fetch")
        return False

    logger.info(f"Fetching Jita prices for {len(all_type_ids)} unique items")
    price_data = fetch_jita_price_data(list(all_type_ids))

    if not price_data:
        logger.warning("No Jita price data returned")
        return False

    df = pd.DataFrame(price_data)

    any_success = False
    for ctx in stale_contexts:
        try:
            # Ensure table exists locally (first run won't have it)
            _ensure_jita_prices_table(ctx)
            status = upsert_database(JitaPrices, df, market_ctx=ctx)
            if status:
                log_update("jita_prices", market_ctx=ctx)
                logger.info(f"Jita prices updated for {ctx.alias}: {len(df)} items")
                any_success = True
            else:
                logger.error(f"Failed to update Jita prices for {ctx.alias}")
        except SQLAlchemyError as e:
            logger.error(f"Failed to update Jita prices for {ctx.alias}: {e}")

    return any_success


def update_google_sheets(market_ctx: MarketContext) -> None:
    """Write this market's Google Sheets, when settings.toml enables them."""
    settings = SettingsService()
    sheets_on = settings.gsheets_enabled and settings.environment != "development"

    if sheets_on and market_ctx.alias == "primary":
        logger.info(
            "Google Sheets are enabled in settings.toml. Updating Google Sheets"
        )
        google_sheets_update_workflow(market_ctx=market_ctx)
    elif sheets_on and market_ctx.alias == "deployment" and settings.gsheets_deployment_enabled:
        from mkts_backend.cli_tools.fit_check_module import update_stock_sheets

        logger.info("Updating deployment stock Google Sheets")
        if not update_stock_sheets(market_ctx):
            logger.error("Failed to update deployment stock Google Sheets")
    else:
        logger.info(
            "Google Sheets are disabled in settings.toml. Skipping Google Sheets update"
        )


def _run_market_pipeline(
    market_ctx: MarketContext,
    history: bool = False,
) -> bool:
    """Run the full market data pipeline for a single market.

    Args:
        market_ctx: The market context to process.
        history: Whether to include historical data processing.

    Returns:
        False if a required step failed; the market's changes are then not pushed.
    """
    logger.info("=" * 80)
    logger.info(f"Processing market: {market_ctx.name} ({market_ctx.alias})")
    logger.info(f"  Region: {market_ctx.region_id}")
    logger.info(f"  Structure: {market_ctx.structure_id}")
    logger.info(f"  Database: {market_ctx.database_alias}")
    logger.info("=" * 80)

    # Initialize configurations using MarketContext
    esi = ESIConfig(market_context=market_ctx)
    db = DatabaseConfig(market_context=market_ctx)
    logger.info(f"Database: {db.alias} ({db.path})")

    if not QUIET:
        print("=" * 80)
        print(f"Fetching market orders for {market_ctx.name}")
        print("=" * 80)

    # Process market orders
    status = process_market_orders(
        esi, order_type="all", test_mode=False, market_ctx=market_ctx
    )
    if status:
        logger.debug("Market orders updated")
    else:
        logger.error("Failed to update market orders")
        return False

    logger.info("=" * 80)

    # Get watchlist
    watchlist = db.get_watchlist()

    if len(watchlist) > 0:
        logger.debug(f"Watchlist found: {len(watchlist)} items")
    else:
        logger.error("No watchlist found. Unable to proceed further.")
        return False

    # Process history
    if history:
        logger.info("Processing history")
        status = process_history(market_ctx=market_ctx)
        if status:
            logger.debug("History updated")
        else:
            logger.error("Failed to update history")
    else:
        logger.debug("History mode disabled. Skipping history processing")

    # Process market stats
    status = process_market_stats(market_ctx=market_ctx)
    if status:
        logger.debug("Market stats updated")
    else:
        logger.error("Failed to update market stats")
        return False

    status = process_doctrine_stats(market_ctx=market_ctx)
    if status:
        logger.debug("Doctrines updated")
    else:
        logger.error("Failed to update doctrines")
        return False

    process_doctrine_names(market_ctx)

    logger.info(f"Market update complete for {market_ctx.alias}; pushing local changes")
    db.push()

    update_google_sheets(market_ctx)
    return True


def run_market_update(history: bool = False, market_alias: str = "all") -> bool:
    """Run the full market-data update pipeline for one or all markets.

    Handles env validation, DB init, Jita-price fetch, and per-market pipeline.
    Returns True when every market succeeded. A failed market is logged and the
    remaining markets still run. Exits non-zero on setup failures.
    """
    from mkts_backend.cli_tools.market_args import expand_market_alias

    start_time = time.perf_counter()

    market_aliases = expand_market_alias(market_alias)

    # Scope credential validation to the markets actually being processed so a
    # single-market run doesn't require every market's Turso credentials.
    validation_result = validate_all(market_aliases)
    if not validation_result["is_valid"]:
        if validation_result["missing_required"]:
            logger.error(
                f"Missing required credentials: {', '.join(validation_result['missing_required'])}"
            )
            logger.error("Please check your .env file or environment variables.")
            if set(validation_result["missing_required"]) & {"CLIENT_ID", "SECRET_KEY", "REFRESH_TOKEN"}:
                logger.error("Set up ESI authentication with: mkts-backend esi-auth")
        sys.exit(1)
    logger.info("Environment validation passed")

    init_databases()
    logger.debug("Databases initialized")
    os.makedirs("data", exist_ok=True)
    logger.debug(f"Data directory created: {os.path.abspath('data')}")

    all_contexts = []
    for alias in market_aliases:
        try:
            market_ctx = MarketContext.from_settings(alias)
            logger.info(f"MarketContext: {market_ctx}")
            all_contexts.append(market_ctx)
        except ValueError as e:
            logger.error(f"Invalid market: {e}")
            logger.error(
                f"Available markets: {', '.join(MarketContext.list_available())}"
            )
            sys.exit(1)

    for market_ctx in all_contexts:
        db = DatabaseConfig(market_context=market_ctx)
        if db.needs_init():
            logger.info(f"Initializing market database: {db.alias}")
            db.verify_db_exists()
        else:
            # Must happen before the first write of the run (the Jita upsert
            # below). push() sends only CDC rows above the change id the remote
            # recorded for this replica's client id, so a replica restored from
            # a snapshot older than its own last push has every pending change
            # at or below that watermark: the push finds nothing, reports
            # success, and the run's writes are lost. Pulling re-bases the
            # replica first. See tests/test_pull_before_write.py.
            logger.info(f"Pulling market database before writing: {db.alias}")
            db.pull()

    jita_ok = process_jita_prices(all_contexts)
    if not jita_ok:
        logger.warning(
            "Jita price update failed; downstream stats will lack Jita comparisons"
        )

    failed = []
    for market_ctx in all_contexts:
        # One market's failure must not stop the markets after it.
        try:
            ok = _run_market_pipeline(market_ctx, history=history)
        except Exception:
            logger.exception(f"Market update failed for {market_ctx.alias}")
            ok = False
        if not ok:
            failed.append(market_ctx.alias)

    logger.info("=" * 80)
    label = " + ".join(market_aliases)
    elapsed = time.perf_counter() - start_time
    if failed:
        logger.error(
            f"Market job for {label} finished in {elapsed:.1f}s; "
            f"failed: {', '.join(failed)}"
        )
    else:
        logger.info(f"Market job complete for {label} in {elapsed:.1f}s")
    logger.info("=" * 80)
    return not failed


def main() -> None:
    """Entry point for the `mkts-backend` CLI.

    Bare invocation prints help. Any subcommand is dispatched via the shared
    command registry inside ``parse_args``.
    """
    from mkts_backend.cli_tools.cli_help import display_cli_help

    if len(sys.argv) <= 1:
        display_cli_help()
        return

    parse_args(sys.argv)


if __name__ == "__main__":
    logger.info("=" * 80)
    logger.info("Starting mkts-backend")
    logger.info("=" * 80 + "\n")

    main()

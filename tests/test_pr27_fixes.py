"""Regression locks for fixes landed in PR #27 (fit-update cleanup).

These tests cover contracts introduced by the fix round:
- the ``fit-manager`` handler defaults to 'primary' and warns in non-TTY sessions
"""
from unittest.mock import patch



class TestFitUpdateDispatcherNonTtyFallback:
    """Cover the fit-manager handler's non-TTY market resolution.

    In non-TTY with no --market flag, the handler must default to 'primary'
    and emit a warning rather than silently picking a DB (which was the
    pre-fix behavior that motivated PR #27's dispatcher rewrite).
    """

    def _handler(self):
        from mkts_backend.cli_tools.command_registry import get_registry
        entry = get_registry().resolve("fit-manager")
        assert entry is not None
        return entry.handler

    def test_non_tty_no_market_flag_defaults_to_primary_and_warns(self, caplog):
        from mkts_backend.cli_tools.market_args import MARKET_DB_MAP

        handler = self._handler()

        with patch("sys.stdin.isatty", return_value=False), \
             patch("mkts_backend.cli_tools.fit_update.list_fits_command") as spy, \
             caplog.at_level("WARNING"):
            # args simulate: `mkts-backend fit-manager list-fits` with no --market
            result = handler(["list-fits"], "primary")

        assert result is True
        spy.assert_called_once_with(db_alias=MARKET_DB_MAP["primary"])
        assert any("non-TTY" in rec.message for rec in caplog.records), \
            f"expected non-TTY warning, got: {[r.message for r in caplog.records]}"

    def test_explicit_all_markets_flag_is_preserved_through_dispatcher(self):
        """Regression lock for the C-1 fix: an explicit all-markets flag must not collapse to primary.

        ``--market=all`` is the canonical alias; the legacy ``--market=both`` spelling
        normalizes to it. Either way the dispatcher must forward ``all``, not ``primary``.
        """
        handler = self._handler()

        for flag in ("--market=all", "--market=both"):
            with patch(
                "mkts_backend.cli_tools.fit_update.update_lead_ship_command",
                return_value=True,
            ) as spy:
                handler(
                    ["update-lead-ship", "--doctrine-id=21", "--fit-id=313", flag],
                    "all",
                )

            assert spy.call_args.kwargs["market"] == "all", f"flag={flag}"

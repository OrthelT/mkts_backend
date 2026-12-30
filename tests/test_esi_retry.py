"""Market-order page retries, and isolation of one market's failure from the rest."""
from unittest.mock import MagicMock, patch

import pytest
import requests

from mkts_backend import cli
from mkts_backend.esi import esi_requests
from mkts_backend.esi.esi_requests import ORDERS_RETRY_DELAYS, fetch_market_orders


def _response(status=200, data=None, pages=1):
    resp = requests.Response()
    resp.status_code = status
    resp.headers["X-Pages"] = str(pages)
    resp.json = lambda: data
    return resp


@pytest.fixture
def http():
    """Patch the HTTP call and the wait; yields (get, sleep)."""
    with (
        patch.object(esi_requests.requests, "get") as get,
        patch.object(esi_requests.time, "sleep") as sleep,
    ):
        yield get, sleep


class TestPageRetry:
    @pytest.mark.parametrize(
        "failure",
        [
            requests.exceptions.ReadTimeout(),
            requests.exceptions.ConnectionError(),
            _response(502),
            _response(503),
            _response(504),
        ],
        ids=["timeout", "connection", "502", "503", "504"],
    )
    def test_retries_only_the_failed_page(self, http, mock_esi_config, failure):
        get, sleep = http
        get.side_effect = [
            _response(data=[{"order_id": 1}], pages=2),
            failure,
            _response(data=[{"order_id": 2}], pages=2),
        ]

        result = fetch_market_orders(mock_esi_config)

        assert [o["order_id"] for o in result["data"]] == [1, 2]
        assert [c.kwargs["params"]["page"] for c in get.call_args_list] == ["1", "2", "2"]
        sleep.assert_called_once_with(ORDERS_RETRY_DELAYS[0])

    def test_retry_keeps_the_page_etag(self, http, mock_esi_config):
        get, _ = http
        get.side_effect = [_response(504), _response(304)]

        assert fetch_market_orders(mock_esi_config, page_etags={1: '"e1"'}) == {"status": 304}
        assert [c.kwargs["headers"]["If-None-Match"] for c in get.call_args_list] == ['"e1"'] * 2

    @pytest.mark.parametrize(
        ("failure", "raised"),
        [
            (requests.exceptions.ReadTimeout(), requests.exceptions.ReadTimeout),
            (_response(504), requests.exceptions.HTTPError),
        ],
        ids=["timeout", "504"],
    )
    def test_raises_after_the_last_retry(self, http, mock_esi_config, failure, raised):
        get, sleep = http
        get.side_effect = [failure] * (len(ORDERS_RETRY_DELAYS) + 1)

        with pytest.raises(raised):
            fetch_market_orders(mock_esi_config)

        assert [c.args[0] for c in sleep.call_args_list] == list(ORDERS_RETRY_DELAYS)

    @pytest.mark.parametrize("status", [403, 420, 429, 500])
    def test_other_errors_are_not_retried(self, http, mock_esi_config, status):
        get, sleep = http
        get.return_value = _response(status)

        with pytest.raises(requests.exceptions.HTTPError):
            fetch_market_orders(mock_esi_config)

        assert get.call_count == 1
        sleep.assert_not_called()


class TestMarketIsolation:
    def _run(self, outcomes):
        """Run all markets with the given pipeline outcomes; returns (result, pipeline mock)."""
        aliases = [f"market_{i}" for i in range(len(outcomes))]
        contexts = [MagicMock(alias=a) for a in aliases]
        with (
            patch("mkts_backend.cli_tools.market_args.expand_market_alias", return_value=aliases),
            patch.object(cli, "validate_all", return_value={"is_valid": True}),
            patch.object(cli, "init_databases"),
            patch.object(cli, "DatabaseConfig"),
            patch.object(cli.MarketContext, "from_settings", side_effect=contexts),
            patch.object(cli, "process_jita_prices", return_value=True),
            patch.object(cli, "_run_market_pipeline", side_effect=outcomes) as pipeline,
            patch("os.makedirs"),
        ):
            return cli.run_market_update(market_alias="all"), pipeline

    @pytest.mark.parametrize(
        "failure", [requests.exceptions.ReadTimeout(), False], ids=["raises", "returns_false"]
    )
    def test_later_markets_run_and_the_job_reports_failure(self, failure):
        result, pipeline = self._run([failure, True, True])

        assert pipeline.call_count == 3
        assert result is False

    def test_all_markets_succeeding_reports_success(self):
        result, _ = self._run([True, True])
        assert result is True

    @pytest.mark.parametrize(
        "failed_step", ["process_market_orders", "process_market_stats", "process_doctrine_stats", None]
    )
    def test_pipeline_pushes_only_when_required_steps_succeed(self, failed_step):
        db = MagicMock()
        db.get_watchlist.return_value = [1]
        steps = ("process_market_orders", "process_market_stats", "process_doctrine_stats")
        with (
            patch.multiple(cli, **{s: MagicMock(return_value=s != failed_step) for s in steps}),
            patch.object(cli, "ESIConfig"),
            patch.object(cli, "DatabaseConfig", return_value=db),
            patch.object(cli, "process_doctrine_names"),
            patch.object(cli, "update_google_sheets"),
        ):
            assert cli._run_market_pipeline(MagicMock()) is (failed_step is None)

        assert db.push.called is (failed_step is None)

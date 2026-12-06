"""Tests for ``GoogleSheetConfig.update_sheet``."""
from unittest.mock import MagicMock, patch

import pandas as pd

from mkts_backend.config.gsheets_config import GoogleSheetConfig


def test_leading_apostrophe_survives_user_entered():
    ws = MagicMock()
    ws.row_values.return_value = ["type_name", "qty"]
    cfg = GoogleSheetConfig(sheet_url="https://docs.google.com/spreadsheets/d/x/edit")
    df = pd.DataFrame({"type_name": ["'Arbalest' Launcher", "Plain"], "qty": [1, 2]})
    with patch.object(cfg, "get_worksheet", return_value=ws):
        assert cfg.update_sheet(df, sheet_name="s")
    ws.update.assert_called_once_with(
        "A2", [["''Arbalest' Launcher", 1], ["Plain", 2]],
        value_input_option="USER_ENTERED",
    )

"""Grid state persistence — drift_confirm_count is runtime-only.

Stale "1/2 confirmed" loaded from a file written days ago could trigger an
immediate recenter on startup before drift has been re-confirmed."""
from unittest.mock import MagicMock

from bot.grid import GridBot, GridLevel


def _make_bot(state_file: str):
    exchange = MagicMock()
    exchange.get_open_orders.return_value = []
    exchange.round_price.side_effect = lambda sym, p: round(float(p), 2)
    exchange.round_amount.side_effect = lambda sym, a: round(float(a), 6)
    exchange.min_notional.return_value = 0.0
    risk = MagicMock()
    risk.save_state = MagicMock()
    bot = GridBot(exchange, risk)
    return bot


def test_drift_confirm_count_not_persisted(tmp_path, monkeypatch):
    """Setting drift_confirm_count > 0, saving, then loading must reset to 0."""
    state_file = str(tmp_path / "grid_state.json")
    monkeypatch.setattr("bot.grid.STATE_FILE", state_file)

    bot1 = _make_bot(state_file)
    bot1._grid_mid_price = 50000.0
    bot1.open_orders["ord1"] = GridLevel("buy", 49000.0, 0.001, "ord1")
    bot1._drift_confirm_count = 1
    bot1.save_state()

    bot2 = _make_bot(state_file)
    assert bot2.load_state() is True
    assert bot2._drift_confirm_count == 0


def test_saved_state_does_not_contain_drift_confirm_count(tmp_path, monkeypatch):
    """The serialised file should not even contain the key."""
    import json

    state_file = str(tmp_path / "grid_state.json")
    monkeypatch.setattr("bot.grid.STATE_FILE", state_file)

    bot = _make_bot(state_file)
    bot._grid_mid_price = 50000.0
    bot.open_orders["ord1"] = GridLevel("buy", 49000.0, 0.001, "ord1")
    bot._drift_confirm_count = 1
    bot.save_state()

    with open(state_file) as f:
        data = json.load(f)
    assert "drift_confirm_count" not in data

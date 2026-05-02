"""WebSocket symbol normalisation across the common Binance quote assets."""
import pytest

from bot.websocket import FillListener


def _normalise(raw_symbol: str) -> str:
    msg = {
        "e": "executionReport",
        "s": raw_symbol,
        "S": "BUY",
        "o": "LIMIT",
        "X": "FILLED",
        "i": "1",
        "p": 0.0,
        "q": 0.0,
        "z": 0.0,
        "L": 0.0,
        "Z": 0.0,
        "T": 0,
        "t": "1",
        "l": 0.0,
        "n": 0.0,
        "N": "USDT",
        "c": "",
    }
    # @staticmethod — no instance needed.
    return FillListener._normalise_execution_report(msg)["symbol"]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("BTCUSDT", "BTC/USDT"),
        ("ETHBTC", "ETH/BTC"),
        ("BTCFDUSD", "BTC/FDUSD"),
        ("ETHUSDC", "ETH/USDC"),
        ("BNBBTC", "BNB/BTC"),
        ("BTCTUSD", "BTC/TUSD"),
        ("BTCDAI", "BTC/DAI"),
        ("BTCBUSD", "BTC/BUSD"),
        ("BTCEUR", "BTC/EUR"),
    ],
)
def test_symbol_normalisation(raw, expected):
    assert _normalise(raw) == expected

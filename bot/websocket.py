"""
WebSocket-based fill detection via Binance User Data Stream.

Connects to Binance's WebSocket API and listens for executionReport events.
When a fill is detected, invokes the Exchange.on_fill callback, allowing
the grid bot to react to fills without polling.

Architecture:
  - FillListener runs an asyncio event loop in a background daemon thread.
  - It manages the listenKey lifecycle (create, keepalive every 30m, reconnect).
  - On receiving an executionReport with status FILLED or PARTIALLY_FILLED,
    it normalises the event into a ccxt-compatible order dict and calls on_fill.
  - The main thread continues its poll loop; WebSocket fills supplement polling.
"""
import asyncio
import json
import logging
import os
import threading
import time
from typing import Callable
from urllib.request import Request, urlopen
from urllib.error import URLError

logger = logging.getLogger(__name__)

# Binance REST endpoints for listenKey management
_TESTNET_REST = "https://testnet.binance.vision"
_MAINNET_REST = "https://api.binance.com"
_TESTNET_WS = "wss://testnet.binance.vision/ws/"
_MAINNET_WS = "wss://stream.binance.com:9443/ws/"


class FillListener:
    """
    Listens to Binance User Data Stream for real-time fill notifications.

    Usage:
        listener = FillListener(
            api_key="...",
            on_fill=exchange._fire_on_fill,
            testnet=True,
        )
        listener.start()   # non-blocking, runs in background thread
        ...
        listener.stop()    # clean shutdown
    """

    def __init__(
        self,
        api_key: str,
        on_fill: Callable[[dict], None],
        testnet: bool = True,
        keepalive_interval: int = 1800,  # 30 minutes
        on_disconnect: Callable[[str], None] | None = None,
        on_reconnect: Callable[[], None] | None = None,
    ):
        self._api_key = api_key
        self._on_fill = on_fill
        self._testnet = testnet
        self._keepalive_interval = keepalive_interval
        self._on_disconnect = on_disconnect
        self._on_reconnect = on_reconnect
        self._was_connected = False

        self._rest_base = _TESTNET_REST if testnet else _MAINNET_REST
        self._ws_base = _TESTNET_WS if testnet else _MAINNET_WS

        self._listen_key: str | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the WebSocket listener in a background daemon thread."""
        if self.is_running:
            logger.warning("FillListener already running")
            return

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="ws-fill-listener", daemon=True
        )
        self._thread.start()
        logger.info("WebSocket fill listener started (testnet=%s)", self._testnet)

    def stop(self) -> None:
        """Signal the listener to stop and wait for thread exit."""
        self._stop_event.set()
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(timeout=10)
            self._thread = None
        self._delete_listen_key()
        logger.info("WebSocket fill listener stopped")

    # ------------------------------------------------------------------
    # Listen key management (REST API)
    # ------------------------------------------------------------------

    def _create_listen_key(self) -> str:
        """POST /api/v3/userDataStream → create a new listenKey."""
        url = f"{self._rest_base}/api/v3/userDataStream"
        req = Request(url, method="POST", headers={"X-MBX-APIKEY": self._api_key})
        resp = urlopen(req, timeout=10)
        data = json.loads(resp.read())
        key = data["listenKey"]
        logger.info("Created listenKey: %s...%s", key[:8], key[-4:])
        return key

    def _keepalive_listen_key(self) -> None:
        """PUT /api/v3/userDataStream → extend listenKey validity."""
        if not self._listen_key:
            return
        url = f"{self._rest_base}/api/v3/userDataStream?listenKey={self._listen_key}"
        req = Request(url, method="PUT", headers={"X-MBX-APIKEY": self._api_key})
        try:
            urlopen(req, timeout=10)
            logger.debug("listenKey keepalive sent")
        except URLError as exc:
            logger.warning("listenKey keepalive failed: %s", exc)

    def _delete_listen_key(self) -> None:
        """DELETE /api/v3/userDataStream → close the listenKey."""
        if not self._listen_key:
            return
        url = f"{self._rest_base}/api/v3/userDataStream?listenKey={self._listen_key}"
        req = Request(url, method="DELETE", headers={"X-MBX-APIKEY": self._api_key})
        try:
            urlopen(req, timeout=10)
            logger.debug("listenKey deleted")
        except URLError:
            pass
        self._listen_key = None

    # ------------------------------------------------------------------
    # Event processing
    # ------------------------------------------------------------------

    def _handle_message(self, raw: str) -> None:
        """Parse a WebSocket message and dispatch fills."""
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return

        event_type = msg.get("e")
        if event_type != "executionReport":
            return

        exec_type = msg.get("x")  # TRADE = fill
        order_status = msg.get("X")  # FILLED or PARTIALLY_FILLED

        if exec_type != "TRADE":
            return

        if order_status not in ("FILLED", "PARTIALLY_FILLED"):
            return

        # Normalise to ccxt-compatible order dict
        order = self._normalise_execution_report(msg)
        logger.info(
            "WS fill: %s %s id=%s price=%.2f amount=%.6f status=%s",
            order["side"], order["symbol"], order["id"],
            order["price"], order["filled"], order["status"],
        )

        try:
            self._on_fill(order)
        except Exception as exc:
            logger.error("on_fill callback error from WebSocket: %s", exc)

    @staticmethod
    def _normalise_execution_report(msg: dict) -> dict:
        """Convert Binance executionReport to ccxt-style order dict."""
        symbol_raw = msg.get("s", "")  # e.g. "BTCUSDT"
        # Convert to ccxt format: "BTC/USDT"
        # Binance symbols don't have a slash; we infer from known quote assets.
        # Longer suffixes are checked first so BTCUSDC matches USDC (not USD).
        # TODO: switch to canonical lookup via Exchange.client.markets — this
        # quote list is a maintenance hazard as Binance adds new pairs.
        symbol = symbol_raw
        for quote in (
            "FDUSD", "USDT", "BUSD", "USDC", "TUSD", "DAI",
            "BTC", "ETH", "BNB", "EUR", "GBP", "TRY", "BRL",
        ):
            if symbol_raw.endswith(quote) and len(symbol_raw) > len(quote):
                base = symbol_raw[:-len(quote)]
                symbol = f"{base}/{quote}"
                break

        status_map = {"FILLED": "closed", "PARTIALLY_FILLED": "open", "CANCELED": "canceled"}

        return {
            "id": str(msg.get("i", "")),         # orderId
            "clientOrderId": msg.get("c", ""),
            "symbol": symbol,
            "side": msg.get("S", "").lower(),      # BUY/SELL → buy/sell
            "type": msg.get("o", "").lower(),       # LIMIT → limit
            "status": status_map.get(msg.get("X", ""), "unknown"),
            "price": float(msg.get("p", 0)),        # order price
            "amount": float(msg.get("q", 0)),       # original quantity
            "filled": float(msg.get("z", 0)),       # cumulative filled quantity
            "remaining": float(msg.get("q", 0)) - float(msg.get("z", 0)),
            "average": float(msg.get("L", 0)),      # last filled price
            "cost": float(msg.get("Z", 0)),         # cumulative quote quantity
            "timestamp": int(msg.get("T", 0)),      # transaction time
            "trades": [{
                "id": str(msg.get("t", "")),        # tradeId
                "price": float(msg.get("L", 0)),    # last filled price
                "amount": float(msg.get("l", 0)),   # last filled quantity
                "cost": float(msg.get("L", 0)) * float(msg.get("l", 0)),
                "fee": {
                    "cost": float(msg.get("n", 0)),  # commission amount
                    "currency": msg.get("N", ""),     # commission asset
                },
                "timestamp": int(msg.get("T", 0)),
            }],
        }

    # ------------------------------------------------------------------
    # Async WebSocket loop
    # ------------------------------------------------------------------

    def _run_loop(self) -> None:
        """Entry point for the background thread — runs the asyncio event loop."""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._ws_loop())
        except Exception as exc:
            if not self._stop_event.is_set():
                logger.error("WebSocket loop crashed: %s", exc)
        finally:
            self._loop.close()
            self._loop = None

    async def _ws_loop(self) -> None:
        """Main async loop: connect, listen, reconnect on failure."""
        import websockets

        while not self._stop_event.is_set():
            try:
                self._listen_key = self._create_listen_key()
            except Exception as exc:
                logger.error("Failed to create listenKey: %s — retrying in 30s", exc)
                await asyncio.sleep(30)
                continue

            ws_url = f"{self._ws_base}{self._listen_key}"
            last_keepalive = time.time()

            try:
                async with websockets.connect(ws_url, ping_interval=60) as ws:
                    logger.info("WebSocket connected to user data stream")
                    if self._was_connected and self._on_reconnect:
                        try:
                            self._on_reconnect()
                        except Exception:
                            logger.exception("on_reconnect callback failed")
                    self._was_connected = True

                    while not self._stop_event.is_set():
                        # Keepalive check
                        if time.time() - last_keepalive >= self._keepalive_interval:
                            self._keepalive_listen_key()
                            last_keepalive = time.time()

                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                            self._handle_message(raw)
                        except asyncio.TimeoutError:
                            continue
                        except websockets.ConnectionClosed:
                            logger.warning("WebSocket connection closed — reconnecting")
                            if self._on_disconnect:
                                try:
                                    self._on_disconnect("connection_closed")
                                except Exception:
                                    logger.exception("on_disconnect callback failed")
                            break

            except Exception as exc:
                if not self._stop_event.is_set():
                    logger.error("WebSocket error: %s — reconnecting in 5s", exc)
                    if self._was_connected and self._on_disconnect:
                        try:
                            self._on_disconnect(f"error: {type(exc).__name__}")
                        except Exception:
                            logger.exception("on_disconnect callback failed")
                    await asyncio.sleep(5)

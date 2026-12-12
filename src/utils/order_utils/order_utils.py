"""
Angel One SmartAPI REST calls shared by the trading strategies:
orders (place, cancel, order book), market quotes / LTP, and candle data.

Uses today's session stored in Postgres by login.py.
NOTE: never log headers or the JWT: logs are shipped to S3.
"""
import http.client
import json
import logging
import time

import requests

from utils.common_utils.config_loader import load_config
from utils.common_utils.secrets_loader import get_secret
from utils.common_utils.services import get_mac_address, get_public_ip, load_login_response

logger = logging.getLogger(__name__)

EXCHANGE_NSE = "NSE"
PRODUCT_INTRADAY = "INTRADAY"
DURATION_DAY = "DAY"

VARIETY_NORMAL = "NORMAL"
VARIETY_STOPLOSS = "STOPLOSS"

ORDER_MARKET = "MARKET"
ORDER_LIMIT = "LIMIT"
ORDER_STOPLOSS_LIMIT = "STOPLOSS_LIMIT"

BUY = "BUY"
SELL = "SELL"

# Order-book statuses after which an order can no longer fill
ORDER_FINAL_STATUSES = {"complete", "rejected", "cancelled"}

QUOTE_BATCH_SIZE = 50        # Angel One allows up to 50 tokens per quote request
READ_RETRIES = 3             # read-only calls are retried; order placement never is
READ_RETRY_WAIT_SECONDS = 1
RATE_LIMIT_WAIT_SECONDS = 1.5  # back-off per attempt after an "exceeding access rate" reply
DEFAULT_TICK_SIZE = 0.05

ERROR_CAUTIONARY_LISTING = "AB4036"  # token is on the exchange's cautionary list; orders refused


class AngelOneError(RuntimeError):
    """Angel One rejected a request or returned something unreadable."""

    def __init__(self, message, errorcode=None):
        super().__init__(message)
        self.errorcode = errorcode


class AngelOneRateLimitError(AngelOneError):
    """Angel One refused the call because its per-endpoint rate limit was exceeded."""


def opposite_side(side):
    return SELL if side == BUY else BUY


def round_to_tick(price, tick):
    """Round a price to the nearest multiple of the instrument's tick size."""
    return round(round(price / tick) * tick, 2)


def load_nse_tick_sizes(config):
    """Return {token: tick size in rupees} for NSE instruments, from the scrip master."""
    logger.info("Downloading Angel One scrip master for tick sizes")
    response = requests.get(config["api_urls"]["master_json"], timeout=60)
    response.raise_for_status()
    ticks = {}
    for item in response.json():
        if item.get("exch_seg") != EXCHANGE_NSE:
            continue
        try:
            tick = float(item.get("tick_size")) / 100  # scrip master gives paise
        except (TypeError, ValueError):
            continue
        if tick > 0:
            ticks[str(item.get("token"))] = tick
    return ticks


class AngelOneClient:
    """Thin wrapper over the SmartAPI REST endpoints, authenticated with today's session."""

    def __init__(self, config=None):
        self.config = config or load_config()
        self.urls = self.config["api_urls"]
        self.host = self.urls["angelone_base_endpoint"]

        logger.info("Loading today's active session from database")
        jwt_token = load_login_response()["data"]["jwtToken"]
        self._headers = {
            "Authorization": f"Bearer {jwt_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-UserType": "USER",
            "X-SourceID": "WEB",
            "X-ClientLocalIP": self.config["network"]["client_local_ip"],
            "X-ClientPublicIP": get_public_ip(),
            "X-MACAddress": get_mac_address(),
            "X-PrivateKey": get_secret(self.config["angelone"]["api_key"], self.config),
        }
        # Minimum gap between call starts per endpoint path, so Angel One's rate limits are never hit
        self._min_gap = {
            self.urls[name]: float(gap)
            for name, gap in (self.config.get("api_rate_limits") or {}).items()
            if name in self.urls
        }
        self._last_call = {}

    # ------------------------------------------------------------------ http

    def _throttle(self, path):
        gap = self._min_gap.get(path)
        if not gap:
            return
        wait = self._last_call.get(path, 0) + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_call[path] = time.monotonic()

    def _request(self, method, path, body=None):
        self._throttle(path)
        conn = http.client.HTTPSConnection(self.host, timeout=15)
        try:
            conn.request(
                method, path,
                body=json.dumps(body) if body is not None else None,
                headers=self._headers,
            )
            res = conn.getresponse()
            raw = res.read().decode("utf-8")
        finally:
            conn.close()

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            message = f"{path}: HTTP {res.status}, non-JSON response: {raw[:200]}"
            if "exceeding access rate" in raw.lower():
                raise AngelOneRateLimitError(message)
            raise AngelOneError(message)
        if not payload.get("status"):
            raise AngelOneError(
                f"{path}: {payload.get('message')} "
                f"(errorcode={payload.get('errorcode')}, HTTP {res.status})",
                errorcode=payload.get("errorcode"),
            )
        return payload.get("data")

    def _read(self, method, path, body=None):
        """A safe-to-repeat request: retried on failure, backing off longer after a rate-limit reply."""
        for attempt in range(1, READ_RETRIES + 1):
            try:
                return self._request(method, path, body)
            except (AngelOneError, OSError) as e:
                if attempt == READ_RETRIES:
                    raise
                logger.warning("%s failed (attempt %d of %d): %s", path, attempt, READ_RETRIES, e)
                base = RATE_LIMIT_WAIT_SECONDS if isinstance(e, AngelOneRateLimitError) else READ_RETRY_WAIT_SECONDS
                time.sleep(base * attempt)

    # ---------------------------------------------------------------- orders

    def place_order(self, tradingsymbol, token, side, quantity, order_type=ORDER_MARKET,
                    price=0, trigger_price=0, variety=VARIETY_NORMAL):
        """Place one NSE intraday order and return its order id. Never retried."""
        body = {
            "variety": variety,
            "tradingsymbol": tradingsymbol,
            "symboltoken": str(token),
            "transactiontype": side,
            "exchange": EXCHANGE_NSE,
            "ordertype": order_type,
            "producttype": PRODUCT_INTRADAY,
            "duration": DURATION_DAY,
            "price": str(price),
            "triggerprice": str(trigger_price),
            "squareoff": "0",
            "stoploss": "0",
            "quantity": str(int(quantity)),
        }
        data = self._request(self.config["api_methods"]["POST"], self.urls["place_order_url"], body)
        order_id = (data or {}).get("orderid")
        if not order_id:
            raise AngelOneError(f"placeOrder returned no order id for {tradingsymbol}")
        logger.info(
            "Placed %s %s %s x%s (price=%s, trigger=%s, variety=%s): order %s",
            order_type, side, tradingsymbol, quantity, price, trigger_price, variety, order_id,
        )
        return order_id

    def cancel_order(self, order_id, variety=VARIETY_NORMAL):
        self._request(
            self.config["api_methods"]["POST"], self.urls["cancel_order_url"],
            {"variety": variety, "orderid": order_id},
        )
        logger.info("Cancel requested for order %s", order_id)

    def order_book(self):
        """Today's orders as {order_id: order dict}."""
        data = self._read(self.config["api_methods"]["GET"], self.urls["order_book_url"])
        return {o["orderid"]: o for o in (data or [])}

    # ----------------------------------------------------------- market data

    def quote(self, tokens, mode="FULL"):
        """Market quotes (mode LTP, OHLC or FULL) for NSE tokens, as {token: quote dict}."""
        tokens = [str(t) for t in tokens]
        quotes = {}
        for i in range(0, len(tokens), QUOTE_BATCH_SIZE):
            batch = tokens[i:i + QUOTE_BATCH_SIZE]
            data = self._read(
                self.config["api_methods"]["POST"], self.urls["market_quote_url"],
                {"mode": mode, "exchangeTokens": {EXCHANGE_NSE: batch}},
            )
            for q in (data or {}).get("fetched", []):
                quotes[str(q["symbolToken"])] = q
            for u in (data or {}).get("unfetched", []):
                logger.warning("Quote not fetched: %s", u)
        return quotes

    def ltp(self, tokens):
        """Last traded price per token, as {token: float}."""
        return {t: float(q["ltp"]) for t, q in self.quote(tokens, mode="LTP").items()}

    def candles(self, token, interval, from_dt, to_dt):
        """
        NSE candles between from_dt and to_dt (datetimes, IST) as a list of
        [timestamp, open, high, low, close, volume].
        """
        data = self._read(
            self.config["api_methods"]["POST"], self.urls["candle_data_url"],
            {
                "exchange": EXCHANGE_NSE,
                "symboltoken": str(token),
                "interval": interval,
                "fromdate": from_dt.strftime("%Y-%m-%d %H:%M"),
                "todate": to_dt.strftime("%Y-%m-%d %H:%M"),
            },
        )
        return data or []

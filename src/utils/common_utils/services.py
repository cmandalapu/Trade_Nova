import logging
import requests
import uuid
import socket
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from psycopg2 import sql
from psycopg2.extras import execute_values
from sql import sql_queries
from utils.common_utils.config_loader import load_config
from utils.common_utils.secrets_loader import get_secret
from utils.common_utils.db_connection import get_connection
from utils.common_utils.token_crypto import encrypt_token, decrypt_token
import json
import pandas as pd
from nsepython import nse_holidays

config = load_config()

IST = ZoneInfo("Asia/Kolkata")
SESSIONS_TABLE = "api_sessions"
MARKET_HOLIDAYS_TABLE = "market_holidays"
EQUITY_INTRADAY_TABLE = "equity_intraday"

# Keys of each trade dict passed to store_equity_intraday_trades, in the
# order of UPSERT_EQUITY_INTRADAY_TRADE's parameters (client_code is added here)
EQUITY_INTRADAY_FIELDS = (
    "symbol", "token", "side", "quantity", "turnover_cr", "body_ratio",
    "entry_order_id", "entry_price", "entry_time", "target_price",
    "stoploss_trigger", "target_order_id", "sl_order_id", "exit_price",
    "exit_time", "exit_reason", "gross_pnl",
)
HOLIDAY_REFRESH_INTERVAL = timedelta(days=1)

_logger = logging.getLogger(__name__)  # underscore: not exported by "import *"


def _sessions_table():
    """Fully-qualified, safely quoted <schema>.api_sessions identifier."""
    return sql.Identifier(config["postgress"]["schema"], SESSIONS_TABLE)


def _client_code():
    return get_secret(config["angelone"]["client_code"], config)

def get_public_ip():
    return requests.get(config["api_urls"]["public_ip_url"]).text

def get_mac_address():
    mac = uuid.getnode()
    return ':'.join(f'{(mac >> ele) & 0xff:02x}' for ele in range(40, -1, -8))

def store_login_response(response):
    """
    Save today's Angel One session tokens into <schema>.api_sessions.
    Re-running login on the same day replaces that day's row (upsert).
    Raises if the login itself failed, so nothing bad is ever stored.
    """
    response_body = json.loads(response.read().decode("utf-8"))
    data = response_body.get("data")
    if not response_body.get("status") or not data:
        raise RuntimeError(
            f"Login failed: {response_body.get('message')} "
            f"(errorcode={response_body.get('errorcode')})"
        )

    session_date = datetime.now(IST).date()
    # Angel One sessions are valid until midnight IST of the login day
    expires_at = datetime.combine(session_date + timedelta(days=1), time.min, tzinfo=IST)

    query = sql.SQL(sql_queries.UPSERT_LOGIN_SESSION).format(table=_sessions_table())

    with get_connection(config) as conn, conn.cursor() as cur:
        cur.execute(query, (
            _client_code(),
            session_date,
            encrypt_token(data["jwtToken"]),
            encrypt_token(data["refreshToken"]),
            encrypt_token(data.get("feedToken")),
            expires_at,
            socket.gethostname()[:50],
        ))


def load_login_response():
    """
    Return today's active session in the same shape Angel One's login API returns:
        {"data": {"jwtToken": ..., "refreshToken": ..., "feedToken": ...}}
    Raises if there is no active, unexpired session for today.
    """
    query = sql.SQL(sql_queries.SELECT_ACTIVE_SESSION).format(table=_sessions_table())

    with get_connection(config) as conn, conn.cursor() as cur:
        cur.execute(query, (_client_code(), datetime.now(IST).date()))
        row = cur.fetchone()

    if row is None:
        raise RuntimeError("No active Angel One session for today. Run login.py first.")

    jwt_token, refresh_token, feed_token = (decrypt_token(v) for v in row)
    return {"data": {"jwtToken": jwt_token, "refreshToken": refresh_token, "feedToken": feed_token}}


def deactivate_session():
    """Mark today's session inactive after a successful logout."""
    query = sql.SQL(sql_queries.DEACTIVATE_SESSION).format(table=_sessions_table())

    with get_connection(config) as conn, conn.cursor() as cur:
        cur.execute(query, (_client_code(), datetime.now(IST).date()))


def store_equity_intraday_trades(trades):
    """
    Save the day's equity intraday trades into <schema>.equity_intraday.
    `trades` is a list of dicts with the keys in EQUITY_INTRADAY_FIELDS.
    Re-saving a trade (same day and entry order id) updates its row.
    """
    if not trades:
        return
    table = sql.Identifier(config["postgress"]["schema"], EQUITY_INTRADAY_TABLE)
    query = sql.SQL(sql_queries.UPSERT_EQUITY_INTRADAY_TRADE).format(table=table)
    trade_date = datetime.now(IST).date()
    client_code = _client_code()
    rows = [(trade_date, client_code, *(t[k] for k in EQUITY_INTRADAY_FIELDS)) for t in trades]

    with get_connection(config) as conn, conn.cursor() as cur:
        cur.executemany(query, rows)
    _logger.info("Stored %d equity intraday trades in %s.%s",
                 len(rows), config["postgress"]["schema"], EQUITY_INTRADAY_TABLE)


def _holidays_table():
    """Fully-qualified, safely quoted <schema>.market_holidays identifier."""
    return sql.Identifier(config["postgress"]["schema"], MARKET_HOLIDAYS_TABLE)


def refresh_market_holidays(segment="CM"):
    """
    Fetch the current holiday list for `segment` from NSE and store it in
    <schema>.market_holidays. For each year NSE returns, the table is made to
    match NSE exactly (holidays NSE has withdrawn are deleted); other years are
    left untouched, so past years are kept. Raises if NSE cannot be reached.
    """
    holidays = nse_holidays("trading").get(segment) or []
    rows = [
        (segment,
         pd.to_datetime(h["tradingDate"], format="%d-%b-%Y").date(),
         (h.get("description") or "").strip() or None)
        for h in holidays
    ]
    if not rows:
        raise RuntimeError(f"NSE returned no holidays for segment {segment}")

    years = sorted({r[1].year for r in rows})
    dates = [r[1] for r in rows]
    table = _holidays_table()

    upsert = sql.SQL(sql_queries.UPSERT_MARKET_HOLIDAYS).format(table=table)
    delete_withdrawn = sql.SQL(sql_queries.DELETE_WITHDRAWN_HOLIDAYS).format(table=table)

    with get_connection(config) as conn, conn.cursor() as cur:
        execute_values(
            cur, upsert.as_string(conn), rows,
            template=sql_queries.HOLIDAY_ROW_TEMPLATE,
        )
        cur.execute(delete_withdrawn, (segment, years, dates))
    _logger.info("Stored %d %s holidays from NSE for %s", len(rows), segment, years)


def cash_market_holiday_list(segment="CM"):
    """
    Return the set of holiday dates for `segment` (default cash market) from
    <schema>.market_holidays. The table is refreshed from NSE first if it was
    last refreshed more than HOLIDAY_REFRESH_INTERVAL ago (or never). If NSE
    fails, a warning is logged and the dates already in the table are used.
    """
    table = _holidays_table()
    with get_connection(config) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL(sql_queries.SELECT_LAST_HOLIDAY_REFRESH).format(table=table),
            (segment,),
        )
        last_fetched = cur.fetchone()[0]

    if last_fetched is None or datetime.now(IST) - last_fetched > HOLIDAY_REFRESH_INTERVAL:
        try:
            refresh_market_holidays(segment)
        except Exception as e:
            _logger.warning(
                "Could not refresh %s holidays from NSE (last refresh: %s); using stored list: %s",
                segment, last_fetched, e,
            )

    with get_connection(config) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL(sql_queries.SELECT_HOLIDAY_DATES).format(table=table),
            (segment,),
        )
        return {row[0] for row in cur.fetchall()}


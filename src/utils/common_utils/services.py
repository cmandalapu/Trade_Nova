import requests
import uuid
import socket
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from psycopg2 import sql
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

    query = sql.SQL("""
        INSERT INTO {table}
            (client_code, session_date, jwt_token, refresh_token, feed_token,
             expires_at, is_active, source_host)
        VALUES (%s, %s, %s, %s, %s, %s, TRUE, %s)
        ON CONFLICT (client_code, session_date) DO UPDATE SET
            jwt_token     = EXCLUDED.jwt_token,
            refresh_token = EXCLUDED.refresh_token,
            feed_token    = EXCLUDED.feed_token,
            login_time    = NOW(),
            expires_at    = EXCLUDED.expires_at,
            is_active     = TRUE,
            source_host   = EXCLUDED.source_host
    """).format(table=_sessions_table())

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
    query = sql.SQL("""
        SELECT jwt_token, refresh_token, feed_token
        FROM {table}
        WHERE client_code = %s
          AND session_date = %s
          AND is_active
          AND (expires_at IS NULL OR expires_at > NOW())
    """).format(table=_sessions_table())

    with get_connection(config) as conn, conn.cursor() as cur:
        cur.execute(query, (_client_code(), datetime.now(IST).date()))
        row = cur.fetchone()

    if row is None:
        raise RuntimeError("No active Angel One session for today. Run login.py first.")

    jwt_token, refresh_token, feed_token = (decrypt_token(v) for v in row)
    return {"data": {"jwtToken": jwt_token, "refreshToken": refresh_token, "feedToken": feed_token}}


def deactivate_session():
    """Mark today's session inactive after a successful logout."""
    query = sql.SQL("""
        UPDATE {table}
        SET is_active = FALSE
        WHERE client_code = %s AND session_date = %s AND is_active
    """).format(table=_sessions_table())

    with get_connection(config) as conn, conn.cursor() as cur:
        cur.execute(query, (_client_code(), datetime.now(IST).date()))


def cash_market_holiday_list():
    holidays = nse_holidays("trading")
    holidays = holidays["CM"]
    cm_holiday_dates = {
    pd.to_datetime(h["tradingDate"], format="%d-%b-%Y").date()
    for h in holidays
    }
    return cm_holiday_dates


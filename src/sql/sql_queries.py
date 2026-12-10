"""
All SQL statements used by Trade_Nova, one variable per statement.

Placeholders:
  {table}  - filled in by the caller with a safely quoted <schema>.<table>
             identifier, via psycopg2: sql.SQL(QUERY).format(table=...)
  %s       - query parameters, passed separately to cur.execute()
             (never format values into the SQL text)

Tables are created manually on RDS; this file holds only the queries the code runs.
"""


# ---------------------------------------------------------------------------
# <schema>.api_sessions - Angel One login tokens, one row per client per day
# ---------------------------------------------------------------------------

# Save today's session; re-running login on the same day replaces that day's row.
# Params: client_code, session_date, jwt_token, refresh_token, feed_token, expires_at, source_host
UPSERT_LOGIN_SESSION = """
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
"""

# Today's active, unexpired session tokens.
# Params: client_code, session_date
SELECT_ACTIVE_SESSION = """
    SELECT jwt_token, refresh_token, feed_token
    FROM {table}
    WHERE client_code = %s
      AND session_date = %s
      AND is_active
      AND (expires_at IS NULL OR expires_at > NOW())
"""

# Mark today's session inactive after logout.
# Params: client_code, session_date
DEACTIVATE_SESSION = """
    UPDATE {table}
    SET is_active = FALSE
    WHERE client_code = %s AND session_date = %s AND is_active
"""


# ---------------------------------------------------------------------------
# <schema>.market_holidays - exchange trading holidays, refreshed from NSE
# ---------------------------------------------------------------------------

# Insert or update NSE holidays. Used with psycopg2.extras.execute_values:
# %s after VALUES is expanded to the row list, each row rendered with
# HOLIDAY_ROW_TEMPLATE. Row params: segment, holiday_date, description
UPSERT_MARKET_HOLIDAYS = """
    INSERT INTO {table} (segment, holiday_date, description, source, fetched_at)
    VALUES %s
    ON CONFLICT (segment, holiday_date) DO UPDATE SET
        description = EXCLUDED.description,
        source      = EXCLUDED.source,
        fetched_at  = EXCLUDED.fetched_at
"""
HOLIDAY_ROW_TEMPLATE = "(%s, %s, %s, 'NSE', NOW())"

# Remove holidays NSE no longer lists, only within the years NSE just returned.
# Params: segment, years (list of int), holiday dates NSE returned (list of date)
DELETE_WITHDRAWN_HOLIDAYS = """
    DELETE FROM {table}
    WHERE segment = %s
      AND source = 'NSE'
      AND EXTRACT(YEAR FROM holiday_date)::int = ANY(%s)
      AND NOT (holiday_date = ANY(%s))
"""

# When the holiday list for a segment was last refreshed from NSE (NULL if never).
# Params: segment
SELECT_LAST_HOLIDAY_REFRESH = """
    SELECT MAX(fetched_at) FROM {table} WHERE segment = %s
"""

# All stored holiday dates for a segment.
# Params: segment
SELECT_HOLIDAY_DATES = """
    SELECT holiday_date FROM {table} WHERE segment = %s
"""


# ---------------------------------------------------------------------------
# <schema>.equity_intraday - trades and P&L from eq_intraday_trading.py
# ---------------------------------------------------------------------------

# Save one trade; writing the same trade again (same day + entry order) updates it.
# Params: trade_date, client_code, symbol, token, side, quantity, turnover_cr,
#         body_ratio, entry_order_id, entry_price, entry_time, target_price,
#         stoploss_trigger, target_order_id, sl_order_id, exit_price, exit_time,
#         exit_reason, gross_pnl
UPSERT_EQUITY_INTRADAY_TRADE = """
    INSERT INTO {table}
        (trade_date, client_code, symbol, token, side, quantity, turnover_cr,
         body_ratio, entry_order_id, entry_price, entry_time, target_price,
         stoploss_trigger, target_order_id, sl_order_id, exit_price, exit_time,
         exit_reason, gross_pnl)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (trade_date, entry_order_id) DO UPDATE SET
        quantity         = EXCLUDED.quantity,
        entry_price      = EXCLUDED.entry_price,
        entry_time       = EXCLUDED.entry_time,
        target_price     = EXCLUDED.target_price,
        stoploss_trigger = EXCLUDED.stoploss_trigger,
        target_order_id  = EXCLUDED.target_order_id,
        sl_order_id      = EXCLUDED.sl_order_id,
        exit_price       = EXCLUDED.exit_price,
        exit_time        = EXCLUDED.exit_time,
        exit_reason      = EXCLUDED.exit_reason,
        gross_pnl        = EXCLUDED.gross_pnl
"""

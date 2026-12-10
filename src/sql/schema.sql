-- Trade_Nova database schema (Postgres on AWS RDS).
-- All tables live in the schema named by postgress.schema in config.yml ("trading").
-- Every statement is safe to re-run.

CREATE SCHEMA IF NOT EXISTS trading;


-- ---------------------------------------------------------------------------
-- api_sessions: Angel One login tokens, one row per client per day.
-- Used by services.store_login_response / load_login_response / deactivate_session.
-- TODO: this table already exists on RDS but was created by hand; paste its
-- real definition here (psql: \d+ trading.api_sessions, or
-- pg_dump --schema-only -t trading.api_sessions) so this file stays complete.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS trading.api_sessions (
    session_id      BIGSERIAL PRIMARY KEY,
    client_code     VARCHAR(20)  NOT NULL,          -- your Angel One client ID
    session_date    DATE         NOT NULL DEFAULT (NOW() AT TIME ZONE 'Asia/Kolkata')::date,
    jwt_token       TEXT         NOT NULL,          -- used in Authorization header
    refresh_token   TEXT         NOT NULL,
    feed_token      TEXT,                           -- for WebSocket market feed
    login_time      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    expires_at      TIMESTAMPTZ,                    -- when the session stops working
    is_active       BOOLEAN      NOT NULL DEFAULT TRUE,
    source_host     VARCHAR(50),                    -- e.g. EC2 hostname, useful for debugging
    remarks         TEXT,
    CONSTRAINT uq_client_day UNIQUE (client_code, session_date)
);

-- ---------------------------------------------------------------------------
-- market_holidays: exchange trading holidays, refreshed from NSE at most once a day.
-- Used by services.cash_market_holiday_list / refresh_market_holidays.
-- Past years are kept, so look-backs across a year boundary still work.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS trading.market_holidays (
    segment       VARCHAR(10)  NOT NULL,              -- NSE segment code, 'CM' = cash market
    holiday_date  DATE         NOT NULL,
    description   TEXT,                               -- e.g. 'Republic Day'
    source        VARCHAR(20)  NOT NULL DEFAULT 'NSE',
    fetched_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW(), -- last time NSE confirmed this row
    PRIMARY KEY (segment, holiday_date)
);

-- Grant the application user access (replace <app_user> with the script's DB user):
-- GRANT SELECT, INSERT, UPDATE, DELETE ON trading.market_holidays TO <app_user>;


-- ---------------------------------------------------------------------------
-- equity_intraday: one row per trade taken by eq_intraday_trading.py, with P&L.
-- Used by services.store_equity_intraday_trades.
-- gross_pnl is before brokerage and taxes.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS trading.equity_intraday (
    trade_id          BIGSERIAL     PRIMARY KEY,
    trade_date        DATE          NOT NULL,
    client_code       VARCHAR(20)   NOT NULL,
    symbol            VARCHAR(50)   NOT NULL,          -- e.g. RELIANCE-EQ
    token             VARCHAR(20)   NOT NULL,          -- Angel One symbol token
    side              VARCHAR(4)    NOT NULL,          -- entry side: BUY = long, SELL = short
    quantity          INTEGER       NOT NULL,          -- filled quantity
    turnover_cr       NUMERIC(14,2),                   -- from the daily stock list; used to rank picks
    body_ratio        NUMERIC(6,4),                    -- signal candle |close-open| / (high-low)
    entry_order_id    VARCHAR(30)   NOT NULL,
    entry_price       NUMERIC(12,2) NOT NULL,          -- average fill price
    entry_time        TIMESTAMPTZ,
    target_price      NUMERIC(12,2),
    stoploss_trigger  NUMERIC(12,2),
    target_order_id   VARCHAR(30),
    sl_order_id       VARCHAR(30),
    exit_price        NUMERIC(12,2),                   -- weighted average of all exit fills
    exit_time         TIMESTAMPTZ,                     -- when the script saw the trade close
    exit_reason       VARCHAR(100),                    -- TARGET, STOPLOSS, TIME_SQUARE_OFF, ...
    gross_pnl         NUMERIC(14,2),
    created_at        TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_equity_intraday_entry UNIQUE (trade_date, entry_order_id)
);

-- GRANT SELECT, INSERT, UPDATE ON trading.equity_intraday TO <app_user>;
-- GRANT USAGE ON SEQUENCE trading.equity_intraday_trade_id_seq TO <app_user>;

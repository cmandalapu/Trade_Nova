"""
Equity intraday opening-candle strategy (Angel One, NSE, INTRADAY product).

1. Load today's stock list from S3 (written by list_intraday_stocks.py).
2. At gap_check_time (9:16) drop stocks that opened >= max_gap_pct above or
   below yesterday's close.
3. At entry_time (just after 9:20) read the 9:15-9:20 candle: BUY at market if it
   is green with a good body, SELL at market if it is red with a good body.
   "Good body" = |close - open| >= min_body_ratio x (high - low).
   At most max_trades stocks are traded, highest turnover_cr (from the CSV) first.
4. Each trade is done in turn: market entry, wait for the fill, then its
   target = entry +/- target_points (LIMIT order) and stop = entry -/+ stoploss_points
   (SL-limit order). When one fills the other is cancelled.
5. Anything still open at square_off_time (10:00) is squared off at market.
6. If LTP goes past the stop and the SL order has still not filled after
   sl_grace_seconds (e.g. a spike jumped through the SL limit price), the SL
   order is cancelled and the position is closed at market.

Run after login.py, before 9:15 IST. Places LIVE orders.
"""
import io
import logging
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as dtime
from zoneinfo import ZoneInfo

import boto3
import pandas as pd
from botocore.exceptions import ClientError

from utils.common_utils.cautionary_blocklist import add_to_blocklist
from utils.common_utils.config_loader import load_config
from utils.common_utils.services import store_equity_intraday_trades
from utils.logger_utils.logger_utils import setup_logging
from utils.order_utils.order_utils import (
    BUY, DEFAULT_TICK_SIZE, ERROR_CAUTIONARY_LISTING, ORDER_FINAL_STATUSES, ORDER_LIMIT,
    ORDER_MARKET, ORDER_STOPLOSS_LIMIT, SELL, VARIETY_NORMAL, VARIETY_STOPLOSS,
    AngelOneClient, AngelOneError, load_nse_tick_sizes, opposite_side, round_to_tick,
)

logger = logging.getLogger(__name__)

config = load_config()
params = config["eq_intraday_strategy_params"]

IST = ZoneInfo("Asia/Kolkata")
CANDLE_MINUTES = {"ONE_MINUTE": 1, "THREE_MINUTE": 3, "FIVE_MINUTE": 5,
                  "TEN_MINUTE": 10, "FIFTEEN_MINUTE": 15}
CANDLE_FETCH_ATTEMPTS = 5       # the just-closed candle can take a few seconds to appear
CANCEL_SETTLE_SECONDS = 10      # wait for cancelled orders to reach a final status


@dataclass
class Trade:
    name: str
    token: str
    tradingsymbol: str
    side: str                   # entry side: BUY (long) or SELL (short)
    qty: int
    tick: float
    body_ratio: float
    turnover_cr: float
    entry_order_id: str = None
    entry_price: float = None
    entry_time: datetime = None
    exit_time: datetime = None   # when the script saw the trade close
    target_price: float = None
    sl_trigger: float = None
    target_order_id: str = None
    sl_order_id: str = None
    exit_orders: dict = field(default_factory=dict)  # order_id -> (variety, side)
    sl_breached_since: float = None                  # time.monotonic() when LTP first crossed the stop
    closed: bool = False
    exit_reason: str = None

    @property
    def exit_side(self):
        return opposite_side(self.side)

    def stop_hit(self, ltp):
        return ltp <= self.sl_trigger if self.side == BUY else ltp >= self.sl_trigger

    def target_hit(self, ltp):
        return ltp >= self.target_price if self.side == BUY else ltp <= self.target_price


# ---------------------------------------------------------------- helpers

def now_ist():
    return datetime.now(IST)


def at_today(hhmm):
    """Today's datetime (IST) for an 'HH:MM' or 'HH:MM:SS' config value."""
    return datetime.combine(now_ist().date(), dtime.fromisoformat(hhmm), tzinfo=IST)


def wait_until(target, label):
    remaining = (target - now_ist()).total_seconds()
    if remaining <= 0:
        return
    logger.info("Waiting %.0fs until %s (%s)", remaining, target.strftime("%H:%M:%S"), label)
    while (remaining := (target - now_ist()).total_seconds()) > 0:
        time.sleep(min(remaining, 30))


def filled_qty(order):
    try:
        return int(float(order.get("filledshares") or 0))
    except (TypeError, ValueError):
        return 0


def avg_price(order):
    try:
        return float(order.get("averageprice") or 0)
    except (TypeError, ValueError):
        return 0.0


def status_of(order):
    return str((order or {}).get("status", "")).lower()


def wait_for_final(client, order_ids, timeout):
    """
    Poll the order book until every order is complete/rejected/cancelled or timeout passes.
    A failed order-book read is logged and polled again, never raised: the caller
    gets the last book that was read ({} if none was), and must check that its
    orders are in it before trusting what it says.
    """
    deadline = time.monotonic() + timeout
    book = {}
    while True:
        try:
            book = client.order_book()
        except (AngelOneError, OSError) as e:
            logger.warning("Order book read failed while waiting for %s: %s", order_ids, e)
        else:
            if all(status_of(book.get(o)) in ORDER_FINAL_STATUSES for o in order_ids):
                return book
        if time.monotonic() >= deadline:
            return book
        time.sleep(params["poll_interval_seconds"])


# ------------------------------------------------------------ 1. stock list

def load_stock_list():
    """Today's intraday stock list from S3, or an empty DataFrame if there is none."""
    out_cfg = config["output"]
    bucket = out_cfg["s3_bucket"]
    key = (f"{out_cfg['intraday_stocks_prefix'].strip('/')}/"
           f"{now_ist().strftime('%Y-%m-%d')}/{out_cfg['intraday_stocks_file_name']}")
    s3 = boto3.client("s3", region_name=config["aws"]["region"])
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            logger.info("No stock list at s3://%s/%s (holiday, or list_intraday_stocks.py not run)",
                        bucket, key)
            return pd.DataFrame()
        raise
    df = pd.read_csv(io.BytesIO(body), dtype={"token": str})
    df["name"] = df["name"].astype(str).str.strip().str.upper()
    df["token"] = df["token"].astype(str).str.strip()
    df["turnover_cr"] = pd.to_numeric(df["turnover_cr"], errors="coerce").fillna(0)
    logger.info("Loaded %d stocks from s3://%s/%s", len(df), bucket, key)
    return df[["name", "token", "turnover_cr"]].drop_duplicates(subset="token")


# --------------------------------------------------------------- 2. gap check

def drop_gap_stocks(client, stocks):
    """Keep stocks whose open is within max_gap_pct of yesterday's close."""
    max_gap = params["max_gap_pct"]
    quotes = client.quote(stocks["token"].tolist(), mode="FULL")
    keep = []
    for row in stocks.itertuples(index=False):
        q = quotes.get(row.token)
        if q is None:
            logger.warning("%s: no quote, dropped", row.name)
            continue
        day_open, prev_close = float(q.get("open") or 0), float(q.get("close") or 0)
        if prev_close <= 0:
            logger.warning("%s: no previous close in quote (prev close=%s), dropped", row.name, prev_close)
            continue
        if day_open <= 0:
            logger.info("%s: not traded yet at gap check (no open price), dropped", row.name)
            continue
        gap_pct = (day_open - prev_close) / prev_close * 100
        if abs(gap_pct) >= max_gap:
            logger.info("%s: gap %.2f%% (open %.2f, prev close %.2f), dropped",
                        row.name, gap_pct, day_open, prev_close)
            continue
        keep.append(row.token)
    result = stocks[stocks["token"].isin(keep)]
    logger.info("%d of %d stocks left after %s%% gap filter", len(result), len(stocks), max_gap)
    return result


# ------------------------------------------------------------- 3. signals

def fetch_signal_candle(client, token, start, end):
    """The candle starting at `start` as (open, high, low, close), or None."""
    for attempt in range(1, CANDLE_FETCH_ATTEMPTS + 1):
        rows = client.candles(token, params["candle_interval"], start, end)  # rate-limited by the client
        for ts, o, h, l, c, *_ in rows:
            if datetime.fromisoformat(ts).astimezone(IST) == start:
                return float(o), float(h), float(l), float(c)
        if attempt < CANDLE_FETCH_ATTEMPTS:
            time.sleep(2)
    return None


def find_signals(client, stocks, ticks):
    """Build a Trade for each stock whose signal candle is a good green (BUY) or red (SELL) candle."""
    start = at_today(params["signal_candle_start"])
    end = start + timedelta(minutes=CANDLE_MINUTES[params["candle_interval"]])
    min_ratio = params["min_body_ratio"]

    signals = []
    for row in stocks.itertuples(index=False):
        try:
            candle = fetch_signal_candle(client, row.token, start, end)
        except AngelOneError as e:
            logger.warning("%s: candle fetch failed, skipped: %s", row.name, e)
            continue
        if candle is None:
            logger.warning("%s: no %s candle returned, skipped", row.name, start.strftime("%H:%M"))
            continue
        o, h, l, c = candle
        if h <= l or c == o:
            logger.info("%s: flat candle (O %.2f H %.2f L %.2f C %.2f), no trade", row.name, o, h, l, c)
            continue
        ratio = abs(c - o) / (h - l)
        side = BUY if c > o else SELL
        colour = "green" if side == BUY else "red"
        if ratio < min_ratio:
            logger.info("%s: %s candle body %.0f%% < %.0f%%, no trade (O %.2f H %.2f L %.2f C %.2f)",
                        row.name, colour, ratio * 100, min_ratio * 100, o, h, l, c)
            continue
        logger.info("%s: %s candle body %.0f%% -> %s signal (O %.2f H %.2f L %.2f C %.2f)",
                    row.name, colour, ratio * 100, side, o, h, l, c)
        signals.append(Trade(
            name=row.name, token=row.token, tradingsymbol=f"{row.name}-EQ",
            side=side, qty=int(params["quantity"]),
            tick=ticks.get(row.token, DEFAULT_TICK_SIZE), body_ratio=ratio,
            turnover_cr=float(row.turnover_cr),
        ))

    # Highest turnover first; the list is walked in this order until max_trades are filled
    signals.sort(key=lambda t: t.turnover_cr, reverse=True)
    logger.info("%d signals by turnover: %s", len(signals),
                ", ".join(f"{t.name} {t.side} ({t.turnover_cr:.2f} Cr)" for t in signals))
    return signals


# --------------------------------------------------------- 3b. market entry

def enter_trade(client, t):
    """
    Place the market entry order and wait for its fill. Returns True if anything filled.
    Raises AngelOneError if the entry was placed but its fill could not be read
    from the order book: the caller must then treat the position as possibly open.
    """
    try:
        t.entry_order_id = client.place_order(t.tradingsymbol, t.token, t.side, t.qty, ORDER_MARKET)
    except AngelOneError as e:
        if e.errorcode == ERROR_CAUTIONARY_LISTING:
            logger.warning("%s: refused, exchange cautionary listing (%s); skipped and blocklisted",
                           t.name, e.errorcode)
            try:
                add_to_blocklist(config, t.name, now_ist().date())
            except Exception:
                logger.exception("%s: could not update cautionary blocklist", t.name)
        else:
            logger.error("%s: entry order failed: %s", t.name, e)
        return False

    book = wait_for_final(client, [t.entry_order_id], params["fill_timeout_seconds"])
    if t.entry_order_id not in book:
        raise AngelOneError(f"{t.name}: cannot read entry order {t.entry_order_id} from order book")
    if status_of(book.get(t.entry_order_id)) not in ORDER_FINAL_STATUSES:
        logger.warning("%s: entry order %s not filled in %ss, cancelling",
                       t.name, t.entry_order_id, params["fill_timeout_seconds"])
        try:
            client.cancel_order(t.entry_order_id, VARIETY_NORMAL)
        except AngelOneError as e:
            logger.warning("%s: cancel of entry order %s failed: %s", t.name, t.entry_order_id, e)
        book = wait_for_final(client, [t.entry_order_id], CANCEL_SETTLE_SECONDS)
        if t.entry_order_id not in book:
            raise AngelOneError(f"{t.name}: cannot read entry order {t.entry_order_id} after cancel")

    order = book.get(t.entry_order_id, {})
    qty = filled_qty(order)
    if qty <= 0:
        logger.error("%s: entry order %s not filled (status=%s, reason=%s)",
                     t.name, t.entry_order_id, status_of(order), order.get("text"))
        return False
    if qty != t.qty:
        logger.warning("%s: entry partly filled, %d of %d", t.name, qty, t.qty)
    t.qty = qty
    t.entry_price = avg_price(order)
    t.entry_time = now_ist()
    logger.info("%s: %s %d @ %.2f (order %s)", t.name, t.side, t.qty, t.entry_price, t.entry_order_id)
    return True


# ----------------------------------------------------- 4. target + stop-loss

def place_exit_orders(client, t):
    """Place the target LIMIT and stop-loss SL-LIMIT orders for a filled trade."""
    direction = 1 if t.side == BUY else -1
    t.target_price = round_to_tick(t.entry_price + direction * params["target_points"], t.tick)
    t.sl_trigger = round_to_tick(t.entry_price - direction * params["stoploss_points"], t.tick)
    sl_limit = round_to_tick(t.sl_trigger - direction * params["sl_limit_buffer_points"], t.tick)
    logger.info("%s: target %.2f, stop trigger %.2f (limit %.2f)", t.name, t.target_price, t.sl_trigger, sl_limit)

    try:
        t.target_order_id = client.place_order(
            t.tradingsymbol, t.token, t.exit_side, t.qty, ORDER_LIMIT, price=t.target_price)
        t.exit_orders[t.target_order_id] = (VARIETY_NORMAL, t.exit_side)
    except AngelOneError as e:
        logger.error("%s: target order failed, target will be watched on LTP instead: %s", t.name, e)

    try:
        t.sl_order_id = client.place_order(
            t.tradingsymbol, t.token, t.exit_side, t.qty, ORDER_STOPLOSS_LIMIT,
            price=sl_limit, trigger_price=t.sl_trigger, variety=VARIETY_STOPLOSS)
        t.exit_orders[t.sl_order_id] = (VARIETY_STOPLOSS, t.exit_side)
    except AngelOneError as e:
        logger.error("%s: stop-loss order failed, stop will be watched on LTP instead: %s", t.name, e)


# ------------------------------------------------------------ exit handling

def close_trade(client, t, reason, book=None):
    """
    Cancel this trade's pending exit orders, then close whatever is still open
    at market. Works out the open quantity from actual fills, so a target or
    stop that fills while being cancelled is never doubled up.
    `book` is an order book just read by the caller; without one it is fetched.
    """
    if book is None:
        book = client.order_book()
    pending = [oid for oid in t.exit_orders if status_of(book.get(oid)) not in ORDER_FINAL_STATUSES]
    for oid in pending:
        try:
            client.cancel_order(oid, t.exit_orders[oid][0])
        except AngelOneError as e:
            logger.warning("%s: cancel of order %s failed (it may have just filled): %s", t.name, oid, e)
    if pending:
        book = wait_for_final(client, pending, CANCEL_SETTLE_SECONDS)
        still_open = [oid for oid in pending if status_of(book.get(oid)) not in ORDER_FINAL_STATUSES]
        if still_open:
            logger.critical("%s: exit orders %s still open after cancel; CHECK POSITION MANUALLY",
                            t.name, still_open)
            t.closed, t.exit_reason, t.exit_time = True, f"{reason} (MANUAL CHECK NEEDED)", now_ist()
            return

    held = held_qty(t, book)
    if held is None:
        logger.critical("%s: entry order %s not found in order book; CHECK POSITION MANUALLY",
                        t.name, t.entry_order_id)
        t.closed, t.exit_reason, t.exit_time = True, f"{reason} (MANUAL CHECK NEEDED)", now_ist()
        return
    open_qty = held - exited_qty(t, book)
    if open_qty != 0:
        side = t.exit_side if open_qty > 0 else t.side
        if open_qty < 0:
            logger.error("%s: exited %d more than held; buying/selling back the excess", t.name, -open_qty)
        try:
            oid = client.place_order(t.tradingsymbol, t.token, side, abs(open_qty), ORDER_MARKET)
            t.exit_orders[oid] = (VARIETY_NORMAL, side)
            book = wait_for_final(client, [oid], params["fill_timeout_seconds"])
            if status_of(book.get(oid)) != "complete":
                logger.critical("%s: market exit %s not complete (status=%s, reason=%s); CLOSE MANUALLY",
                                t.name, oid, status_of(book.get(oid)), book.get(oid, {}).get("text"))
                reason = f"{reason} (MANUAL CHECK NEEDED)"
        except AngelOneError as e:
            logger.critical("%s: market exit failed: %s; CLOSE POSITION MANUALLY", t.name, e)
            reason = f"{reason} (MANUAL CHECK NEEDED)"

    t.closed, t.exit_reason, t.exit_time = True, reason, now_ist()
    logger.info("%s: closed (%s)", t.name, reason)


def held_qty(t, book):
    """
    Quantity actually bought/sold by the entry order, read from the order book so a
    trade whose entry fill was never confirmed (emergency exit) is not over-closed.
    None if the entry order is unknown: then nothing may be sent blind.
    """
    if t.entry_order_id and t.entry_order_id in book:
        return filled_qty(book[t.entry_order_id])
    return None


def exited_qty(t, book):
    """Net quantity closed so far by this trade's exit orders."""
    qty = 0
    for oid, (_, side) in t.exit_orders.items():
        q = filled_qty(book.get(oid, {}))
        qty += q if side == t.exit_side else -q
    return qty


def check_trade(client, t, book, ltp):
    """One monitoring step for an open trade."""
    target_order, sl_order = book.get(t.target_order_id), book.get(t.sl_order_id)

    if status_of(target_order) == "complete":
        return close_trade(client, t, "TARGET", book)
    if status_of(sl_order) == "complete":
        return close_trade(client, t, "STOPLOSS", book)
    if ltp is None:
        return

    sl_live = status_of(sl_order) not in ORDER_FINAL_STATUSES if sl_order else False
    target_live = status_of(target_order) not in ORDER_FINAL_STATUSES if target_order else False

    # 6. LTP past the stop but the SL order has not filled: give it a few seconds, then go market
    if t.stop_hit(ltp):
        if not sl_live:
            return close_trade(client, t, f"STOPLOSS_MARKET (no live SL order, LTP {ltp:.2f})", book)
        if t.sl_breached_since is None:
            t.sl_breached_since = time.monotonic()
            logger.warning("%s: LTP %.2f past stop %.2f, SL order %s status=%s",
                           t.name, ltp, t.sl_trigger, t.sl_order_id, status_of(sl_order))
        elif time.monotonic() - t.sl_breached_since >= params["sl_grace_seconds"]:
            return close_trade(client, t, f"STOPLOSS_MARKET (SL not filled, LTP {ltp:.2f})", book)
        return
    t.sl_breached_since = None

    if t.target_hit(ltp) and not target_live:
        close_trade(client, t, f"TARGET_MARKET (no live target order, LTP {ltp:.2f})", book)


def monitor(client, trades):
    """Watch open trades until all are closed, then square off at square_off_time."""
    square_off_at = at_today(params["square_off_time"])
    while any(not t.closed for t in trades):
        if now_ist() >= square_off_at:
            logger.info("Square-off time %s reached", params["square_off_time"])
            for t in trades:
                if not t.closed:
                    close_trade(client, t, "TIME_SQUARE_OFF")
            break
        try:
            book = client.order_book()
            open_trades = [t for t in trades if not t.closed]
            ltps = client.ltp([t.token for t in open_trades])
            for t in open_trades:
                check_trade(client, t, book, ltps.get(t.token))
        except Exception:
            # Keep watching: broker-side target/SL orders still protect the positions
            logger.exception("Monitoring step failed; retrying")
        time.sleep(params["poll_interval_seconds"])


def record_results(client, trades):
    """
    Work out each trade's exit price and P&L from the order book, log a summary,
    and save one row per trade to <schema>.equity_intraday.
    A database failure is logged, not raised: the SUMMARY log lines keep the result.
    """
    book = client.order_book()
    rows, total = [], 0.0
    for t in trades:
        entry = book.get(t.entry_order_id, {})
        if t.entry_price is None and filled_qty(entry) > 0:
            # Entry fill never confirmed during the run (emergency exit): take it from the book
            t.qty, t.entry_price = filled_qty(entry), avg_price(entry)
        fills = [(filled_qty(book.get(oid, {})), avg_price(book.get(oid, {})))
                 for oid, (_, side) in t.exit_orders.items() if side == t.exit_side]
        qty = sum(q for q, _ in fills)
        exit_price = sum(q * p for q, p in fills) / qty if qty else None
        direction = 1 if t.side == BUY else -1
        pnl = (direction * (exit_price - t.entry_price) * min(qty, t.qty)
               if exit_price and t.entry_price else None)
        total += pnl or 0.0
        logger.info("SUMMARY %s %s %d: entry %s exit %s P&L %s [%s]",
                    t.name, t.side, t.qty, f"{t.entry_price:.2f}" if t.entry_price else "-",
                    f"{exit_price:.2f}" if exit_price else "-",
                    f"{pnl:.2f}" if pnl is not None else "-", t.exit_reason or "OPEN")
        if t.entry_price is None:
            logger.warning("%s: no entry fill found; not saved to the database", t.name)
            continue
        rows.append({
            "symbol": t.tradingsymbol, "token": t.token, "side": t.side, "quantity": t.qty,
            "turnover_cr": round(t.turnover_cr, 2), "body_ratio": round(t.body_ratio, 4),
            "entry_order_id": t.entry_order_id, "entry_price": t.entry_price,
            "entry_time": t.entry_time, "target_price": t.target_price,
            "stoploss_trigger": t.sl_trigger, "target_order_id": t.target_order_id,
            "sl_order_id": t.sl_order_id,
            "exit_price": round(exit_price, 2) if exit_price else None,
            "exit_time": t.exit_time, "exit_reason": t.exit_reason or "OPEN",
            "gross_pnl": round(pnl, 2) if pnl is not None else None,
        })
    logger.info("SUMMARY total P&L (before charges): %.2f across %d trades", total, len(trades))

    try:
        store_equity_intraday_trades(rows)
    except Exception:
        logger.exception("Could not save trades to the database; see SUMMARY lines above")


# ------------------------------------------------------------------- main

def main():
    stocks = load_stock_list()
    if stocks.empty:
        return

    client = AngelOneClient(config)  # fails early if login.py has not run today
    ticks = load_nse_tick_sizes(config)

    wait_until(at_today(params["gap_check_time"]), "gap check")
    stocks = drop_gap_stocks(client, stocks)
    if stocks.empty:
        logger.info("No stocks left after gap filter; no trades today")
        return

    wait_until(at_today(params["entry_time"]), "entry signal")
    if now_ist() > at_today(params["latest_entry_time"]):
        logger.warning("Past latest entry time %s; no trades placed", params["latest_entry_time"])
        return

    signals = find_signals(client, stocks, ticks)
    if not signals:
        logger.info("No entry signals; no trades today")
        return
    if now_ist() > at_today(params["latest_entry_time"]):
        logger.warning("Signals ready after latest entry time %s; no trades placed", params["latest_entry_time"])
        return

    trades = []
    try:
        # One trade at a time: entry -> fill -> its target and stop-loss, then the next stock.
        # A stock whose entry fails or does not fill is skipped and the next one is tried.
        # The trade is listed before its entry is placed, so if anything fails mid-entry
        # the emergency square-off below still covers it.
        for t in signals:
            if len(trades) >= params["max_trades"]:
                break
            if now_ist() > at_today(params["latest_entry_time"]):
                logger.warning("Past latest entry time %s; no more entries", params["latest_entry_time"])
                break
            trades.append(t)
            if enter_trade(client, t):
                place_exit_orders(client, t)
            else:
                trades.remove(t)
        if not trades:
            logger.info("No entry orders filled")
            return
        monitor(client, trades)
    except BaseException:
        logger.exception("Strategy stopped unexpectedly; squaring off open trades")
        for t in trades:
            if not t.closed:
                try:
                    close_trade(client, t, "EMERGENCY_EXIT")
                except Exception:
                    logger.critical("%s: emergency exit failed; CLOSE POSITION MANUALLY", t.name, exc_info=True)
        if trades:
            try:
                record_results(client, trades)
            except Exception:
                logger.exception("Could not record results after emergency exit")
        raise
    record_results(client, trades)


if __name__ == '__main__':
    logger = setup_logging("eq_intraday_trading")
    try:
        main()
    except Exception:
        logger.exception("eq_intraday_trading failed")
        sys.exit(1)

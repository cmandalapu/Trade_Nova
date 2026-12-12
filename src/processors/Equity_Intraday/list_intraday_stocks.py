import logging
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
import pandas as pd
import requests
from nsepython import NSEEndpointError, get_bhavcopy, nsefetch

from utils.common_utils.cautionary_blocklist import blocked_names
from utils.common_utils.config_loader import load_config
from utils.common_utils.services import cash_market_holiday_list
from utils.logger_utils.logger_utils import setup_logging

logger = logging.getLogger(__name__)

config = load_config()
params = config["atr_strategy_params"]

BHAVCOPY_DATE_FORMAT = "%d-%b-%Y"  # e.g. 02-Dec-2026
IST = ZoneInfo("Asia/Kolkata")
BHAVCOPY_ATTEMPTS = 3          # tries per day before giving up on a non-404 error
BHAVCOPY_RETRY_WAIT_SECONDS = 5  # wait 5s, then 10s, between tries
MAX_EXTRA_LOOKBACK_DAYS = 15   # calendar days allowed beyond N for weekends and holidays
NSE_SURVEILLANCE_URLS = {      # NSE surveillance lists: brokers often refuse intraday orders in these
    "ASM": "https://www.nseindia.com/api/reportASM",
    "GSM": "https://www.nseindia.com/api/reportGSM",
    "ESM": "https://www.nseindia.com/api/reportESM",
}


def download_master_json():
    logger.info("Downloading Angel One scrip master")
    response = requests.get(config["api_urls"]["master_json"], timeout=60)
    response.raise_for_status()
    return response.json()


def fetch_bhavcopy(dt):
    """
    Download the NSE bhavcopy for dt (DD-MM-YYYY).
    Returns None if NSE has no file for that day (HTTP 404), which means the
    market was closed. Any other failure (blocked, timeout, ...) is retried
    and then raised: we cannot tell whether that day was a trading day.
    """
    for attempt in range(1, BHAVCOPY_ATTEMPTS + 1):
        try:
            df = get_bhavcopy(dt)
        except NSEEndpointError as e:
            if "HTTP 404" in str(e):
                return None
            error = e
        except Exception as e:
            error = e
        else:
            return df if not df.empty else None
        logger.warning("Bhavcopy download for %s failed (attempt %d of %d): %s",
                       dt, attempt, BHAVCOPY_ATTEMPTS, error)
        if attempt < BHAVCOPY_ATTEMPTS:
            time.sleep(BHAVCOPY_RETRY_WAIT_SECONDS * attempt)
    raise RuntimeError(f"Could not download bhavcopy for {dt}") from error


def is_market_open(today, holidays):
    """True if today is a weekday and not a stored NSE cash-market holiday."""
    if today.weekday() >= 5:
        logger.info("Market closed today (%s, weekend), no stock list generated", today)
        return False
    if today in holidays:
        logger.info("Market closed today (%s, NSE holiday), no stock list generated", today)
        return False
    if not any(d.year == today.year for d in holidays):
        logger.warning(
            "No %d holidays stored in the database; cannot confirm today (%s) is a "
            "trading day, continuing as if it is", today.year, today,
        )
    return True


def load_nse_bhavcopy(today, holidays):
    """
    Load the bhavcopies of the last N trading days before today (N = atr_pct_check_days).
    Walking back from yesterday, weekends and stored NSE holidays are skipped.
    As a safety net (e.g. holidays from a year not yet in the database), any
    other day NSE has no bhavcopy for is also treated as a market holiday.
    """
    check_days = params["atr_pct_check_days"]
    max_lookback = check_days + MAX_EXTRA_LOOKBACK_DAYS

    dfs = []
    curr_date = today
    for _ in range(max_lookback):
        if len(dfs) == check_days:
            break
        curr_date -= timedelta(days=1)
        if curr_date.weekday() >= 5 or curr_date in holidays:
            continue
        dt = curr_date.strftime("%d-%m-%Y")
        df = fetch_bhavcopy(dt)
        if df is None:
            logger.warning("No bhavcopy for %s and it is not a stored holiday; treating it as one", dt)
            continue
        df.columns = df.columns.str.strip().str.lower()
        df = df[df["series"].astype(str).str.strip() == "EQ"].copy()
        dfs.append(df)
        logger.info("Loaded bhavcopy for %s (%d EQ rows)", dt, len(df))

    if len(dfs) < check_days:
        raise RuntimeError(
            f"Found only {len(dfs)} of {check_days} trading days in the last {max_lookback} calendar days"
        )

    final_df = pd.concat(dfs, ignore_index=True)
    final_df["symbol"] = final_df["symbol"].astype(str).str.strip().str.upper()
    final_df["date1"] = pd.to_datetime(final_df["date1"].astype(str).str.strip(), format=BHAVCOPY_DATE_FORMAT)
    numeric_cols = ["prev_close", "close_price", "ttl_trd_qnty", "turnover_lacs"]
    for col in numeric_cols:
        final_df[col] = pd.to_numeric(final_df[col].astype(str).str.strip(), errors="coerce")
    final_df = final_df.dropna(subset=numeric_cols)
    final_df = final_df[final_df["prev_close"] > 0].copy()
    # Close-to-close move: how much the day closed above/below the previous day's close
    final_df["pct_move"] = (final_df["close_price"] - final_df["prev_close"]) / final_df["prev_close"] * 100
    return final_df.sort_values(by="date1").reset_index(drop=True)


def filter_nse_stocks(data):
    filtered = [
        {
            "symbol": item.get("symbol"),
            "name": item.get("name"),
            "token": item.get("token"),
            "exchange": item.get("exch_seg"),
            "instrument_type": item.get("instrumenttype"),
            "lot_size": item.get("lotsize"),
            "strike_price": float(item.get("strike", 0)),  # -1 for EQ and futures, set for options
        }
        for item in data
        if item.get("exch_seg") == "NSE"
        and str(item.get("symbol", "")).endswith("-EQ")
    ]
    logger.info("Found %d NSE equity instruments in scrip master", len(filtered))
    return filtered


def filter_stocks_based_on_price(nse_equity_stocks, nse_stocks_close_price):
    """Keep stocks whose latest close is within the configured range, with all their days of data."""
    lower_limit = params["stock_min_price"]
    upper_limit = params["stock_max_price"]

    latest_close = (
        nse_stocks_close_price.sort_values("date1")
        .groupby("symbol")["close_price"]
        .last()
    )
    in_range = latest_close[(latest_close >= lower_limit) & (latest_close <= upper_limit)].index
    df_prices = nse_stocks_close_price[nse_stocks_close_price["symbol"].isin(in_range)]

    df_nse_stocks = pd.DataFrame(nse_equity_stocks)
    df_nse_stocks["name"] = df_nse_stocks["name"].astype(str).str.strip().str.upper()
    df_nse_stocks = df_nse_stocks.drop_duplicates(subset="name")

    final_df = pd.merge(
        df_nse_stocks, df_prices, how="inner", left_on="name", right_on="symbol"
    )[["date1", "name", "token", "close_price", "pct_move", "ttl_trd_qnty", "turnover_lacs"]]
    logger.info(
        "%d stocks with latest close between %s and %s",
        final_df["name"].nunique(), lower_limit, upper_limit,
    )
    return final_df


def filter_movement_and_liquidity(lst_stocks_with_price_range):
    """
    Apply conditions (b), (c) and (e) to the price-filtered stocks. A "move" is the
    close-to-close change against the previous day's close. Returns one row per
    selected stock (its last trading day) with the figures the filters used.

    (b) last day moved >= min_move_pct but < max_move_pct, up or down
    (c) at least min_hit_rate of the window's days moved >= min_move_pct, up or down
    (e) rejected if every one of the last streak_days days moved >= min_move_pct
    """
    min_move = params["min_move_pct"]
    max_move = params["max_move_pct"]
    min_hit_rate = params["min_hit_rate"]
    streak_days = params["streak_days"]
    required_days = lst_stocks_with_price_range["date1"].nunique()

    df = lst_stocks_with_price_range.sort_values(["name", "date1"]).copy()
    df["abs_move"] = df["pct_move"].abs()
    df["moved"] = df["abs_move"] >= min_move

    grouped = df.groupby("name")
    stocks = grouped.tail(1).set_index("name")
    stocks["days"] = grouped["date1"].nunique()
    stocks["hit_rate"] = grouped["moved"].mean()
    stocks["turnover_cr"] = stocks["turnover_lacs"] / 100
    stocks["moved_every_recent_day"] = (
        df.groupby("name").tail(streak_days).groupby("name")["moved"].all()
    )

    conditions = [
        (f"full {required_days} days of data",
         stocks["days"] == required_days),
        (f"(b) last day moved {min_move}% to under {max_move}%",
         (stocks["abs_move"] >= min_move) & (stocks["abs_move"] < max_move)),
        (f"(c) moved {min_move}%+ on at least {min_hit_rate:.0%} of days",
         stocks["hit_rate"] >= min_hit_rate),
        (f"(e) not {min_move}%+ on all of the last {streak_days} days",
         ~stocks["moved_every_recent_day"]),
    ]
    keep = pd.Series(True, index=stocks.index)
    for label, condition in conditions:
        keep &= condition
        logger.info("%d stocks left after %s", keep.sum(), label)

    final_df = stocks[keep].reset_index()[
        ["date1", "name", "token", "close_price", "pct_move", "hit_rate",
         "ttl_trd_qnty", "turnover_cr"]
    ]
    return final_df.round({"pct_move": 2, "hit_rate": 2, "turnover_cr": 2})


def _symbols_in(data):
    """Every "symbol" value anywhere in an NSE JSON reply (the report layouts differ)."""
    if isinstance(data, dict):
        found = {str(data["symbol"]).strip().upper()} if data.get("symbol") else set()
        for value in data.values():
            found |= _symbols_in(value)
        return found
    if isinstance(data, list):
        return set().union(*(_symbols_in(item) for item in data)) if data else set()
    return set()


def nse_surveillance_symbols():
    """
    Symbols on NSE's ASM / GSM / ESM lists. Best effort: a list that cannot be
    downloaded is logged and skipped, so the stock list is still produced.
    """
    symbols = set()
    for label, url in NSE_SURVEILLANCE_URLS.items():
        try:
            found = _symbols_in(nsefetch(url))
        except Exception as e:
            logger.warning("Could not download NSE %s list, not applied: %s", label, e)
            continue
        logger.info("NSE %s list: %d symbols", label, len(found))
        symbols |= found
    return symbols


def drop_restricted_stocks(df, today):
    """Drop stocks on NSE surveillance lists or recently refused by Angel One (AB4036)."""
    restricted = {}
    if params.get("exclude_nse_surveillance", True):
        restricted.update(dict.fromkeys(nse_surveillance_symbols(), "NSE surveillance list"))
    block_days = params.get("cautionary_block_days", 30)
    restricted.update(dict.fromkeys(blocked_names(config, today, block_days),
                                    f"refused by Angel One (AB4036) in last {block_days} days"))

    dropped = df[df["name"].isin(restricted)]
    for name in dropped["name"]:
        logger.info("%s: %s, dropped", name, restricted[name])
    result = df[~df["name"].isin(restricted)]
    logger.info("%d stocks left after dropping restricted stocks", len(result))
    return result


def save_to_s3(df):
    """
    Upload the result as CSV to s3://<bucket>/<prefix>/<YYYY-MM-DD>/<file_name>.
    The key is fixed per day, so a re-run on the same day replaces that day's file.
    Nothing is written to local disk.
    """
    out_cfg = config["output"]
    bucket = out_cfg["s3_bucket"]
    prefix = out_cfg["intraday_stocks_prefix"].strip("/")
    file_name = out_cfg["intraday_stocks_file_name"]
    run_date = datetime.now(IST).strftime("%Y-%m-%d")
    key = f"{prefix}/{run_date}/{file_name}"

    csv_bytes = df.sort_values(by="name").to_csv(index=False).encode("utf-8")
    s3 = boto3.client("s3", region_name=config["aws"]["region"])
    s3.put_object(Bucket=bucket, Key=key, Body=csv_bytes, ContentType="text/csv")
    logger.info("Uploaded %d stocks to s3://%s/%s", len(df), bucket, key)


def main():
    today = datetime.now(IST).date()
    holidays = cash_market_holiday_list()
    if not is_market_open(today, holidays):
        return

    master_data = download_master_json()
    nse_equity_stocks = filter_nse_stocks(master_data)
    nse_stocks_close_price = load_nse_bhavcopy(today, holidays)
    lst_stocks_with_price_range = filter_stocks_based_on_price(nse_equity_stocks, nse_stocks_close_price)
    final_df = filter_movement_and_liquidity(lst_stocks_with_price_range)
    final_df = drop_restricted_stocks(final_df, today)
    save_to_s3(final_df)


if __name__ == '__main__':
    logger = setup_logging("list_intraday_stocks")
    try:
        main()
    except Exception:
        logger.exception("list_intraday_stocks failed")
        sys.exit(1)

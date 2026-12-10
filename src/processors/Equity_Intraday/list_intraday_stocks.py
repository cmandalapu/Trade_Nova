import logging
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
import pandas as pd
import requests
from nsepython import NSEEndpointError, get_bhavcopy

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
    final_df["close_price"] = pd.to_numeric(final_df["close_price"], errors="coerce")
    final_df = final_df.dropna(subset=["close_price"])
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
    )[["date1", "name", "token", "close_price"]]
    logger.info(
        "%d stocks with latest close between %s and %s",
        final_df["name"].nunique(), lower_limit, upper_limit,
    )
    return final_df


def filter_low_volatility_stocks(lst_stocks_with_price_range):
    """
    Keep stocks that have a full set of trading days and never moved more than
    max_daily_pct_move (close-to-close) in that window. Returns the latest row per stock.
    """
    max_move = params["max_daily_pct_move"]
    required_days = lst_stocks_with_price_range["date1"].nunique()

    df = lst_stocks_with_price_range.sort_values(["name", "date1"]).copy()
    df["pct_change"] = df.groupby("name")["close_price"].pct_change() * 100

    stats = df.groupby("name").agg(
        days=("date1", "nunique"),
        max_abs_move=("pct_change", lambda s: s.abs().max()),
    )
    selected = stats[(stats["days"] == required_days) & (stats["max_abs_move"] <= max_move)].index

    final_df = (
        df[df["name"].isin(selected)]
        .groupby("name")
        .tail(1)
        .reset_index(drop=True)
    )
    logger.info("%d stocks with no daily move above %s%%", len(final_df), max_move)
    return final_df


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
    final_df = filter_low_volatility_stocks(lst_stocks_with_price_range)
    save_to_s3(final_df)


if __name__ == '__main__':
    logger = setup_logging("list_intraday_stocks")
    try:
        main()
    except Exception:
        logger.exception("list_intraday_stocks failed")
        sys.exit(1)

"""
Stocks Angel One refused to trade because the exchange lists them as cautionary
(error AB4036). eq_intraday_trading.py adds a stock when an order is refused;
list_intraday_stocks.py leaves recently refused stocks out of the next day's list.

Kept as a CSV (name, blocked_on) in S3 at output.cautionary_blocklist_key.
"""
import io
import logging
from datetime import date

import boto3
import pandas as pd
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

COLUMNS = ["name", "blocked_on"]


def _location(config):
    return config["output"]["s3_bucket"], config["output"]["cautionary_blocklist_key"]


def load_blocklist(config):
    """The blocklist as a DataFrame (name, blocked_on as date); empty if there is none yet."""
    bucket, key = _location(config)
    s3 = boto3.client("s3", region_name=config["aws"]["region"])
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return pd.DataFrame(columns=COLUMNS)
        raise
    df = pd.read_csv(io.BytesIO(body), dtype=str)
    df["name"] = df["name"].str.strip().str.upper()
    df["blocked_on"] = pd.to_datetime(df["blocked_on"]).dt.date
    return df[COLUMNS]


def blocked_names(config, today, days):
    """Names refused within the last `days` days (today included)."""
    df = load_blocklist(config)
    return {name for name, on in zip(df["name"], df["blocked_on"]) if (today - on).days < days}


def add_to_blocklist(config, name, today=None):
    """Record (or refresh) a refused stock. Older entries for the same name are replaced."""
    today = today or date.today()
    name = str(name).strip().upper()
    df = load_blocklist(config)
    df = df[df["name"] != name]
    df = pd.concat([df, pd.DataFrame([{"name": name, "blocked_on": today}])], ignore_index=True)

    bucket, key = _location(config)
    s3 = boto3.client("s3", region_name=config["aws"]["region"])
    s3.put_object(Bucket=bucket, Key=key, ContentType="text/csv",
                  Body=df.sort_values("name").to_csv(index=False).encode("utf-8"))
    logger.info("Added %s to cautionary blocklist s3://%s/%s", name, bucket, key)

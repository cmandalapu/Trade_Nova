import atexit
import glob
import logging
from logging.handlers import RotatingFileHandler
import os
from datetime import datetime

import boto3

from utils.common_utils.config_loader import load_config


DEFAULT_LOG_DIR = os.path.expanduser("~/chandra/Stage_Folder")


def create_log_file(log_file_name, base_dir=DEFAULT_LOG_DIR):
    """Return the path of a new log file under <base_dir>/<YYYY-MM-DD>/ (kept outside the repo)."""
    current_date = datetime.now().strftime('%Y-%m-%d')
    LOG_DIR = os.path.join(os.path.abspath(os.path.expanduser(base_dir)), current_date)
    os.makedirs(LOG_DIR, exist_ok=True)

    LOG_FILE = os.path.join(LOG_DIR, log_file_name+"_"+str(datetime.now().strftime('%Y-%m-%d %H_%M_%S'))+".log")
    return LOG_FILE


def upload_logs_to_s3(log_file, config):
    """
    Upload the run's log file (and any rotated backups: .log.1, .log.2, ...) to
    s3://<bucket>/<prefix>/<YYYY-MM-DD>/<file>.
    Each file that uploads successfully is then deleted locally, and the date
    folder is removed if it ends up empty. A file that fails to upload is kept,
    so it can be re-uploaded by hand.
    Never raises: a failed upload must not fail the trading script.
    """
    logger = logging.getLogger(__name__)
    log_cfg = config.get("logging", {})
    bucket = log_cfg.get("s3_bucket")
    if not bucket:
        logger.warning("logging.s3_bucket is not set in config.yml; log kept locally at %s", log_file)
        return

    # Close this run's file handler so the file is complete on disk and nothing
    # more is written to it; messages from here on go to the console only.
    root = logging.getLogger()
    log_path = os.path.abspath(log_file)
    for handler in list(root.handlers):
        handler.flush()
        if isinstance(handler, logging.FileHandler) and os.path.abspath(handler.baseFilename) == log_path:
            root.removeHandler(handler)
            handler.close()

    prefix = log_cfg.get("s3_prefix", "trade-logs").strip("/")
    log_dir = os.path.dirname(log_file)
    log_date = os.path.basename(log_dir)  # Stage_Folder/<YYYY-MM-DD>/<file>

    try:
        s3 = boto3.client("s3", region_name=config["aws"]["region"])
    except Exception as e:  # never let an upload failure escape at exit
        logger.error("Failed to create S3 client; log kept locally at %s: %s", log_file, e)
        return

    for path in sorted(glob.glob(glob.escape(log_file) + "*")):
        key = f"{prefix}/{log_date}/{os.path.basename(path)}"
        try:
            # put_object uploads in the calling thread. upload_file uses a thread
            # pool, which Python refuses to start during interpreter shutdown
            # (this function runs from atexit).
            with open(path, "rb") as f:
                s3.put_object(Bucket=bucket, Key=key, Body=f)
        except Exception as e:
            logger.error("Failed to upload log %s to S3 bucket %s; kept locally: %s", path, bucket, e)
            continue
        logger.info("Uploaded log to s3://%s/%s", bucket, key)
        try:
            os.remove(path)
        except OSError as e:
            logger.warning("Uploaded but could not delete local log %s: %s", path, e)

    # Remove the date folder if this was the last log in it; another script may
    # still be writing there, in which case rmdir fails and the folder stays.
    try:
        os.rmdir(log_dir)
    except OSError:
        pass


def setup_logging(log_file_name):
    """
    Configure root logging (console + rotating local file) for one script run
    and register an at-exit upload of the log file to S3.
    Returns a logger for the caller.
    """
    config = load_config()
    level_name = str(config.get("logging", {}).get("level", "INFO")).upper()
    level = getattr(logging, level_name, logging.INFO)
    logger = logging.getLogger()
    logger.setLevel(level)

    # Prevent duplicate logs
    if logger.handlers:
        return logging.getLogger(log_file_name)

    LOG_FORMAT = (
    "%(asctime)s | %(levelname)s | "
    " %(filename)s:%(lineno)d | %(message)s"
    )
    formatter = logging.Formatter(LOG_FORMAT)

    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    # File handler (rotating)
    log_dir = config.get("logging", {}).get("log_dir") or DEFAULT_LOG_DIR
    log_file = create_log_file(log_file_name, log_dir)
    file_handler = RotatingFileHandler(
        log_file, maxBytes=5_000_000, backupCount=5
    )
    file_handler.setFormatter(formatter)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)

    # Ship the log to S3 when the script exits (normally or via an uncaught exception)
    atexit.register(upload_logs_to_s3, log_file, config)

    return logging.getLogger(log_file_name)

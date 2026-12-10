import http.client
import json
import logging
import sys
from utils.common_utils.config_loader import load_config
from utils.common_utils.secrets_loader import get_secret
from utils.common_utils.services import *
from utils.logger_utils.logger_utils import setup_logging
import pyotp

# NOTE: never log the payload, headers, TOTP, API key or response body here:
# they hold credentials and session tokens, and logs are shipped to S3.
logger = logging.getLogger(__name__)

config = load_config()
def login():
    logger.info(
        "Starting Angel One login (environment=%s, state=%s)",
        config["app"]["environment"], config["app"]["state"],
    )

    logger.info("Loading Angel One credentials from AWS Secrets Manager")
    payload = {
        "clientcode": get_secret(config["angelone"]["client_code"], config),
        "password": get_secret(config["angelone"]["client_pin"], config),
        "state": config["app"]["state"]
    }

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": config["network"]["client_local_ip"],
        "X-PrivateKey": get_secret(config["angelone"]["api_key"], config),
    }
    logger.info("Resolving client public IP and MAC address")
    headers["X-ClientPublicIP"] = get_public_ip()
    headers["X-MACAddress"] = get_mac_address()
    logger.info("Client public IP: %s", headers["X-ClientPublicIP"])
    # Generate TOTP right before sending so it can't expire during the IP lookup
    payload["totp"] = pyotp.TOTP(get_secret(config["angelone"]["totp_base_tocken"], config)).now()
    logger.info("TOTP generated")
    conn = http.client.HTTPSConnection(config["api_urls"]["angelone_base_endpoint"], timeout=30)
    try:
        logger.info(
            "Sending login request to %s%s",
            config["api_urls"]["angelone_base_endpoint"], config["api_urls"]["login_url"],
        )
        conn.request(
            config["api_methods"]["POST"],
            config["api_urls"]["login_url"],
            body=json.dumps(payload),
            headers=headers
        )
        res = conn.getresponse()
        logger.info("Login response received: HTTP %s %s", res.status, res.reason)
        store_login_response(res)  # raises if login failed
        logger.info("Session tokens stored in database")
    finally:
        conn.close()

if __name__ =='__main__':
    logger = setup_logging("login")
    try:
        login()
    except Exception:
        logger.exception("Login failed")
        sys.exit(1)
    logger.info("Login successful. Session stored in database.")

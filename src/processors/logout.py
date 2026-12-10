import http.client
import json
import logging
import sys
from utils.common_utils.config_loader import load_config
from utils.common_utils.secrets_loader import get_secret
from utils.common_utils.services import *
from utils.logger_utils.logger_utils import setup_logging

# NOTE: never log the payload, headers, JWT, API key or response body here:
# they hold credentials and session tokens, and logs are shipped to S3.
logger = logging.getLogger(__name__)

config = load_config()
def logout():
    logger.info("Starting Angel One logout (environment=%s)", config["app"]["environment"])

    logger.info("Loading Angel One credentials from AWS Secrets Manager")
    payload = {
    "clientcode": get_secret(config["angelone"]["client_code"], config),

    }

    headers = {
        "Authorization": "Bearer",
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
    logger.info("Loading today's active session from database")
    jwt_token = load_login_response()["data"]["jwtToken"]
    logger.info("Active session found")
    headers["Authorization"]=str(headers["Authorization"])+' '+str(jwt_token)
    conn = http.client.HTTPSConnection(config["api_urls"]["angelone_base_endpoint"], timeout=30)
    try:
        logger.info(
            "Sending logout request to %s%s",
            config["api_urls"]["angelone_base_endpoint"], config["api_urls"]["logout_url"],
        )
        conn.request(
            config["api_methods"]["POST"],
            config["api_urls"]["logout_url"],
            body=json.dumps(payload),
            headers=headers
        )
        res = conn.getresponse()
        logger.info("Logout response received: HTTP %s %s", res.status, res.reason)
        response_body = json.loads(res.read().decode("utf-8"))
    finally:
        conn.close()
    if not response_body.get("status"):
        raise RuntimeError(
            f"Logout failed: {response_body.get('message')} "
            f"(errorcode={response_body.get('errorcode')})"
        )
    logger.info("Angel One accepted logout; marking session inactive in database")
    deactivate_session()
    logger.info("Session marked inactive")
    return response_body

if __name__ =='__main__':
    logger = setup_logging("logout")
    try:
        logout()
    except Exception:
        logger.exception("Logout failed")
        sys.exit(1)
    logger.info("Logout successful. Session marked inactive.")

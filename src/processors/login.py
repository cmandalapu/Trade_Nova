import http.client
import json
from utils.common_utils.config_loader import load_config
from utils.common_utils.secrets_loader import get_secret
from utils.common_utils.services import *
import pyotp

config = load_config()
def login():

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
    headers["X-ClientPublicIP"] = get_public_ip()
    headers["X-MACAddress"] = get_mac_address()
    # Generate TOTP right before sending so it can't expire during the IP lookup
    payload["totp"] = pyotp.TOTP(get_secret(config["angelone"]["totp_base_tocken"], config)).now()
    conn = http.client.HTTPSConnection(config["api_urls"]["angelone_base_endpoint"], timeout=30)
    try:
        conn.request(
            config["api_methods"]["POST"],
            config["api_urls"]["login_url"],
            body=json.dumps(payload),
            headers=headers
        )
        res = conn.getresponse()
        store_login_response(res)  # raises if login failed
    finally:
        conn.close()

if __name__ =='__main__':
    login()
    print("Login successful. Session stored in database.")
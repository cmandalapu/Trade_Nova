import http.client
import json
from utils.common_utils.config_loader import load_config
from utils.common_utils.secrets_loader import get_secret
from utils.common_utils.services import *


config = load_config()
def logout():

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

    headers["X-ClientPublicIP"] = get_public_ip()
    headers["X-MACAddress"] = get_mac_address()
    jwt_token = load_login_response()["data"]["jwtToken"]
    headers["Authorization"]=str(headers["Authorization"])+' '+str(jwt_token)
    conn = http.client.HTTPSConnection(config["api_urls"]["angelone_base_endpoint"], timeout=30)
    try:
        conn.request(
            config["api_methods"]["POST"],
            config["api_urls"]["logout_url"],
            body=json.dumps(payload),
            headers=headers
        )
        res = conn.getresponse()
        response_body = json.loads(res.read().decode("utf-8"))
    finally:
        conn.close()
    if not response_body.get("status"):
        raise RuntimeError(
            f"Logout failed: {response_body.get('message')} "
            f"(errorcode={response_body.get('errorcode')})"
        )
    deactivate_session()
    return response_body

if __name__ =='__main__':
    logout()
    print("Logout successful. Session marked inactive.")

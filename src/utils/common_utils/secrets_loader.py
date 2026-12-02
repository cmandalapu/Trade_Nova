import json
from functools import lru_cache

import boto3
from botocore.exceptions import ClientError


@lru_cache(maxsize=None)
def _load_secret(secret_name, region):
    """Fetch a secret from AWS Secrets Manager once and cache it for the process."""
    client = boto3.client("secretsmanager", region_name=region)
    try:
        response = client.get_secret_value(SecretId=secret_name)
    except ClientError as e:
        raise RuntimeError(f"Unable to read secret '{secret_name}': {e}") from e

    secret_string = response["SecretString"]
    try:
        return json.loads(secret_string)  # key/value secret -> dict
    except json.JSONDecodeError:
        return secret_string  # plaintext secret -> str


def get_secret(key, config):
    """
    Resolve a key name (as stored in config.yml) to its real value
    held in the AWS Secrets Manager secret configured under `aws:`.
    """
    aws = config["aws"]
    secret = _load_secret(aws["secret_name"], aws["region"])
    if isinstance(secret, dict):
        if key not in secret:
            raise KeyError(f"Key '{key}' not found in secret '{aws['secret_name']}'")
        return secret[key]
    return secret

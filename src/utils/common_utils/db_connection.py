from contextlib import contextmanager

import psycopg2

from utils.common_utils.secrets_loader import get_secret


@contextmanager
def get_connection(config):
    """
    Open a connection to the RDS Postgres database described under `postgress:`
    in config.yml. Values that are AWS secret key names are resolved via get_secret().

    Usage:
        with get_connection(config) as conn, conn.cursor() as cur:
            cur.execute(...)

    Commits if the block succeeds, rolls back if it raises, and always closes.
    """
    pg = config["postgress"]
    conn = psycopg2.connect(
        host=get_secret(pg["host"], config),
        port=get_secret(pg["port"], config),
        dbname=pg["dbname"],
        user=get_secret(pg["db-username"], config),
        password=get_secret(pg["db-password"], config),
        sslmode=pg["sslmode"],
        sslrootcert=get_secret(pg["sslrootcert"], config),
        connect_timeout=10,
    )
    try:
        with conn:  # commit on success, rollback on exception
            yield conn
    finally:
        conn.close()

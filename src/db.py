import os
import socket
import subprocess
import functools
import logging
from pathlib import Path
import psycopg2
from dotenv import load_dotenv

ENV_PATH = Path("/opt/sovereign/config/.env")
load_dotenv(ENV_PATH)

logger = logging.getLogger("sovereign.db")

@functools.lru_cache(maxsize=1)
def get_host_serial():
    try:
        result = subprocess.run(["ioreg", "-l", "-d", "2"], capture_output=True, text=True, timeout=5)
        for line in result.stdout.splitlines():
            if "IOPlatformSerialNumber" in line:
                parts = line.split('"')
                if len(parts) >= 4: return parts[3]
    except Exception as e:
        logger.warning(f"Serial Retrieval Failed: {e}")
    return f"MAC-MINI-{socket.gethostname()}"

HOST_SERIAL = os.environ.get("HOST_SERIAL") or get_host_serial()
CLIENT_ID = os.environ.get("CLIENT_ID", "SUNCOAST_HQ")
SHIELD_PROFILE = os.environ.get("SHIELD_PROFILE", "FHA")

def get_connection():
    try:
        return psycopg2.connect(
            dbname=os.environ.get("POSTGRES_DB", "sovereign"),
            user=os.environ.get("POSTGRES_USER", "sovereign_admin"),
            password=os.environ.get("POSTGRES_PASSWORD"),
            host=os.environ.get("POSTGRES_HOST", "localhost"),
            port=os.environ.get("POSTGRES_PORT", "5432"),
            connect_timeout=10
        )
    except Exception as e:
        logger.critical(f"Database Connection Failed: {e}")
        raise

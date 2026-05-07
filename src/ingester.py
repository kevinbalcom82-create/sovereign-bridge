import json
import hashlib
import uuid
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from db import get_connection, HOST_SERIAL, CLIENT_ID, SHIELD_PROFILE

LOG_FILE = Path("/opt/sovereign/logs/ingester.log")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler(sys.stdout)])
logger = logging.getLogger("sovereign.ingester")

def generate_uaid(source, payload):
    raw = f"{HOST_SERIAL}|{datetime.now(timezone.utc).isoformat()}|{source}|{uuid.uuid4().hex}"
    return hashlib.sha256(raw.encode()).hexdigest()

def ingest(source, data, email=None, name=None, vertical="GENERAL"):
    if source not in ["CARRD_WEBHOOK", "EMAIL_REPLY", "DIRECT_EMAIL", "MANUAL_TEST"]:
        logger.error(f"Invalid Source: {source}"); return None

    conn = get_connection()
    uaid = generate_uaid(source, data)
    
    try:
        conn.autocommit = False
        cur = conn.cursor()
        
        cur.execute(
            "INSERT INTO inbound_queue (source, raw_payload, sender_email, sender_name, vertical, status) VALUES (%s, %s, %s, %s, %s, 'PENDING') RETURNING id;",
            (source, json.dumps(data), email, name, vertical)
        )
        new_id = cur.fetchone()[0]
        
        cur.execute(
            """INSERT INTO compliance_audit_log 
               (uaid, client_id, vertical_shield, sender_role, recipient_identifier, direction, action_taken, message_content) 
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s);""",
            (uaid, CLIENT_ID, SHIELD_PROFILE, "SYSTEM", email or "ANONYMOUS", "INBOUND", "DELIVERED", f"ID {new_id} ingested via {source}")
        )
        
        conn.commit()
        logger.info(f"✅ INGESTED: {uaid[:16]}...")
        return new_id
    except Exception as e:
        conn.rollback()
        logger.error(f"❌ FAILED: {e}")
    finally:
        conn.close()

if __name__ == "__main__":
    ingest("MANUAL_TEST", {"test": "Hardened Pipeline Online"}, "kevin@example.com", "Kevin")

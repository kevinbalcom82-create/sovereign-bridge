import os
import sys
import logging
from datetime import datetime, timedelta
from dotenv import load_dotenv

load_dotenv("/opt/sovereign/config/.env")

# Override default logging to go to standard out
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True
)
log = logging.getLogger("digest")

from db import get_connection
from notifier import notify

def generate_daily_digest():
    log.info("Generating daily digest...")
    conn = get_connection()
    if not conn:
        log.error("Failed to connect to database for digest.")
        return

    try:
        with conn.cursor() as cur:
            # Stats for the last 24 hours
            cur.execute("""
                SELECT 
                    COUNT(*) FILTER (WHERE status = 'SENT'),
                    COUNT(*) FILTER (WHERE status = 'REJECTED'),
                    COUNT(*) FILTER (WHERE status = 'SEND_FAILED')
                FROM outbound_queue 
                WHERE created_at >= NOW() - INTERVAL '24 hours'
            """)
            stats = cur.fetchone()
            sent, rejected, failed = stats if stats else (0, 0, 0)

            # Check if there are any orphaned drafts sitting around
            cur.execute("SELECT COUNT(*) FROM outbound_queue WHERE status = 'DRAFT'")
            pending_drafts = cur.fetchone()[0]

            # Inbound volume
            cur.execute("SELECT COUNT(*) FROM inbound_queue WHERE created_at >= NOW() - INTERVAL '24 hours'")
            inbound = cur.fetchone()[0]

        message = (
            f"📊 *Sovereign Daily Digest*\n"
            f"_{datetime.now().strftime('%b %d, %Y')}_\n\n"
            f"📥 Ingested: {inbound}\n"
            f"✅ Sent: {sent}\n"
            f"🚫 Rejected: {rejected}\n"
            f"⚠️ Failed: {failed}\n\n"
            f"⏳ Pending Drafts: {pending_drafts}"
        )

        notify("INFO", message)
        log.info("Digest sent successfully.")

    except Exception as e:
        log.error(f"Failed to generate digest: {e}")
        notify("CRITICAL", f"🚨 Digest Generation Error: {e}")
    finally:
        conn.close()

if __name__ == "__main__":
    generate_daily_digest()

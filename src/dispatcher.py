import os
import sys
import time
import logging
import requests
from pathlib import Path
from dotenv import load_dotenv

load_dotenv("/opt/sovereign/config/.env")

LOG_PATH = Path("/opt/sovereign/logs/dispatcher-stdout.log")
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True, # Override ingester's root logger
)
log = logging.getLogger("dispatcher")

# Import Sovereign modules
from db import get_connection
from oauth_helper import get_token
from notifier import notify

DRY_RUN = os.getenv("DISPATCHER_DRY_RUN", "true").lower() == "true"
POLL_SECONDS = int(os.getenv("DISPATCHER_POLL_SECONDS", "30"))
MAX_RETRIES = int(os.getenv("DISPATCHER_MAX_RETRIES", "3"))

def mark_status(conn, outbound_id, new_status, error_msg=None, is_dry_run=False):
    """Transitions a row to SENT or SEND_FAILED."""
    try:
        with conn.cursor() as cur:
            if new_status == 'SENT':
                msg = "[DRY_RUN] " if is_dry_run else ""
                cur.execute(
                    "UPDATE outbound_queue SET status='SENT', sent_at=NOW(), send_error=%s WHERE id=%s",
                    (f"{msg}Success", outbound_id)
                )
            elif new_status == 'SEND_FAILED':
                cur.execute(
                    "UPDATE outbound_queue SET status='SEND_FAILED', send_error=%s WHERE id=%s",
                    (error_msg, outbound_id)
                )
        conn.commit()
    except Exception as e:
        conn.rollback()
        log.error(f"Failed to update status for id {outbound_id}: {e}")

def run_janitor(conn):
    """Resets rows stuck in SENDING (e.g. if dispatcher crashed mid-send)."""
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE outbound_queue 
                SET status='APPROVED' 
                WHERE status='SENDING' 
                AND approved_at < NOW() - INTERVAL '15 minutes'
            """)
            if cur.rowcount > 0:
                log.warning(f"Janitor reset {cur.rowcount} stuck SENDING rows back to APPROVED.")
        conn.commit()
    except Exception as e:
        conn.rollback()
        log.error(f"Janitor error: {e}")

def dispatch_approved(conn):
    """Finds one APPROVED row, locks it, and sends via MS Graph."""
    try:
        # 1. Atomic Lock (Only one dispatcher can claim a row)
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE outbound_queue
                SET status = 'SENDING'
                WHERE id = (
                    SELECT id FROM outbound_queue
                    WHERE status = 'APPROVED'
                    ORDER BY approved_at ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id, inbound_id, draft_content, edited_content,
                          kind, recipient_email, subject
            """)
            row = cur.fetchone()
            if not row:
                return False # No pending rows
            
            out_id, in_id, draft, edited, kind, recipient_email, subject = row
            conn.commit()

        log.info(f"Acquired outbound_id={out_id} for sending. kind={kind}")
        body = edited if edited else draft

        # BRANCH: cold outbound uses /sendMail (new thread)
        if kind == 'OUTBOUND_COLD':
            from graph_send import send_cold_email
            if not recipient_email:
                mark_status(conn, out_id, 'SEND_FAILED', "Missing recipient_email for OUTBOUND_COLD")
                notify("ERROR", f"Send Failed (Draft #{out_id}): Missing recipient_email.")
                return True
            if not subject:
                mark_status(conn, out_id, 'SEND_FAILED', "Missing subject for OUTBOUND_COLD")
                notify("ERROR", f"Send Failed (Draft #{out_id}): Missing subject.")
                return True

            if DRY_RUN:
                log.info(f"[DRY_RUN] Would send cold email to {recipient_email}")
                mark_status(conn, out_id, 'SENT', is_dry_run=True)
                notify("INFO", f"[DRY_RUN] Sent cold email Draft #{out_id} to {recipient_email}")
                return True

            body_html = "<p>" + body.replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>"
            ok, msg = send_cold_email(
                to_email=recipient_email,
                subject=subject,
                body_html=body_html,
            )
            if ok:
                log.info(f"Cold email sent for out_id={out_id} to {recipient_email}")
                mark_status(conn, out_id, 'SENT')
                notify("INFO", f"Cold outbound sent: Draft #{out_id} to {recipient_email}")
            else:
                mark_status(conn, out_id, 'SEND_FAILED', msg)
                notify("ERROR", f"Cold send failed (Draft #{out_id}): {msg[:200]}")
            return True

        # ELSE: existing inbound-reply path (unchanged below)

        # 2. Get the target Graph ID
        with conn.cursor() as cur:
            cur.execute("SELECT raw_payload->>'graph_id' FROM inbound_queue WHERE id = %s", (in_id,))
            in_row = cur.fetchone()
            graph_id = in_row[0] if in_row else None

        if not graph_id:
            mark_status(conn, out_id, 'SEND_FAILED', "Missing graph_id in inbound_queue.raw_payload")
            notify("ERROR", f"Send Failed (Draft #{out_id}): Missing graph_id.")
            return True

        if DRY_RUN:
            log.info(f"[DRY_RUN] Would send reply for out_id={out_id} to graph_id={graph_id}")
            mark_status(conn, out_id, 'SENT', is_dry_run=True)
            notify("INFO", f"✅ [DRY_RUN] Sent reply for Draft #{out_id}")
            return True

        # 3. Call MS Graph API
        token = get_token()
        url = f"https://graph.microsoft.com/v1.0/users/{os.getenv("MS_PRIMARY_EMAIL")}/messages/{graph_id}/reply"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }
        payload = {"comment": body} # 'comment' prepends to the thread nicely

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=15)
                if resp.status_code == 202:
                    log.info(f"Successfully sent reply for out_id={out_id}")
                    mark_status(conn, out_id, 'SENT')
                    notify("INFO", f"✅ Successfully sent reply for Draft #{out_id}")
                    return True
                
                elif resp.status_code in [401, 403]:
                    err = f"Auth/Permissions error ({resp.status_code}): {resp.text}"
                    log.error(err)
                    mark_status(conn, out_id, 'SEND_FAILED', err)
                    notify("ERROR", f"Graph Auth Error (Draft #{out_id}): Check Mail.ReadWrite scopes.")
                    return True # Don't retry auth errors
                
                else:
                    log.warning(f"Graph API returned {resp.status_code}: {resp.text}")
                    
            except Exception as req_err:
                log.warning(f"Network error on attempt {attempt}: {req_err}")

            if attempt < MAX_RETRIES:
                time.sleep(2 ** attempt) # Exponential backoff: 2s, 4s...
        
        # If we exhausted retries
        mark_status(conn, out_id, 'SEND_FAILED', "Max retries exceeded.")
        notify("ERROR", f"Send Failed (Draft #{out_id}): Max retries exceeded.")
        return True

    except Exception as e:
        conn.rollback()
        log.error(f"Fatal error in dispatch_approved: {e}")
        return False

def main():
    log.info(f"Sovereign Dispatcher started. (DRY_RUN={DRY_RUN})")
    while True:
        try:
            conn = get_connection()
            run_janitor(conn)
            
            # Drain the queue until empty
            while dispatch_approved(conn):
                time.sleep(1) # Small breather between emails
                
            conn.close()
        except Exception as e:
            log.error(f"Main loop error: {e}")
            notify("CRITICAL", f"🚨 Sovereign Dispatcher Main Loop Error: {e}")
        
        time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()

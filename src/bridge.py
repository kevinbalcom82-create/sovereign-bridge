#!/usr/bin/env python3
"""
bridge.py — Sovereign Email Bridge (Production v2)

The orchestrator. Ties together:
    - graph_poller    — Microsoft Graph inbox reader
    - processor       — AI classifier + drafter
    - ingester (via poller) — DB writer
    - db              — connection management

Loop:
    1. poll_inbox()         → ingests new mail to inbound_queue (PENDING)
    2. process_pending()    → AI classifies + drafts, writes to outbound_queue
    3. sleep(POLL_INTERVAL) → idle until next cycle

Failure model (per layer):
    Graph fetch fails    → log, sleep, retry next cycle
    AI classify fails    → default PASS (human review), continue
    AI draft fails       → mark inbound row ERROR, leave outbound empty
    DB write fails       → log, leave row in current state, retry next cycle
    MemoryError          → long sleep, let system recover

The bridge is designed to be CRASH-SAFE: any partial state on disk
will be reconciled on the next cycle. There is no in-memory state
that matters across cycles.
"""

import os
import sys
import time
import logging
from pathlib import Path
from typing import Optional

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

# Local modules (require PYTHONPATH=/opt/sovereign/src)
from notifier import notify
from db import get_connection
from graph_poller import poll_inbox
from processor import classify, draft_reply, free_ram_gb

load_dotenv(Path("/opt/sovereign/config/.env"))

# ───────────────────────── Configuration ──────────────────────────

POLL_INTERVAL_SEC = int(os.getenv("SOVEREIGN_POLL_INTERVAL", "60"))
MAX_PROCESS_PER_CYCLE = int(os.getenv("SOVEREIGN_MAX_PROCESS_PER_CYCLE", "5"))
LOG_PATH = Path(os.getenv("SOVEREIGN_LOG_PATH", "/opt/sovereign/logs/bridge.log"))

LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

# ───────────────────────────── Logging ─────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("sovereign.bridge")

# ───────────────────────── Queue Processor ────────────────────────

def _fetch_pending_rows(limit: int) -> list:
    """Pull PENDING rows from inbound_queue with FOR UPDATE SKIP LOCKED.

    SKIP LOCKED means concurrent bridge processes (if you ever run
    multiple) won't fight over the same rows. Single-bridge today,
    but the lock is free insurance.
    """
    conn = get_connection()
    try:
        # autocommit=False so we hold the lock until commit
        conn.autocommit = False
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            """
            SELECT id, raw_payload, sender_email, sender_name
            FROM inbound_queue
            WHERE status = 'PENDING'
              AND source = 'DIRECT_EMAIL'
            ORDER BY created_at ASC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
            """,
            (limit,),
        )
        rows = cur.fetchall()
        # We need to return the rows AND keep the connection alive
        # to commit at the end of the cycle. Compromise: detach the
        # rows now, then start a fresh transaction per row below.
        cur.close()
        conn.rollback()  # release the FOR UPDATE locks
        return rows
    finally:
        conn.close()


def _mark_inbound_status(inbound_id: int, status: str) -> None:
    """Update an inbound row's status. Atomic, own transaction."""
    conn = get_connection()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE inbound_queue SET status = %s, processed_at = NOW() WHERE id = %s",
                (status, inbound_id),
            )
    finally:
        conn.close()


def _save_draft(inbound_id: int,
                recipient_email: str,
                draft_content: str) -> Optional[int]:
    """Insert AI draft into outbound_queue, linked back to inbound_id.

    Returns the new outbound_queue.id, or None on failure.
    """
    conn = get_connection()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO outbound_queue
                    (recipient_id, draft_content, agent_id, status, inbound_id)
                VALUES (%s, %s, %s, 'DRAFT', %s)
                RETURNING id
                """,
                (recipient_email, draft_content, "ARCHITECT_7B", inbound_id),
            )
            return cur.fetchone()[0]
    except Exception as e:
        log.exception(f"Draft save failed for inbound_id={inbound_id}: {e}")
        return None
    finally:
        conn.close()


def process_pending(limit: int = MAX_PROCESS_PER_CYCLE) -> int:
    """Drain up to `limit` PENDING rows. Returns count processed."""
    rows = _fetch_pending_rows(limit)
    if not rows:
        log.info("No PENDING rows to process.")
        return 0

    log.info(f"Processing {len(rows)} PENDING row(s)...")
    processed = 0

    for row in rows:
        inbound_id = row["id"]
        payload = row["raw_payload"] or {}
        sender_email = row["sender_email"] or "unknown@example.com"
        sender_name = row["sender_name"] or ""

        # Extract email content from JSONB payload (shape set by graph_poller)
        subject = (payload.get("subject") or "").strip() or "(no subject)"
        body = (payload.get("body") or "").strip()

        log.info(f"→ id={inbound_id}  '{subject[:50]}'  from {sender_email}")

        # Classify
        try:
            verdict = classify(subject, sender_email, body)
        except Exception as e:
            log.exception(f"  ❌ Classify crashed: {e}")
            _mark_inbound_status(inbound_id, "ERROR")
            continue

        if verdict == "BLOCK":
            log.info(f"  🚫 BLOCK — archiving")
            _mark_inbound_status(inbound_id, "ARCHIVED")
            processed += 1
            continue

        # PASS — draft a reply
        log.info(f"  ✅ PASS — drafting reply...")
        draft = draft_reply(subject, sender_email, body)

        if not draft:
            log.error(f"  ❌ Draft failed — marking ERROR for human review")
            _mark_inbound_status(inbound_id, "ERROR")
            continue

        outbound_id = _save_draft(inbound_id, sender_email, draft)
        if outbound_id is None:
            log.error(f"  ❌ Draft DB save failed — marking ERROR")
            _mark_inbound_status(inbound_id, "ERROR")
            continue

        _mark_inbound_status(inbound_id, "PROCESSED")
        log.info(f"  💾 Draft saved as outbound_queue.id={outbound_id}")
        processed += 1

    log.info(f"Cycle complete: {processed}/{len(rows)} processed")
    return processed

# ─────────────────────────── Main Loop ────────────────────────────

def main():
    log.info("=" * 60)
    log.info("Sovereign Bridge v2 starting")
    log.info(f"Poll interval:    {POLL_INTERVAL_SEC}s")
    log.info(f"Max per cycle:    {MAX_PROCESS_PER_CYCLE}")
    log.info(f"Free RAM:         {free_ram_gb():.1f} GB")
    log.info(f"Log path:         {LOG_PATH}")
    log.info("=" * 60)

    cycle = 0
    while True:
        cycle += 1
        log.info(f"━━━ Cycle {cycle} ━━━")
        try:
            # Step 1: pull new mail from Graph → inbound_queue
            poll_inbox(max_messages=MAX_PROCESS_PER_CYCLE)

            # Step 2: drain PENDING rows through AI → outbound_queue
            process_pending(limit=MAX_PROCESS_PER_CYCLE)

        except MemoryError as e:
            log.critical(f"Memory abort: {e} — sleeping 120s")
            notify("CRITICAL", f"🚨 Sovereign Bridge Memory Abort: {e}")
            time.sleep(120)
            continue
        except KeyboardInterrupt:
            raise
        except Exception as e:
            log.exception(f"Unexpected error in cycle {cycle}: {e}")
            notify("CRITICAL", f"🚨 Sovereign Bridge Unexpected Error (Cycle {cycle}): {e}")
            time.sleep(30)
            continue

        log.info(f"Cycle {cycle} done. Sleeping {POLL_INTERVAL_SEC}s.")
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Shutdown requested. Bye.")
        sys.exit(0)

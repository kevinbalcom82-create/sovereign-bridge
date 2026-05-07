#!/usr/bin/env python3
"""
mark_all_read.py — One-time backlog clearer

Marks all unread messages in the primary mailbox's Inbox as read,
WITHOUT ingesting them to the bridge database. Use this exactly
once, immediately before launching the bridge for the first time,
to prevent the bridge from processing a huge backlog of pre-bridge-era
mail (newsletters, security codes, alerts that have no business
value being drafted-replied-to).

Pre-launch checklist:
    1. Confirm bridge code is ready (processor + graph_poller + bridge)
    2. Run this script  ← clears the backlog
    3. Start the bridge ← begins processing FROM NOW ON

After this runs, the only emails the bridge will ever see are NEW
arrivals (still isRead=false at fetch time). Old mail is preserved
in your inbox, just flagged read.

Idempotent: safe to re-run; already-read emails are skipped naturally
by the Graph $filter.
"""

import os
import sys
import time
import logging
from pathlib import Path

from dotenv import load_dotenv

from oauth_helper import graph_request

load_dotenv(Path("/opt/sovereign/config/.env"))

log = logging.getLogger("sovereign.mark_all_read")

PRIMARY_EMAIL = os.getenv("MS_PRIMARY_EMAIL")
PAGE_SIZE     = 100             # Graph allows up to 1000 but 100 is gentler on throttling
INTER_BATCH_SLEEP_SEC = 1.0     # Small breather between batches

# ──────────────────────── Helpers ────────────────────────────────

def count_unread() -> int:
    """How many unread messages in Inbox right now?"""
    r = graph_request(
        "GET",
        f"/users/{PRIMARY_EMAIL}/mailFolders/Inbox",
    )
    if r.status_code != 200:
        log.error(f"Folder query failed: HTTP {r.status_code}: {r.text[:200]}")
        return -1
    return r.json().get("unreadItemCount", 0)


def fetch_unread_page(page_size: int) -> list:
    """Get up to page_size unread message IDs."""
    r = graph_request(
        "GET",
        f"/users/{PRIMARY_EMAIL}/mailFolders/Inbox/messages",
        params={
            "$filter":  "isRead eq false",
            "$top":     str(page_size),
            "$select":  "id,subject,from,receivedDateTime",
            "$orderby": "receivedDateTime asc",
        },
    )
    if r.status_code != 200:
        log.error(f"Page fetch failed: HTTP {r.status_code}: {r.text[:200]}")
        return []
    return r.json().get("value", [])


def mark_one_read(message_id: str) -> bool:
    """PATCH a single message to isRead=true."""
    r = graph_request(
        "PATCH",
        f"/users/{PRIMARY_EMAIL}/messages/{message_id}",
        json_body={"isRead": True},
    )
    return r.status_code in (200, 204)

# ──────────────────────── Main ────────────────────────────────────

def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    log.info("=" * 60)
    log.info("mark_all_read.py — backlog clearer")
    log.info(f"Mailbox: {PRIMARY_EMAIL}")
    log.info("=" * 60)

    # Step 1: Count what we're about to do
    initial_count = count_unread()
    if initial_count < 0:
        log.error("Could not query unread count. Aborting.")
        sys.exit(1)
    if initial_count == 0:
        log.info("Inbox is already empty of unread messages. Nothing to do.")
        return

    log.info(f"Found {initial_count} unread message(s) to mark read.")

    # Step 2: Confirmation prompt (unless --yes is passed)
    if "--yes" not in sys.argv and "-y" not in sys.argv:
        log.info("")
        log.info("This will mark all of them as READ in Outlook.")
        log.info("Emails will REMAIN in your inbox — just flagged as read.")
        log.info("This is IRREVERSIBLE without manually clicking each one back to unread.")
        log.info("")
        try:
            answer = input("Proceed? Type 'yes' to continue, anything else to abort: ")
        except (EOFError, KeyboardInterrupt):
            log.info("Aborted.")
            sys.exit(0)
        if answer.strip().lower() != "yes":
            log.info("Aborted.")
            sys.exit(0)

    # Step 3: Loop in batches
    total_marked = 0
    total_failed = 0
    batch_num = 0
    start_time = time.time()

    while True:
        batch_num += 1
        log.info(f"━━━ Batch {batch_num} ━━━")

        messages = fetch_unread_page(PAGE_SIZE)
        if not messages:
            log.info("No more unread messages.")
            break

        log.info(f"Fetched {len(messages)} messages; marking read...")

        for i, msg in enumerate(messages, 1):
            msg_id = msg["id"]
            subject = (msg.get("subject") or "(no subject)")[:50]

            if mark_one_read(msg_id):
                total_marked += 1
            else:
                total_failed += 1
                log.warning(f"  Failed to mark: '{subject}'")

            # Progress every 25
            if i % 25 == 0:
                log.info(f"  ... batch progress: {i}/{len(messages)}")

        log.info(f"Batch {batch_num} complete. Cumulative: marked={total_marked} failed={total_failed}")

        # Throttling courtesy pause between batches
        time.sleep(INTER_BATCH_SLEEP_SEC)

    # Step 4: Verify
    final_count = count_unread()
    elapsed = time.time() - start_time

    log.info("=" * 60)
    log.info(f"Initial unread:  {initial_count}")
    log.info(f"Successfully marked: {total_marked}")
    log.info(f"Failed:              {total_failed}")
    log.info(f"Final unread:    {final_count}")
    log.info(f"Elapsed:         {elapsed:.1f} seconds")
    log.info("=" * 60)

    if final_count == 0:
        log.info("✅ Backlog cleared. Bridge can now safely launch.")
    elif total_failed == 0 and final_count > 0:
        log.warning(
            f"⚠️  {final_count} unread messages remain (likely arrived during the run). "
            "Re-run mark_all_read.py to catch them, or let the bridge handle them."
        )
    else:
        log.error(
            f"❌ {total_failed} failures. Check Graph permissions and connectivity, then re-run."
        )
        sys.exit(1)


if __name__ == "__main__":
    main()

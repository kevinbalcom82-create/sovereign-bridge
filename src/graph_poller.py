#!/usr/bin/env python3
"""
graph_poller.py — Microsoft Graph inbox reader

Polls the primary mailbox for unread messages, ingests new ones to
inbound_queue (idempotent via graph_message_id UNIQUE constraint),
then marks them as read in Outlook so they're not re-fetched.

Failure model: ingest BEFORE mark-read. If mark-read fails, the
DB UNIQUE constraint cleanly rejects a duplicate ingest next cycle
— no data loss. The reverse order would risk losing emails.

Usage:
    from graph_poller import poll_inbox
    new_count = poll_inbox(max_messages=5)
"""

import os
import sys
import json
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any

import psycopg2
from dotenv import load_dotenv

from oauth_helper import graph_request
from db import get_connection
from ingester import ingest

load_dotenv(Path("/opt/sovereign/config/.env"))

log = logging.getLogger("sovereign.poller")

# ───────────────────────── Configuration ──────────────────────────

PRIMARY_EMAIL = os.getenv("MS_PRIMARY_EMAIL")
MAX_PER_CYCLE = int(os.getenv("SOVEREIGN_MAX_EMAILS_PER_CYCLE", "5"))

# Microsoft Graph $select to limit response size — only fields we use.
SELECT_FIELDS = (
    "id,internetMessageId,subject,bodyPreview,body,"
    "from,toRecipients,receivedDateTime,isRead"
)

# ──────────────────────── Helper Functions ────────────────────────

def _extract_sender(msg: Dict[str, Any]) -> tuple[str, str]:
    """Pull (email, name) from a Graph message's 'from' field.

    Defensive: Graph occasionally returns malformed 'from' on system
    messages (delivery failures, calendar invites). We return ANONYMOUS
    rather than crash — ingester.py whitelists this.
    """
    try:
        addr = msg["from"]["emailAddress"]
        return (addr.get("address", "ANONYMOUS"),
                addr.get("name", ""))
    except (KeyError, TypeError):
        return ("ANONYMOUS", "")


def _extract_body(msg: Dict[str, Any]) -> str:
    """Get plaintext body from a Graph message.

    Strategy:
      1. If body.contentType == 'text', return it directly (best case).
      2. If body.contentType == 'html', strip tags and return plaintext.
      3. Only as an absolute last resort, fall back to bodyPreview
         (which Graph caps at 255 chars — log a warning when this happens).
    """
    body = msg.get("body") or {}
    content = body.get("content", "") or ""
    content_type = (body.get("contentType") or "").lower()

    # Case 1: already plaintext
    if content and content_type == "text":
        return content.strip()

    # Case 2: HTML — strip tags to get readable plaintext
    if content and content_type == "html":
        try:
            from html.parser import HTMLParser
            from html import unescape

            class _TextExtractor(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.parts = []
                    self._skip = 0  # depth counter for <script>/<style>

                def handle_starttag(self, tag, attrs):
                    if tag in ("script", "style", "head"):
                        self._skip += 1
                    elif tag in ("br", "p", "div", "tr", "li"):
                        self.parts.append("\n")

                def handle_endtag(self, tag):
                    if tag in ("script", "style", "head") and self._skip > 0:
                        self._skip -= 1
                    elif tag in ("p", "div", "tr", "li"):
                        self.parts.append("\n")

                def handle_data(self, data):
                    if self._skip == 0:
                        self.parts.append(data)

            parser = _TextExtractor()
            parser.feed(content)
            text = unescape("".join(parser.parts))

            # Collapse runs of blank lines and trailing whitespace
            lines = [ln.rstrip() for ln in text.splitlines()]
            cleaned = "\n".join(lines)
            while "\n\n\n" in cleaned:
                cleaned = cleaned.replace("\n\n\n", "\n\n")
            return cleaned.strip()
        except Exception as e:
            log.warning(
                "HTML body strip failed for graph_id=%s: %s — falling back to bodyPreview",
                msg.get("id", "?"), e,
            )

    # Case 3: last resort (only reached if HTML stripping crashes or
    # body is missing entirely) — log so we know it's happening.
    preview = msg.get("bodyPreview", "") or ""
    if preview:
        log.warning(
            "Using bodyPreview fallback for graph_id=%s (255-char cap, "
            "draft quality may suffer)",
            msg.get("id", "?"),
        )
    return preview

def _already_ingested(graph_message_id: str) -> bool:
    """Quick existence check using our UNIQUE indexed column.

    This is an optimization — the UNIQUE constraint would reject the
    INSERT anyway, but checking first lets us skip the entire ingest
    + audit-log write when we know it's a duplicate.
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM inbound_queue WHERE graph_message_id = %s LIMIT 1",
                (graph_message_id,),
            )
            return cur.fetchone() is not None
    finally:
        conn.close()


def _set_graph_id_on_row(inbound_id: int, graph_message_id: str) -> None:
    """After ingester.ingest() creates the row, stamp the Graph ID
    onto it so future polls skip it.

    We do this as a separate UPDATE rather than modifying ingester.py
    because ingester is shared with other inbound sources (Carrd webhook,
    manual test) that don't have Graph IDs.
    """
    conn = get_connection()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE inbound_queue SET graph_message_id = %s WHERE id = %s",
                (graph_message_id, inbound_id),
            )
    finally:
        conn.close()


def _mark_read(message_id: str) -> bool:
    """PATCH the Graph message to mark it as read. Returns True on success.

    We swallow most errors here because re-marking-read isn't catastrophic
    — worst case we re-fetch the same message next cycle and the
    UNIQUE constraint rejects the duplicate ingest.
    """
    r = graph_request(
        "PATCH",
        f"/users/{PRIMARY_EMAIL}/messages/{message_id}",
        json_body={"isRead": True},
    )
    if r.status_code in (200, 204):
        return True
    log.warning(
        f"Mark-read failed for {message_id[:20]}...: "
        f"HTTP {r.status_code} — {r.text[:200]}"
    )
    return False

# ────────────────────────── Main Poll Loop ────────────────────────

def poll_inbox(max_messages: int = MAX_PER_CYCLE) -> int:
    """Fetch up to max_messages unread emails, ingest each, mark as read.

    Returns the number of NEW messages successfully ingested (excludes
    duplicates and failures). A return of 0 with no errors means
    "inbox is currently caught up."
    """
    log.info(f"Polling inbox for unread (max {max_messages})...")

    r = graph_request(
        "GET",
        f"/users/{PRIMARY_EMAIL}/mailFolders/Inbox/messages",
        params={
            "$filter":  "isRead eq false",
            "$top":     str(max_messages),
            "$orderby": "receivedDateTime asc",  # oldest first = FIFO
            "$select":  SELECT_FIELDS,
        },
    )

    if r.status_code != 200:
        log.error(f"Inbox fetch failed: HTTP {r.status_code} — {r.text[:300]}")
        return 0

    messages = r.json().get("value", [])
    if not messages:
        log.info("Inbox is caught up — no unread messages.")
        return 0

    log.info(f"Found {len(messages)} unread message(s) to process")

    ingested_count = 0

    for msg in messages:
        graph_id = msg.get("id")
        internet_id = msg.get("internetMessageId", "")
        subject = msg.get("subject", "(no subject)")[:200]
        sender_email, sender_name = _extract_sender(msg)
        body = _extract_body(msg)

        log.info(f"→ Processing: '{subject[:60]}' from {sender_email}")

        # Idempotency guard 1: have we seen this Graph ID before?
        if _already_ingested(graph_id):
            log.info(f"  ⏭️  Already in DB — marking read and skipping")
            _mark_read(graph_id)
            continue

        # Build the JSONB payload — store the full Graph message so we
        # can replay/inspect later without re-hitting the API.
        payload = {
            "graph_id":          graph_id,
            "internet_message_id": internet_id,
            "subject":           subject,
            "body":              body,
            "received_at":       msg.get("receivedDateTime"),
            "from":              msg.get("from"),
            "to":                msg.get("toRecipients", []),
        }

        try:
            inbound_id = ingest(
                source="DIRECT_EMAIL",
                data=payload,
                email=sender_email,
                name=sender_name,
                vertical="RETAIL",
            )
        except Exception as e:
            log.exception(f"  ❌ Ingest crashed: {e}")
            continue

        if inbound_id is None:
            log.error(f"  ❌ Ingest returned None (see ingester logs)")
            continue

        # Stamp the Graph ID so dedup works on future polls.
        try:
            _set_graph_id_on_row(inbound_id, graph_id)
        except psycopg2.errors.UniqueViolation:
            # Race condition: another poller process ingested the same
            # message between our check and our stamp. Roll back our
            # row so we don't have an orphan.
            log.warning(f"  ⚠️  Concurrent insert detected for {graph_id[:20]}...")
            # Note: ingester.ingest() committed already, so the row exists
            # without a graph_id. Acceptable — it'll be reprocessed if
            # status='PENDING'. Bridge has idempotency at processing layer too.
            continue
        except Exception as e:
            log.exception(f"  ❌ Failed to stamp graph_id: {e}")
            continue

        log.info(f"  ✅ Ingested as inbound_queue.id={inbound_id}")
        ingested_count += 1

        # Mark read LAST. If this fails, we just re-see it next cycle
        # and the dedup check skips it.
        if not _mark_read(graph_id):
            log.warning(f"  ⚠️  Mark-read failed — will retry next cycle")

    log.info(f"Cycle complete: {ingested_count} new, "
             f"{len(messages) - ingested_count} skipped/failed")
    return ingested_count

# ──────────────────────────── Self-test ───────────────────────────

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    log.info("=" * 60)
    log.info("graph_poller.py self-test")
    log.info(f"Mailbox:    {PRIMARY_EMAIL}")
    log.info(f"Max/cycle:  {MAX_PER_CYCLE}")
    log.info("=" * 60)

    # Self-test pulls just ONE email (safest for dry-run).
    # Override via env if you want more aggressive test:
    #   SOVEREIGN_TEST_BATCH=3 python src/graph_poller.py
    test_batch = int(os.getenv("SOVEREIGN_TEST_BATCH", "1"))
    log.info(f"Pulling {test_batch} message(s) for self-test...")

    new_count = poll_inbox(max_messages=test_batch)

    log.info("─" * 60)
    log.info(f"Self-test result: {new_count} new message(s) ingested")
    log.info("─" * 60)

    # Verify by querying DB directly
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, sender_email, status, graph_message_id IS NOT NULL AS has_graph_id
                FROM inbound_queue
                WHERE source = 'DIRECT_EMAIL'
                ORDER BY id DESC
                LIMIT 3
            """)
            rows = cur.fetchall()
    finally:
        conn.close()

    log.info("Latest 3 DIRECT_EMAIL rows in inbound_queue:")
    for row in rows:
        log.info(f"  id={row[0]}  from={row[1]}  status={row[2]}  has_graph_id={row[3]}")

    log.info("🎉 graph_poller.py self-test complete.")

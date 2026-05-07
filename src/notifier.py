"""
notifier.py — Sovereign Bridge Track B
Polls outbound_queue for new DRAFT rows and sends Telegram approval cards.
Also exposes notify(level, message) for crash/error alerts (used by Track D).
"""
import os
import sys
import time
import json
import logging
import signal
from datetime import datetime
from pathlib import Path

import requests
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

# ─── Config & Logging ────────────────────────────────────────────────────────
ENV_PATH = Path("/opt/sovereign/config/.env")
load_dotenv(ENV_PATH)

# force=True defeats the ingester import-order trap (gotcha #1 in handoff)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [notifier] %(message)s",
    force=True,
)
log = logging.getLogger("notifier")

TG_TOKEN     = os.getenv("TELEGRAM_BOT_TOKEN")
TG_CHAT_ID   = os.getenv("TELEGRAM_APPROVAL_CHAT_ID")
TG_ENABLED   = os.getenv("TELEGRAM_ALERTS_ENABLED", "true").lower() == "true"
TG_PREFIX    = os.getenv("TELEGRAM_MSG_PREFIX", "[Sovereign]")
POLL_SECS    = int(os.getenv("TELEGRAM_NOTIFIER_POLL_SECONDS", "20"))

DB_HOST = os.getenv("POSTGRES_HOST", "localhost")
DB_PORT = os.getenv("POSTGRES_PORT", "5432")
DB_NAME = os.getenv("POSTGRES_DB", "sovereign")
DB_USER = os.getenv("POSTGRES_USER", "sovereign_admin")
DB_PASS = os.getenv("POSTGRES_PASSWORD")

TG_API = f"https://api.telegram.org/bot{TG_TOKEN}"

# ─── Telegram primitives ─────────────────────────────────────────────────────
def tg_post(method: str, payload: dict, timeout: int = 15) -> dict:
    """POST to Telegram Bot API. Returns parsed JSON or raises."""
    url = f"{TG_API}/{method}"
    r = requests.post(url, json=payload, timeout=timeout)
    try:
        data = r.json()
    except ValueError:
        log.error("Telegram returned non-JSON (status=%s): %s", r.status_code, r.text[:200])
        raise
    if not data.get("ok"):
        log.error("Telegram %s failed: %s", method, data)
    return data


def send_message(text: str, reply_markup: dict | None = None,
                 parse_mode: str = "HTML") -> dict:
    payload = {
        "chat_id": TG_CHAT_ID,
        "text": text,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return tg_post("sendMessage", payload)


def notify(level: str, message: str) -> None:
    """
    Top-level helper for crash/error alerts. Used by other modules.
    level: 'INFO' | 'WARN' | 'ERROR' | 'CRITICAL'
    """
    if not TG_ENABLED:
        log.info("notify() suppressed (TELEGRAM_ALERTS_ENABLED=false): %s", message)
        return
    icon = {"INFO": "ℹ️", "WARN": "⚠️", "ERROR": "🛑", "CRITICAL": "🚨"}.get(level.upper(), "📡")
    text = f"{icon} {TG_PREFIX} <b>{level.upper()}</b>\n\n{message}"
    try:
        send_message(text)
    except Exception as e:
        log.error("notify() failed to send: %s", e)


# ─── DB helpers ──────────────────────────────────────────────────────────────
def db_connect():
    return psycopg2.connect(
        host=DB_HOST, port=DB_PORT, dbname=DB_NAME,
        user=DB_USER, password=DB_PASS,
        cursor_factory=psycopg2.extras.RealDictCursor,
    )


def fetch_pending_drafts(conn, limit: int = 5):
    """Drafts that have never been pushed to Telegram yet."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT o.id, o.inbound_id, o.draft_content, o.created_at,
                   i.raw_payload->>'subject' AS subject,
                   i.raw_payload->>'from'    AS from_addr
            FROM outbound_queue o
            LEFT JOIN inbound_queue i ON i.id = o.inbound_id
            WHERE o.status = 'DRAFT'
              AND o.telegram_notified_at IS NULL
            ORDER BY o.created_at ASC
            LIMIT %s
        """, (limit,))
        return cur.fetchall()


def mark_notified(conn, outbound_id: int, telegram_message_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE outbound_queue
               SET telegram_notified_at = NOW(),
                   telegram_message_id  = %s
             WHERE id = %s
        """, (telegram_message_id, outbound_id))
    conn.commit()


# ─── Card formatting ─────────────────────────────────────────────────────────
def truncate(s: str | None, n: int = 400) -> str:
    if not s:
        return "(empty)"
    s = str(s)
    return s if len(s) <= n else s[:n] + "…"


def build_card_text(row: dict) -> str:
    subj = truncate(row.get("subject") or "(no subject)", 120)
    frm  = truncate(row.get("from_addr") or "(unknown sender)", 120)
    draft = truncate(row.get("draft_content"), 600)
    return (
        f"{TG_PREFIX} 📬 <b>Draft #{row['id']}</b>\n"
        f"<b>From:</b> {frm}\n"
        f"<b>Subject:</b> {subj}\n\n"
        f"<b>Proposed reply:</b>\n<pre>{draft}</pre>"
    )


def build_card_keyboard(outbound_id: int) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Approve", "callback_data": f"approve:{outbound_id}"},
                {"text": "✏️ Edit",    "callback_data": f"edit:{outbound_id}"},
                {"text": "❌ Reject",  "callback_data": f"reject:{outbound_id}"},
            ],
            [
                {"text": "📄 Full Draft", "callback_data": f"fulldraft:{outbound_id}"},
                {"text": "📨 Full Email", "callback_data": f"fullemail:{outbound_id}"},
            ],
        ]
    }


# ─── Main loop ───────────────────────────────────────────────────────────────
_should_stop = False
def _handle_signal(signum, frame):
    global _should_stop
    log.info("Received signal %s, shutting down after current cycle.", signum)
    _should_stop = True


def process_once() -> int:
    """One poll cycle. Returns number of cards sent."""
    sent = 0
    conn = db_connect()
    try:
        rows = fetch_pending_drafts(conn)
        if not rows:
            return 0
        log.info("Found %d new DRAFT row(s) to notify.", len(rows))
        for row in rows:
            try:
                text = build_card_text(row)
                kb   = build_card_keyboard(row["id"])
                resp = send_message(text, reply_markup=kb)
                if resp.get("ok"):
                    msg_id = resp["result"]["message_id"]
                    mark_notified(conn, row["id"], msg_id)
                    log.info("Sent card for outbound_id=%s as tg_msg_id=%s",
                             row["id"], msg_id)
                    sent += 1
                else:
                    log.error("Telegram refused card for outbound_id=%s: %s",
                              row["id"], resp)
            except Exception as e:
                log.exception("Error sending card for outbound_id=%s: %s",
                              row.get("id"), e)
    finally:
        conn.close()
    return sent


def main_loop():
    log.info("Notifier starting. Poll interval: %ss. Chat ID: %s",
             POLL_SECS, TG_CHAT_ID)
    if not TG_TOKEN or not TG_CHAT_ID:
        log.critical("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_APPROVAL_CHAT_ID — exiting.")
        sys.exit(1)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    cycle = 0
    while not _should_stop:
        cycle += 1
        try:
            sent = process_once()
            if sent:
                log.info("Cycle %d: sent %d card(s).", cycle, sent)
            else:
                log.debug("Cycle %d: no new drafts.", cycle)
        except Exception as e:
            log.exception("Cycle %d crashed: %s", cycle, e)
            # back off slightly on errors
            time.sleep(min(POLL_SECS * 2, 60))
            continue
        # sleep in 1s slices so SIGTERM is responsive
        for _ in range(POLL_SECS):
            if _should_stop:
                break
            time.sleep(1)
    log.info("Notifier stopped cleanly.")


# ─── Entry point ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if "--once" in sys.argv:
        # Smoke test mode: one cycle, then exit
        n = process_once()
        log.info("--once complete. Cards sent: %d", n)
        sys.exit(0)
    main_loop()

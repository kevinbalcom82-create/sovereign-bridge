"""
approval_handler.py — Sovereign Bridge Track B
Long-polls Telegram getUpdates and processes approval interactions.
"""
import os
import sys
import json
import time
import signal
import logging
from pathlib import Path
from datetime import datetime

import requests
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

ENV_PATH = Path("/opt/sovereign/config/.env")
load_dotenv(ENV_PATH)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [handler] %(message)s",
    force=True,
)
log = logging.getLogger("handler")

TG_TOKEN          = os.getenv("TELEGRAM_BOT_TOKEN")
TG_CHAT_ID        = os.getenv("TELEGRAM_APPROVAL_CHAT_ID")
TG_PREFIX         = os.getenv("TELEGRAM_MSG_PREFIX", "[Sovereign]")
LONG_POLL_TIMEOUT = int(os.getenv("TELEGRAM_HANDLER_LONG_POLL_TIMEOUT", "25"))

DB_HOST = os.getenv("POSTGRES_HOST", "localhost")
DB_PORT = os.getenv("POSTGRES_PORT", "5432")
DB_NAME = os.getenv("POSTGRES_DB", "sovereign")
DB_USER = os.getenv("POSTGRES_USER")
DB_PASS = os.getenv("POSTGRES_PASSWORD")

TG_API = f"https://api.telegram.org/bot{TG_TOKEN}"
OFFSET_FILE = Path("/opt/sovereign/data/tg_offset.json")
OFFSET_FILE.parent.mkdir(parents=True, exist_ok=True)


def tg_post(method, payload, timeout=30):
    r = requests.post(f"{TG_API}/{method}", json=payload, timeout=timeout)
    try:
        return r.json()
    except ValueError:
        log.error("Non-JSON from %s: %s", method, r.text[:200])
        return {"ok": False}


def tg_get(method, params, timeout=60):
    r = requests.get(f"{TG_API}/{method}", params=params, timeout=timeout)
    try:
        return r.json()
    except ValueError:
        log.error("Non-JSON from %s: %s", method, r.text[:200])
        return {"ok": False}


def send_message(text, parse_mode="HTML", reply_to=None):
    p = {"chat_id": TG_CHAT_ID, "text": text, "parse_mode": parse_mode,
         "disable_web_page_preview": True}
    if reply_to:
        p["reply_to_message_id"] = reply_to
    return tg_post("sendMessage", p)


def edit_message_text(message_id, text, parse_mode="HTML"):
    return tg_post("editMessageText", {
        "chat_id": TG_CHAT_ID, "message_id": message_id,
        "text": text, "parse_mode": parse_mode,
        "disable_web_page_preview": True,
    })


def answer_callback(cbq_id, text="", show_alert=False):
    return tg_post("answerCallbackQuery", {
        "callback_query_id": cbq_id, "text": text, "show_alert": show_alert,
    })


def load_offset():
    if not OFFSET_FILE.exists():
        return 0
    try:
        return int(json.loads(OFFSET_FILE.read_text()).get("offset", 0))
    except Exception:
        return 0


def save_offset(offset):
    try:
        OFFSET_FILE.write_text(json.dumps({"offset": offset}))
    except Exception as e:
        log.error("offset save failed: %s", e)


def db_connect():
    return psycopg2.connect(
        host=DB_HOST, port=DB_PORT, dbname=DB_NAME,
        user=DB_USER, password=DB_PASS,
        cursor_factory=psycopg2.extras.RealDictCursor,
    )


def fetch_outbound(conn, outbound_id):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT o.id, o.status, o.draft_content, o.telegram_message_id,
                   o.inbound_id,
                   i.raw_payload->>'subject' AS subject,
                   i.raw_payload->>'from'    AS from_addr,
                   i.raw_payload->>'body'    AS inbound_body
            FROM outbound_queue o
            LEFT JOIN inbound_queue i ON i.id = o.inbound_id
            WHERE o.id = %s
        """, (outbound_id,))
        return cur.fetchone()


def set_status_approved(conn, outbound_id):
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE outbound_queue SET status='APPROVED', approved_at=NOW()
             WHERE id=%s AND status IN ('DRAFT','AWAITING_EDIT')
            RETURNING id
        """, (outbound_id,))
        ok = cur.fetchone() is not None
    conn.commit()
    return ok


def set_status_rejected(conn, outbound_id):
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE outbound_queue SET status='REJECTED', rejected_at=NOW()
             WHERE id=%s AND status IN ('DRAFT','AWAITING_EDIT')
            RETURNING id
        """, (outbound_id,))
        ok = cur.fetchone() is not None
    conn.commit()
    return ok


def set_status_awaiting_edit(conn, outbound_id):
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE outbound_queue SET status='AWAITING_EDIT'
             WHERE id=%s AND status='DRAFT'
            RETURNING id
        """, (outbound_id,))
        ok = cur.fetchone() is not None
    conn.commit()
    return ok


def save_edited_content_and_approve(conn, outbound_id, text):
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE outbound_queue
               SET edited_content=%s, status='APPROVED', approved_at=NOW()
             WHERE id=%s AND status='AWAITING_EDIT'
            RETURNING id
        """, (text, outbound_id))
        ok = cur.fetchone() is not None
    conn.commit()
    return ok


def fetch_one_awaiting_edit(conn):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, telegram_message_id FROM outbound_queue
             WHERE status='AWAITING_EDIT' ORDER BY id ASC LIMIT 1
        """)
        return cur.fetchone()


def fetch_status_counts(conn):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT status, COUNT(*)::int AS n FROM outbound_queue
             GROUP BY status ORDER BY status
        """)
        return {r["status"]: r["n"] for r in cur.fetchall()}

def truncate(s, n=3500):
    if not s:
        return "(empty)"
    s = str(s)
    return s if len(s) <= n else s[:n] + "…"


def hhmm():
    return datetime.now().strftime("%H:%M")


def is_authorized(update):
    if "callback_query" in update:
        chat = update["callback_query"].get("message", {}).get("chat", {})
    elif "message" in update:
        chat = update["message"].get("chat", {})
    else:
        return False
    return str(chat.get("id")) == str(TG_CHAT_ID)


def handle_approve(conn, outbound_id, message_id, cbq_id):
    row = fetch_outbound(conn, outbound_id)
    if not row:
        answer_callback(cbq_id, "Row not found.", show_alert=True)
        return
    if row["status"] not in ("DRAFT", "AWAITING_EDIT"):
        answer_callback(cbq_id, f"Already {row['status']}.", show_alert=True)
        return
    if set_status_approved(conn, outbound_id):
        edit_message_text(message_id,
            f"{TG_PREFIX} ✅ <b>Approved at {hhmm()}</b>\n"
            f"Draft #{outbound_id} queued for sending.")
        answer_callback(cbq_id, "Approved ✅")
        log.info("APPROVED outbound_id=%s", outbound_id)
    else:
        answer_callback(cbq_id, "DB race?", show_alert=True)


def handle_reject(conn, outbound_id, message_id, cbq_id):
    row = fetch_outbound(conn, outbound_id)
    if not row:
        answer_callback(cbq_id, "Row not found.", show_alert=True)
        return
    if row["status"] not in ("DRAFT", "AWAITING_EDIT"):
        answer_callback(cbq_id, f"Already {row['status']}.", show_alert=True)
        return
    if set_status_rejected(conn, outbound_id):
        edit_message_text(message_id,
            f"{TG_PREFIX} ❌ <b>Rejected at {hhmm()}</b>\n"
            f"Draft #{outbound_id} will not be sent.")
        answer_callback(cbq_id, "Rejected ❌")
        log.info("REJECTED outbound_id=%s", outbound_id)
    else:
        answer_callback(cbq_id, "DB race?", show_alert=True)


def handle_edit_request(conn, outbound_id, message_id, cbq_id):
    row = fetch_outbound(conn, outbound_id)
    if not row:
        answer_callback(cbq_id, "Row not found.", show_alert=True)
        return
    if row["status"] != "DRAFT":
        answer_callback(cbq_id,
            f"Status is {row['status']}; only DRAFT can be edited.",
            show_alert=True)
        return
    existing = fetch_one_awaiting_edit(conn)
    if existing and existing["id"] != outbound_id:
        answer_callback(cbq_id,
            f"Draft #{existing['id']} already awaiting edit. Finish first.",
            show_alert=True)
        return
    if set_status_awaiting_edit(conn, outbound_id):
        edit_message_text(message_id,
            f"{TG_PREFIX} ✏️ <b>Awaiting your edit</b>\n"
            f"Draft #{outbound_id} — reply with the replacement text. "
            f"Next non-command message becomes the approved reply.")
        answer_callback(cbq_id, "Send replacement text now")
        log.info("AWAITING_EDIT outbound_id=%s", outbound_id)
    else:
        answer_callback(cbq_id, "DB race?", show_alert=True)


def handle_full_draft(conn, outbound_id, cbq_id):
    row = fetch_outbound(conn, outbound_id)
    if not row:
        answer_callback(cbq_id, "Row not found.", show_alert=True)
        return
    body = truncate(row["draft_content"], 3500)
    send_message(f"{TG_PREFIX} 📄 <b>Full Draft #{outbound_id}</b>\n<pre>{body}</pre>")
    answer_callback(cbq_id, "Sent")


def handle_full_email(conn, outbound_id, cbq_id):
    row = fetch_outbound(conn, outbound_id)
    if not row:
        answer_callback(cbq_id, "Row not found.", show_alert=True)
        return
    body = truncate(row.get("inbound_body"), 3500)
    subj = row.get("subject") or "(no subject)"
    frm = row.get("from_addr") or "(unknown)"
    send_message(f"{TG_PREFIX} 📨 <b>Full Inbound</b>\n"
                 f"<b>From:</b> {frm}\n<b>Subject:</b> {subj}\n\n<pre>{body}</pre>")
    answer_callback(cbq_id, "Sent")


def handle_status_command(conn):
    counts = fetch_status_counts(conn)
    if not counts:
        send_message(f"{TG_PREFIX} 📊 outbound_queue is empty.")
        return
    lines = [f"{TG_PREFIX} 📊 <b>outbound_queue status</b>"]
    for k, v in counts.items():
        lines.append(f"  • <b>{k}</b>: {v}")
    send_message("\n".join(lines))


def handle_edit_reply(conn, text, message_id):
    pending = fetch_one_awaiting_edit(conn)
    if not pending:
        log.info("Free-text received but no row AWAITING_EDIT; ignoring.")
        return
    outbound_id = pending["id"]
    card_msg_id = pending["telegram_message_id"]
    if save_edited_content_and_approve(conn, outbound_id, text):
        if card_msg_id:
            edit_message_text(card_msg_id,
                f"{TG_PREFIX} ✅ <b>Edited & Approved at {hhmm()}</b>\n"
                f"Draft #{outbound_id} — replacement saved.")
        send_message(f"{TG_PREFIX} ✅ Saved {len(text)} char edit for "
                     f"draft #{outbound_id}. Approved.",
                     reply_to=message_id)
        log.info("EDITED+APPROVED outbound_id=%s (%d chars)",
                 outbound_id, len(text))
    else:
        send_message(f"{TG_PREFIX} ⚠️ Could not save edit — DB race?",
                     reply_to=message_id)


def process_update(update):
    if not is_authorized(update):
        log.warning("Unauthorized update dropped: %s",
                    json.dumps(update)[:200])
        return
    conn = db_connect()
    try:
        if "callback_query" in update:
            cbq = update["callback_query"]
            cbq_id = cbq["id"]
            data = cbq.get("data", "")
            message_id = cbq["message"]["message_id"]
            try:
                action, _, sid = data.partition(":")
                outbound_id = int(sid)
            except ValueError:
                answer_callback(cbq_id, "Malformed callback.", show_alert=True)
                return
            if action == "approve":
                handle_approve(conn, outbound_id, message_id, cbq_id)
            elif action == "reject":
                handle_reject(conn, outbound_id, message_id, cbq_id)
            elif action == "edit":
                handle_edit_request(conn, outbound_id, message_id, cbq_id)
            elif action == "fulldraft":
                handle_full_draft(conn, outbound_id, cbq_id)
            elif action == "fullemail":
                handle_full_email(conn, outbound_id, cbq_id)
            else:
                answer_callback(cbq_id, f"Unknown: {action}", show_alert=True)
        elif "message" in update:
            msg = update["message"]
            text = (msg.get("text") or "").strip()
            message_id = msg.get("message_id")
            if not text:
                return
            if text.startswith("/status"):
                handle_status_command(conn)
            elif text.startswith("/"):
                log.info("Unknown command: %s", text[:40])
            else:
                handle_edit_reply(conn, text, message_id)
    finally:
        conn.close()


_should_stop = False
def _handle_signal(signum, frame):
    global _should_stop
    log.info("Signal %s received; stopping after current poll.", signum)
    _should_stop = True


def main_loop():
    if not TG_TOKEN or not TG_CHAT_ID:
        log.critical("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_APPROVAL_CHAT_ID.")
        sys.exit(1)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    offset = load_offset()
    log.info("Handler starting. Long-poll timeout: %ss. Offset: %s. Chat ID: %s",
             LONG_POLL_TIMEOUT, offset, TG_CHAT_ID)

    while not _should_stop:
        try:
            resp = tg_get("getUpdates", {
                "timeout": LONG_POLL_TIMEOUT,
                "offset": offset,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            }, timeout=LONG_POLL_TIMEOUT + 10)
            if not resp.get("ok"):
                log.error("getUpdates failed: %s", resp)
                time.sleep(5)
                continue
            for update in resp.get("result", []):
                update_id = update["update_id"]
                try:
                    process_update(update)
                except Exception as e:
                    log.exception("process_update crashed: %s", e)
                offset = update_id + 1
                save_offset(offset)
        except requests.exceptions.ReadTimeout:
            continue
        except Exception as e:
            log.exception("Main loop error: %s", e)
            time.sleep(5)
    log.info("Handler stopped cleanly.")


if __name__ == "__main__":
    if "--smoke" in sys.argv:
        # One-shot non-blocking probe: getUpdates with timeout=0
        offset = load_offset()
        resp = tg_get("getUpdates",
                      {"timeout": 0, "offset": offset,
                       "allowed_updates": json.dumps(["message","callback_query"])},
                      timeout=10)
        log.info("Smoke test getUpdates ok=%s, %d update(s) pending.",
                 resp.get("ok"), len(resp.get("result", [])))
        sys.exit(0 if resp.get("ok") else 1)
    main_loop()

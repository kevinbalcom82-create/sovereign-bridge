#!/usr/bin/env python3
"""
bridge.py — Sovereign Email Bridge (Production)

Polls Microsoft 365 inbox via IMAP, classifies via Three-Layer routing,
drafts replies via 7B Architect, persists to PostgreSQL, marks read.

Designed for headless Mac Mini operation. Strict memory discipline
to prevent kernel panics on Apple Silicon unified memory.
"""

import os
import sys
import time
import json
import logging
import imaplib
import email
from email.header import decode_header
from datetime import datetime
from pathlib import Path

import requests
import psycopg2
from dotenv import load_dotenv
import psutil

# ───────────────────────── Configuration ──────────────────────────

load_dotenv("/opt/sovereign/config/.env")

PRIMARY_EMAIL    = os.getenv("PRIMARY_EMAIL")
APP_PASSWORD     = os.getenv("SMTP_APP_PASSWORD")
IMAP_HOST        = "outlook.office365.com"
IMAP_PORT        = 993

DB_HOST          = os.getenv("DB_HOST", "localhost")
DB_PORT          = int(os.getenv("DB_PORT", "5432"))
DB_NAME          = os.getenv("DB_NAME", "sovereign")
DB_USER          = os.getenv("DB_USER", "sovereign")
DB_PASSWORD      = os.getenv("DB_PASSWORD")

OLLAMA_HOST      = "http://localhost:11434"
SHIELD_MODEL     = "qwen2.5:1.5b"
ARCHITECT_MODEL  = "mistral:7b"

POLL_INTERVAL    = 60
MIN_FREE_GB      = 8.0
MAX_EMAILS_PER_CYCLE = 5

LOG_PATH = Path("/opt/sovereign/logs/bridge.log")
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

# ───────────────────────────── Logging ─────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("sovereign")

# ──────────────────────── Three-Layer Keywords ────────────────────

RESCUE_KEYWORDS = [
    "invoice", "purchase order", "wholesale", "bulk order",
    "suncoasttreasures", "etsy order", "quote request",
]

BLOCK_KEYWORDS = [
    "seo services", "crypto", "nigerian prince", "hardware upgrade",
    "our new crm", "increase your ranking", "guest post",
    "lead generation", "backlinks", "web design services",
]

# ─────────────────────── Memory Management ────────────────────────

def free_ram_gb() -> float:
    return psutil.virtual_memory().available / (1024 ** 3)

def wait_for_memory(min_free_gb: float = MIN_FREE_GB, max_wait_sec: int = 60):
    waited = 0
    while waited < max_wait_sec:
        free = free_ram_gb()
        if free >= min_free_gb:
            return
        log.warning(f"Low RAM: {free:.1f}GB free, waiting... ({waited}s)")
        time.sleep(2)
        waited += 2
    raise MemoryError(f"Insufficient RAM after {max_wait_sec}s; aborting cycle")

def force_unload(model: str):
    """Explicit unload — belt-and-suspenders with keep_alive=0."""
    try:
        requests.post(
            f"{OLLAMA_HOST}/api/generate",
            json={"model": model, "keep_alive": 0, "prompt": ""},
            timeout=10,
        )
        log.info(f"Unloaded model: {model}")
    except Exception as e:
        log.warning(f"Unload signal for {model} failed (non-fatal): {e}")
    time.sleep(3)

# ────────────────────────── Ollama Calls ──────────────────────────

def call_ollama(model: str, prompt: str, system: str = "", num_ctx: int = 2048) -> str:
    wait_for_memory()
    log.info(f"Calling {model} (free RAM: {free_ram_gb():.1f}GB)")
    try:
        r = requests.post(
            f"{OLLAMA_HOST}/api/generate",
            json={
                "model": model,
                "prompt": prompt,
                "system": system,
                "stream": False,
                "keep_alive": 0,
                "options": {
                    "num_ctx": num_ctx,
                    "temperature": 0.3,
                },
            },
            timeout=180,
        )
        r.raise_for_status()
        return r.json()["response"].strip()
    except requests.exceptions.Timeout:
        log.error(f"{model} timed out")
        raise
    except Exception as e:
        log.error(f"{model} call failed: {e}")
        raise

# ────────────────────── Three-Layer Router ────────────────────────

SHIELD_SYSTEM = """You are an email classifier. Read the email and respond with EXACTLY one word:
REAL — legitimate business email needing a response
JUNK — spam, marketing, automated noise
EDGE — uncertain, looks borderline
Respond with ONLY the single word, no explanation."""

def classify(subject: str, sender: str, body: str) -> str:
    """Returns 'PASS' or 'BLOCK'. Implements all three layers."""
    haystack = f"{subject} {sender} {body}".lower()

    for kw in RESCUE_KEYWORDS:
        if kw.lower() in haystack:
            log.info(f"RESCUE override: matched '{kw}'")
            return "PASS"

    for kw in BLOCK_KEYWORDS:
        if kw.lower() in haystack:
            log.info(f"BLOCK override: matched '{kw}'")
            return "BLOCK"

    prompt = f"From: {sender}\nSubject: {subject}\n\n{body[:1500]}"
    try:
        verdict = call_ollama(SHIELD_MODEL, prompt, SHIELD_SYSTEM, num_ctx=1024).upper()
    except Exception:
        log.warning("Shield failed — defaulting to PASS for human review")
        return "PASS"
    finally:
        force_unload(SHIELD_MODEL)

    if "REAL" in verdict:
        return "PASS"
    if "EDGE" in verdict:
        log.info("EDGE verdict — passing for human review")
        return "PASS"
    return "BLOCK"

# ──────────────────────── Architect Drafter ───────────────────────

ARCHITECT_SYSTEM = """You are a professional assistant for Suncoast Treasures LLC.
Draft a polite, concise reply to the email below. Do NOT send it — this is a draft
for human review. Sign as 'Suncoast Treasures Team'. Keep it under 150 words."""

def draft_reply(subject: str, sender: str, body: str) -> str:
    prompt = f"From: {sender}\nSubject: {subject}\n\n{body[:3000]}"
    try:
        return call_ollama(ARCHITECT_MODEL, prompt, ARCHITECT_SYSTEM, num_ctx=4096)
    finally:
        force_unload(ARCHITECT_MODEL)

# ──────────────────────────── Database ────────────────────────────

def db_connect():
    return psycopg2.connect(
        host=DB_HOST, port=DB_PORT, dbname=DB_NAME,
        user=DB_USER, password=DB_PASSWORD,
        connect_timeout=10,
    )

def save_draft(msg_id, sender, subject, body, verdict, ai_draft):
    conn = db_connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO inbound_queue
                    (message_id, sender, subject, body, verdict, ai_draft, received_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (message_id) DO NOTHING
                """,
                (msg_id, sender, subject, body, verdict, ai_draft, datetime.utcnow()),
            )
        log.info(f"Saved to DB: {msg_id} ({verdict})")
    finally:
        conn.close()

# ───────────────────────────── IMAP ───────────────────────────────

def decode_str(s) -> str:
    if s is None:
        return ""
    if isinstance(s, bytes):
        try:
            return s.decode("utf-8", errors="replace")
        except Exception:
            return s.decode("latin-1", errors="replace")
    parts = decode_header(s)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            out.append(text.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out)

def extract_body(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and \
               "attachment" not in str(part.get("Content-Disposition", "")):
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or "utf-8",
                                          errors="replace")
        return ""
    payload = msg.get_payload(decode=True)
    if payload:
        return payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
    return ""

def process_one_email(imap, num):
    status, data = imap.fetch(num, "(RFC822)")
    if status != "OK":
        log.error(f"Fetch failed for {num!r}")
        return

    raw = data[0][1]
    msg = email.message_from_bytes(raw)

    msg_id   = decode_str(msg.get("Message-ID", f"<no-id-{num.decode()}>"))
    sender   = decode_str(msg.get("From", ""))
    subject  = decode_str(msg.get("Subject", ""))
    body     = extract_body(msg)

    log.info(f"Processing: {subject[:60]} from {sender[:40]}")

    verdict = classify(subject, sender, body)

    ai_draft = None
    if verdict == "PASS":
        try:
            ai_draft = draft_reply(subject, sender, body)
        except Exception as e:
            log.error(f"Architect draft failed: {e}")
            ai_draft = None

    save_draft(msg_id, sender, subject, body, verdict, ai_draft)

    imap.store(num, "+FLAGS", "\\Seen")
    log.info(f"Marked {msg_id} as read")

def process_inbox():
    log.info("Connecting to IMAP...")
    imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    try:
        imap.login(PRIMARY_EMAIL, APP_PASSWORD)
        imap.select("INBOX")

        status, data = imap.search(None, "UNSEEN")
        if status != "OK":
            log.error("IMAP search failed")
            return

        ids = data[0].split()
        if not ids:
            log.info("No unread emails.")
            return

        log.info(f"Found {len(ids)} unread email(s); processing up to {MAX_EMAILS_PER_CYCLE}")

        for num in ids[:MAX_EMAILS_PER_CYCLE]:
            try:
                process_one_email(imap, num)
            except Exception as e:
                log.exception(f"Failed processing email {num!r}: {e}")
                continue
    finally:
        try:
            imap.logout()
        except Exception:
            pass

# ─────────────────────────── Main Loop ────────────────────────────

def main():
    log.info("=" * 60)
    log.info("Sovereign Bridge starting")
    log.info(f"Free RAM at startup: {free_ram_gb():.1f}GB")
    log.info("=" * 60)

    if not all([PRIMARY_EMAIL, APP_PASSWORD, DB_PASSWORD]):
        log.critical("Missing required env vars. Aborting.")
        sys.exit(1)

    while True:
        try:
            process_inbox()
        except MemoryError as e:
            log.critical(f"Memory abort: {e}")
            time.sleep(120)
        except imaplib.IMAP4.error as e:
            log.error(f"IMAP error: {e}")
            time.sleep(30)
        except Exception as e:
            log.exception(f"Unexpected error in main loop: {e}")
            time.sleep(30)
        else:
            log.info(f"Cycle complete. Sleeping {POLL_INTERVAL}s.")
            time.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Shutdown requested. Bye.")
        sys.exit(0)

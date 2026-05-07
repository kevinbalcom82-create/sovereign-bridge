#!/usr/bin/env python3
"""
prospector.py — Cold outbound prospecting daemon.

Reads prospects from a CSV, drafts personalized cold emails using the
local Ollama model, and queues them as DRAFT rows in outbound_queue
with kind='OUTBOUND_COLD'. From there, the existing notifier.py and
approval_handler.py handle Telegram approval, and dispatcher.py
(once patched) handles the actual /sendMail.

Run modes:
    python prospector.py --csv /path/to/prospects.csv      # ingest CSV, draft all
    python prospector.py --csv /path/to/prospects.csv -n 5 # draft only 5 rows
    python prospector.py --dry-run                         # don't write to DB
"""
import os
import sys
import csv
import json
import time
import logging
import argparse
from pathlib import Path
from typing import Optional

import psycopg2
import psycopg2.extras
import requests
from dotenv import load_dotenv

load_dotenv(Path("/opt/sovereign/config/.env"))

sys.path.insert(0, "/opt/sovereign/src")
from db import get_connection

LOG_PATH = Path("/opt/sovereign/logs/prospector.log")
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("sovereign.prospector")

# ─────────────────────── Config ──────────────────────────────────

OLLAMA_BASE = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_OUTBOUND_MODEL", "llama3.1:8b")
PROMPT_PATH = Path("/opt/sovereign/prompts/outbound_cold.txt")
AGENT_ID = "PROSPECTOR_V1"

# ─────────────────────── Ollama helper ───────────────────────────

def ollama_generate(prompt: str, timeout: int = 120) -> Optional[str]:
    """Call local Ollama, return generated text or None on failure."""
    try:
        r = requests.post(
            f"{OLLAMA_BASE}/api/generate",
            json={
                "model": OLLAMA_MODEL,
                "prompt": prompt,
                "stream": False,
                "options": {
                    "temperature": 0.7,
                    "top_p": 0.9,
                    "num_predict": 400,
                },
            },
            timeout=timeout,
        )
        r.raise_for_status()
        return r.json().get("response", "").strip()
    except Exception as e:
        log.error(f"Ollama call failed: {e}")
        return None


# ─────────────────────── Output sanitizer ────────────────────────

def sanitize_draft(text: str) -> str:
    """Strip forbidden characters and patterns the model sometimes ignores."""
    if not text:
        return text
    # Em-dashes -> period+space (preserves sentence rhythm)
    text = text.replace("\u2014", ". ")
    # En-dashes -> hyphen
    text = text.replace("\u2013", "-")
    # Smart quotes -> straight quotes
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    text = text.replace("\u2018", "'").replace("\u2019", "'")
    # Strip leading "Subject:" line if model added one despite instructions
    lines = text.strip().split("\n")
    if lines and lines[0].lower().startswith("subject:"):
        lines = lines[1:]
    # Strip leading/trailing markdown code fences
    out = "\n".join(lines).strip()
    if out.startswith("```"):
        out = out.split("\n", 1)[1] if "\n" in out else out
    if out.endswith("```"):
        out = out.rsplit("\n", 1)[0] if "\n" in out else out
    # Collapse triple+ newlines to double
    while "\n\n\n" in out:
        out = out.replace("\n\n\n", "\n\n")
    return out.strip()

# ─────────────────────── Prompt builder ──────────────────────────

def build_prompt(prospect: dict) -> str:
    """Fill the cold-email prompt template with prospect data."""
    template = PROMPT_PATH.read_text()
    return template.format(
        prospect_name=prospect.get("name", "there"),
        company_name=prospect.get("company", "your company"),
        industry=prospect.get("industry", "small business"),
        website_context=prospect.get("website_context", "(not researched)"),
        personalization_hook=prospect.get("hook", "your business workflow"),
    )

# ─────────────────────── Subject line generation ─────────────────

def generate_subject(prospect: dict, body: str) -> str:
    """Quick second Ollama call for subject line."""
    p = (
        f"Generate a SHORT (under 8 words) email subject line for this cold email "
        f"to {prospect.get('name','prospect')} at {prospect.get('company','their company')}. "
        f"NO buzzwords. NO 'Quick Question'. Make it specific.\n\n"
        f"Email body:\n{body[:400]}\n\n"
        f"Return ONLY the subject line, nothing else."
    )
    subject = ollama_generate(p, timeout=30)
    if not subject:
        return f"Quick note for {prospect.get('company','your team')}"
    # Strip quotes and any leading "Subject:"
    subject = subject.strip().strip('"').strip("'")
    if subject.lower().startswith("subject:"):
        subject = subject[8:].strip()
    return subject[:120]

# ─────────────────────── DB writer ───────────────────────────────

def queue_outbound(prospect: dict, subject: str, body: str, dry_run: bool = False) -> Optional[int]:
    """Insert a DRAFT row into outbound_queue with kind='OUTBOUND_COLD'."""
    if dry_run:
        log.info(f"[DRY_RUN] Would queue: to={prospect['email']} subj='{subject}'")
        log.info(f"[DRY_RUN] Body preview:\n{body[:1500]}\n---")
        return None

    conn = get_connection()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO outbound_queue
                    (kind, recipient_id, recipient_email, subject,
                     draft_content, agent_id, status, prospect_metadata, inbound_id)
                VALUES
                    ('OUTBOUND_COLD', %s, %s, %s, %s, %s, 'DRAFT', %s, NULL)
                RETURNING id
                """,
                (
                    prospect["email"],
                    prospect["email"],
                    subject,
                    body,
                    AGENT_ID,
                    json.dumps(prospect),
                ),
            )
            new_id = cur.fetchone()[0]
            log.info(f"  💾 Queued as outbound_queue.id={new_id}")
            return new_id
    finally:
        conn.close()

# ─────────────────────── Main ingest loop ────────────────────────

def process_csv(csv_path: Path, limit: Optional[int], dry_run: bool) -> int:
    """Read CSV, draft for each row, queue to DB."""
    if not csv_path.exists():
        log.error(f"CSV not found: {csv_path}")
        return 0

    if not PROMPT_PATH.exists():
        log.error(f"Prompt template not found: {PROMPT_PATH}")
        return 0

    processed = 0
    with csv_path.open() as f:
        reader = csv.DictReader(f)
        for i, row in enumerate(reader):
            if limit and processed >= limit:
                log.info(f"Hit limit of {limit}, stopping.")
                break

            prospect = {k.strip(): (v or "").strip() for k, v in row.items()}

            if not prospect.get("email"):
                log.warning(f"Row {i+1}: missing email, skipping")
                continue

            log.info(f"→ [{i+1}] Drafting for {prospect.get('name','?')} @ {prospect.get('company','?')} <{prospect['email']}>")

            prompt = build_prompt(prospect)
            body = ollama_generate(prompt)
            if not body:
                log.error(f"  ❌ Draft generation failed, skipping")
                continue

            body = sanitize_draft(body)
            subject = generate_subject(prospect, body)
            log.info(f"  📝 Subject: {subject}")

            queue_outbound(prospect, subject, body, dry_run=dry_run)
            processed += 1

            # Be nice to Ollama
            time.sleep(1)

    log.info(f"Done. Processed {processed} prospect(s).")
    return processed

# ─────────────────────── Entry point ─────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Sovereign Cold Outbound Prospector")
    parser.add_argument("--csv", required=True, help="Path to prospects CSV")
    parser.add_argument("-n", "--limit", type=int, default=None, help="Max rows to process")
    parser.add_argument("--dry-run", action="store_true", help="Don't write to DB")
    args = parser.parse_args()

    log.info(f"Sovereign Prospector starting (model={OLLAMA_MODEL}, dry_run={args.dry_run})")
    process_csv(Path(args.csv), args.limit, args.dry_run)

if __name__ == "__main__":
    main()

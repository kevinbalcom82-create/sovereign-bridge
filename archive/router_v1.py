import os
import sys
import json
import requests
import psycopg2.extras
import logging
from db import get_connection

os.makedirs("/opt/sovereign/logs", exist_ok=True)

logger = logging.getLogger("sovereign_router")
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter('%(message)s'))
    logger.addHandler(handler)

# --- CONFIGURATION & POLICIES ---
YELLOW = "\033[93m"
GREEN = "\033[92m"
RED = "\033[91m"
RESET = "\033[0m"

# 1. Deterministic BLOCK (Catches spam the AI misses & enforces 'NO' policies)
BLOCK_KEYWORDS = [
    "1000x", "altcoin", "presale", "click here to buy", "prince", "bank details", "transfer",
    "top rankings", "page 1 of google", "guarantee", "cheap web developers", "$15/hr", "offshore",
    "internship", "hiring", "graduating", "our new tool", "our software", "broken", "fix it"
]

# 2. Deterministic RESCUE (Catches leads the AI misses & enforces 'YES' policies)
RESCUE_KEYWORDS = [
    "budget", "timeline", "pricing", "can you build", "replace our", "zapier", 
    "interested in", "interview", "article", "piece on"
]

SHIELD_SYSTEM = "Reply EXACTLY and ONLY with YES or NO. Is this a business lead?"
ARCHITECT_SYSTEM = "You are Kevin Balcom. Draft a professional reply. Sign off as Kevin Balcom, Suncoast Treasures LLC."
SIGN_OFF_BLOCK = "Best regards,\n\nKevin Balcom\nLead Engineer / Founder\nSuncoast Treasures LLC"

def call_ollama(model, prompt, system_prompt=None):
    try:
        r = requests.post("http://localhost:11434/api/generate", 
                          json={"model": model, "prompt": prompt, "system": system_prompt, "stream": False}, 
                          timeout=120)
        return r.json().get("response", "").strip()
    except: return None

def process_queue():
    conn = get_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM inbound_queue WHERE status = 'PENDING' LIMIT 5 FOR UPDATE SKIP LOCKED;")
    items = cur.fetchall()
    
    if not items:
        print("SIGNAL:QUEUE_EMPTY") 
        cur.close(); conn.close()
        return

    for item in items:
        print(f"--- Processing ID {item['id']} ---")
        raw = item['raw_payload']
        message_text = raw.get("message", str(raw)) if isinstance(raw, dict) else str(raw)
        msg_lower = message_text.lower()

        # LAYER 1: AI SHIELD INITIAL DECISION
        check = call_ollama("qwen2.5:1.5b", f"MESSAGE:\n{message_text}", SHIELD_SYSTEM)
        ai_passed = "YES" in (check or "").upper()[:5]
        
        final_decision = ai_passed
        source = "🛡️  Shield (AI)"

        # LAYER 2: BLOCK OVERRIDE (If AI said YES, but it matches a spam pattern)
        if ai_passed:
            if any(kw in msg_lower for kw in BLOCK_KEYWORDS):
                final_decision = False
                source = f"{RED}⚠️  BLOCK OVERRIDE{RESET}"

        # LAYER 3: RESCUE OVERRIDE (If AI said NO, but it matches a buying/PR signal)
        else:
            if any(kw in msg_lower for kw in RESCUE_KEYWORDS):
                final_decision = True
                source = f"{YELLOW}🚑 RESCUE OVERRIDE{RESET}"

        if final_decision:
            print(f"  Result: {GREEN}PASSED{RESET} (via {source})")
            draft = call_ollama("qwen2.5:7b", f"LEAD FROM {item['sender_name']}:\n{message_text}", ARCHITECT_SYSTEM)
            if draft:
                final_draft = f"{draft.replace(SIGN_OFF_BLOCK, '').strip()}\n\n{SIGN_OFF_BLOCK}"
                cur.execute("UPDATE inbound_queue SET status='PROCESSED', processed_at=NOW(), ai_draft=%s WHERE id=%s", (final_draft, item['id']))
                print(f"  ✅ Draft created.")
            else: cur.execute("UPDATE inbound_queue SET status='ERROR' WHERE id=%s", (item['id'],))
        else:
            print(f"  Result: {RED}ARCHIVED{RESET} (via {source})")
            cur.execute("UPDATE inbound_queue SET status='ARCHIVED', processed_at=NOW() WHERE id=%s", (item['id'],))
        
        conn.commit()
    cur.close(); conn.close()

if __name__ == "__main__":
    process_queue()

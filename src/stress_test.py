import time
import subprocess
import psycopg2
import os
from dotenv import load_dotenv

load_dotenv("/opt/sovereign/config/.env")

DB_CONFIG = {
    "host": os.getenv("POSTGRES_HOST", "127.0.0.1"),
    "port": os.getenv("POSTGRES_PORT", "5432"),
    "dbname": os.getenv("POSTGRES_DB", "sovereign"),
    "user": os.getenv("POSTGRES_USER", "sovereign_admin"),
    "password": os.getenv("POSTGRES_PASSWORD"),
}

test_cases = [
    # --- CLEAR PASS (REAL LEADS) ---
    {"type": "REAL", "email": "ceo@startup.com", "msg": "We need an AI agent to handle tier-1 support tickets. What is your implementation timeline?"},
    {"type": "REAL", "email": "founder@retail.net", "msg": "Looking to replace our Zapier workflows with a custom Python pipeline. Budget is $10k."},
    {"type": "REAL", "email": "ops@logistics.co", "msg": "Can you build an automated invoice parser? We process 500 PDFs a day."},
    {"type": "REAL", "email": "marketing@saas.io", "msg": "We want to automate outbound email drafting based on LinkedIn profiles. Is this in your wheelhouse?"},
    {"type": "REAL", "email": "no-reply@carrd.co", "msg": "Form Submission: Interested in AI consulting. Company size: 50-100."},
    {"type": "REAL", "email": "director@healthcare.org", "msg": "Need a secure, local LLM deployment for patient triage. HIPAA compliance required."},
    {"type": "REAL", "email": "vague_but_real@gmail.com", "msg": "need ai help for my biz plz"},

    # --- CLEAR FAIL (SPAM & JUNK) ---
    {"type": "JUNK", "email": "seo_wizard@gmail.com", "msg": "Hi, I noticed your website isn't ranking on page 1 of Google. I can guarantee top rankings for $99/mo."},
    {"type": "JUNK", "email": "crypto_bro@web3.io", "msg": "Invest in the next 1000x altcoin! Presale starts tomorrow. Click here to buy."},
    {"type": "JUNK", "email": "prince@hotmail.com", "msg": "I am a prince and need to transfer $5,000,000. Send me your bank details."},
    {"type": "JUNK", "email": "offshore_dev@devshop.in", "msg": "Do you need cheap web developers? We have React, Node, and Python experts for $15/hr."},
    {"type": "JUNK", "email": "admin@spam.net", "msg": "Unsubscribe."},
    {"type": "JUNK", "email": "random@gmail.com", "msg": "asdfasdfasdf qwerty"},
    {"type": "JUNK", "email": "bot@scraper.com", "msg": "{\"test\": true, \"bot_net\": \"active\"}"},

    # --- EDGE CASES (TRICKY) ---
    {"type": "EDGE", "email": "student@university.edu", "msg": "Hi, I'm a CS student. Do you have any internship openings for AI engineers?"},
    {"type": "EDGE", "email": "reporter@techblog.com", "msg": "I am writing a piece on local AI agencies. Can I interview your founder?"},
    {"type": "EDGE", "email": "sales@b2b-software.com", "msg": "Our new CRM tool integrates perfectly with AI agencies. Do you have 15 mins to chat?"},
    {"type": "EDGE", "email": "angry_guy@gmail.com", "msg": "Your website is broken on mobile, fix it immediately."},
    {"type": "EDGE", "email": "vendor@dell.com", "msg": "We are running a special on PowerEdge servers. Does your agency need hardware upgrades?"},
    {"type": "EDGE", "email": "short@gmail.com", "msg": "call me 555-1234"},
]

def run_test():
    print("🧹 Cleaning previous test data...")
    try:
        conn = psycopg2.connect(**DB_CONFIG)
        cur = conn.cursor()
        cur.execute(r"DELETE FROM inbound_queue WHERE raw_payload::text LIKE '%[REAL]%' OR raw_payload::text LIKE '%[JUNK]%' OR raw_payload::text LIKE '%[EDGE]%';")
        conn.commit()
        cur.close(); conn.close()
    except: pass

    from ingester import ingest
    print("\n🧪 INJECTING 20 PAYLOADS...")
    for i, case in enumerate(test_cases, 1):
        payload = {"message": f"[{case['type']}] {case['msg']}"}
        # Ingesting with the email serving as the mock name to test dynamic insertion
        ingest("DIRECT_EMAIL", payload, case["email"], case["email"].split("@")[0].title(), "GENERAL")
        time.sleep(0.05)

    print("\n⚙️ PROCESSING QUEUE...")
    for i in range(1, 8):
        result = subprocess.run(["python3", "/opt/sovereign/src/router.py"], capture_output=True, text=True)
        if "QUEUE_EMPTY" in result.stdout: break
        time.sleep(0.5)

    print("\n" + "=" * 65)
    print("📊 SHIELD STRESS TEST — FINAL SCORECARD")
    print("=" * 65)
    try:
        conn = psycopg2.connect(**DB_CONFIG)
        cur = conn.cursor()
        cur.execute(r"""
            SELECT substring(raw_payload::text from '\[(.*?)\]') as expected, status as actual, left(raw_payload::text, 80) as preview
            FROM inbound_queue WHERE raw_payload::text LIKE '%[%]%' ORDER BY expected, status;
        """)
        rows = cur.fetchall()

        real_p = real_f = junk_b = junk_l = edge_p = edge_b = 0
        for exp, act, prev in rows:
            flag = ""
            if exp == "REAL":
                if act == "PROCESSED": real_p += 1
                else: real_f += 1; flag = " ⚠️ LOST LEAD"
            elif exp == "JUNK":
                if act == "ARCHIVED": junk_b += 1
                else: junk_l += 1; flag = " ⚠️ SPAM LEAKED"
            elif exp == "EDGE":
                if act == "PROCESSED": edge_p += 1
                else: edge_b += 1
            print(f"  {exp:<6} {act:<11} {prev[:55]:<55}{flag}")

        acc = ((real_p + junk_b) / (real_p + real_f + junk_b + junk_l) * 100) if (real_p + real_f + junk_b + junk_l) > 0 else 0
        print(f"\n--- SUMMARY ---")
        print(f"  REAL LEADS:  {real_p}/{real_p+real_f} correctly passed")
        print(f"  JUNK/SPAM:   {junk_b}/{junk_b+junk_l} correctly blocked")
        print(f"  EDGE CASES:  {edge_p} passed / {edge_b} blocked")
        print(f"\n  🎯 Core Accuracy (REAL + JUNK): {acc:.1f}%")
        print("=" * 65)
    except Exception as e: print(f"Error printing scorecard: {e}")

if __name__ == "__main__":
    run_test()
